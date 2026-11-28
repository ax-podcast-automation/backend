from django.contrib import admin, messages
from django.core.exceptions import PermissionDenied
from django.http import Http404, HttpResponse, HttpResponseNotAllowed
from django.shortcuts import get_object_or_404, redirect
from django.template.response import TemplateResponse
from django.urls import path, reverse
from django.utils import timezone
from django.utils.html import format_html

from apps.podcasts.delivery import audio_response, job_store, script_response

from .artifacts import read_download_script, read_json_artifact
from .locks import podcast_lock
from .models import ArtifactAudit, Job
from .retention import TERMINAL_STATUSES, UNAVAILABLE_STATES, deletion_due, purge_artifacts, user_expiry
from .storage import TIMELINE, ArtifactStorageError, LocalArtifactStore, read_text, source_key


@admin.register(Job)
class JobAdmin(admin.ModelAdmin):
    list_display = (
        "run_id", "status", "artifact_state", "created_at", "started_at", "finished_at", "duration",
        "artifacts_link",
    )
    list_filter = ("status", "artifact_state", "created_at", "finished_at")
    search_fields = ("=run_id", "=run__episode_id", "=id")
    fields = readonly_fields = (
        "run_id", "status", "current_step", "created_at", "started_at", "finished_at",
        "duration", "error_message", "ai_attempts", "upload_attempts", "artifact_state",
        "result_storage", "user_access_until", "delete_at", "artifacts_deleted_at", "artifacts_link",
    )
    ordering = ("-created_at",)

    def get_queryset(self, request):
        return super().get_queryset(request).select_related("run__episode")

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    @admin.display(description="소요 시간")
    def duration(self, job):
        if job.finished_at and job.started_at:
            return job.finished_at - job.started_at

    @admin.display(description="사용자 만료")
    def user_access_until(self, job):
        return user_expiry(job)

    @admin.display(description="결과물 보관 기한")
    def delete_at(self, job):
        return deletion_due(job)

    @admin.display(description="결과물")
    def artifacts_link(self, job):
        return format_html('<a href="{}">결과물 관리</a>', reverse("admin:pipeline_job_artifacts", args=[job.pk]))

    def get_urls(self):
        urls = [
            path("<int:job_id>/artifacts/", self.admin_site.admin_view(self.artifacts), name="pipeline_job_artifacts"),
            path("<int:job_id>/artifacts/audio/", self.admin_site.admin_view(self.audio), name="pipeline_job_audio"),
            path("<int:job_id>/artifacts/script/", self.admin_site.admin_view(self.script), name="pipeline_job_script"),
            path("<int:job_id>/artifacts/purge/", self.admin_site.admin_view(self.purge), name="pipeline_job_purge"),
        ]
        return urls + super().get_urls()

    def _job(self, request, job_id):
        if not self.has_view_permission(request):
            raise PermissionDenied
        return get_object_or_404(self.get_queryset(request), pk=job_id)

    def _can_purge(self, request, job):
        return (request.user.has_perm("pipeline.purge_job_artifacts")
                and job.status in TERMINAL_STATUSES and job.artifact_state != Job.ArtifactState.DELETED)

    def _audit(self, request, job, action, succeeded=True):
        ArtifactAudit.objects.create(run_id=job.run_id, actor=request.user, action=action, succeeded=succeeded)

    def _expired(self, job):
        expires_at = deletion_due(job)
        return expires_at is not None and timezone.now() >= expires_at

    def _can_read(self, job):
        return not self._expired(job) and job.artifact_state not in UNAVAILABLE_STATES

    def artifacts(self, request, job_id):
        job = self._job(request, job_id)
        can_read = self._can_read(job)
        try:
            succeeded = can_read and job.status == Job.Status.SUCCEEDED
            store = job_store(job) if succeeded else LocalArtifactStore()
            sources = [
                (source.title, source.published_date,
                 read_text(store, job.run_id, source_key(source.pk)))
                for source in job.run.episode.sources.order_by("source_order")
            ] if can_read else []
            script = read_download_script(job.run_id, store) if succeeded else None
            timeline = read_json_artifact(store, job.run_id, TIMELINE) if succeeded else None
        except ArtifactStorageError:
            self._audit(request, job, "view", False)
            return HttpResponse("결과 저장소에 일시적으로 연결할 수 없습니다.", status=503)

        self._audit(request, job, "view", can_read)
        return TemplateResponse(request, "admin/pipeline/job/artifacts.html", {
            **self.admin_site.each_context(request),
            "title": "팟캐스트 결과물",
            "job_id": job.pk,
            "run_id": job.run_id,
            "sources": sources,
            "script": script,
            "timeline": timeline,
            "show_audio": succeeded,
            "can_purge": self._can_purge(request, job),
            "expired": self._expired(job),
        })

    def _serve(self, request, job, action, response_factory):
        if self._expired(job):
            self._audit(request, job, action, False)
            return HttpResponse("운영자 보관 기간이 만료되었습니다.", status=410)
        if not self._can_read(job) or job.status != Job.Status.SUCCEEDED:
            self._audit(request, job, action, False)
            raise Http404
        try:
            response = response_factory()
        except ArtifactStorageError:
            self._audit(request, job, action, False)
            return HttpResponse("결과 저장소에 일시적으로 연결할 수 없습니다.", status=503)
        except Http404:
            self._audit(request, job, action, False)
            raise
        self._audit(request, job, action, response.status_code < 400)
        return response

    def audio(self, request, job_id):
        job = self._job(request, job_id)
        return self._serve(
            request, job, "audio",
            lambda: audio_response(request, job, attachment=request.GET.get("download") == "1"),
        )

    def script(self, request, job_id):
        job = self._job(request, job_id)
        return self._serve(request, job, "script", lambda: script_response(job))

    def purge(self, request, job_id):
        if request.method != "POST":
            return HttpResponseNotAllowed(["POST"])
        with podcast_lock("cleanup", timeout=3) as acquired:
            if not acquired:
                return HttpResponse("정리 작업을 실행 중입니다. 잠시 후 다시 시도해 주세요.", status=409)
            job = self._job(request, job_id)
            if not self._can_purge(request, job):
                raise PermissionDenied
            try:
                purge_artifacts(job)
            except (OSError, ArtifactStorageError):
                self._audit(request, job, "delete", False)
                self.message_user(request, "삭제에 실패했습니다. 정리 작업에서 다시 시도합니다.", messages.ERROR)
            else:
                self._audit(request, job, "delete")
                self.message_user(request, "결과물을 삭제했습니다.", messages.SUCCESS)
        return redirect("admin:pipeline_job_artifacts", job_id=job_id)


@admin.register(ArtifactAudit)
class ArtifactAuditAdmin(admin.ModelAdmin):
    list_display = ("created_at", "run_id", "actor", "action", "succeeded")
    list_filter = ("action", "succeeded", "created_at")
    search_fields = ("=run_id", "actor__username")
    fields = readonly_fields = list_display

    def has_add_permission(self, request):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def has_delete_permission(self, request, obj=None):
        return False
