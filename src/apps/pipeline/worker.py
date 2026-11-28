import logging
import os
import subprocess
import sys
from datetime import timedelta

from django.conf import settings
from django.db import connection, transaction
from django.db.models import Q
from django.utils import timezone

from .artifacts import publish_download_audio
from .locks import podcast_lock
from .models import Job, PipelineRun
from .progress import get_current_step
from .storage import ArtifactStorageError, artifact_store, reset_render_workspace


logger = logging.getLogger(__name__)


class PipelineExecutionError(Exception):
    pass


def _claim_next_job() -> Job | None:
    now = timezone.now()
    with transaction.atomic():
        job = (
            Job.objects.filter(status=Job.Status.QUEUED)
            .filter(Q(available_at__isnull=True) | Q(available_at__lte=now))
            .order_by("created_at", "pk")
            .select_for_update(skip_locked=connection.features.has_select_for_update_skip_locked)
            .first()
        )
        if job is None:
            return None

        job.status = Job.Status.RUNNING
        job.started_at = job.started_at or now
        job.result_storage = job.result_storage or settings.PODCAST_RESULT_STORAGE
        job.lease_expires_at = now + timedelta(seconds=(settings.PODCAST_AI_TIMEOUT or 86400) + 300)
        fields = ["status", "started_at", "result_storage", "lease_expires_at"]
        if job.artifact_state != Job.ArtifactState.STAGED:
            job.ai_attempts += 1
            fields.append("ai_attempts")
        job.save(update_fields=fields)
        return job


def _run_pipeline(run: PipelineRun) -> None:
    manifest_path = settings.STORAGE_ROOT / run.manifest_key
    if not manifest_path.is_file():
        raise PipelineExecutionError("The AI input manifest is missing.")

    command = [
        sys.executable, "-m", "ax_podcast", "run",
        "--manifest", str(manifest_path),
        "--root", str(settings.STORAGE_ROOT),
        "--runs-dir", str(settings.RUNS_DIR),
        "--run-id", str(run.id),
        "--audio",
    ]
    if voices_root := os.getenv("AX_VOICES_ROOT"):
        command.extend(["--voices-root", voices_root])

    options = {"check": True}
    if settings.PODCAST_AI_TIMEOUT:
        # Providers can print article text, requests and credentials in tracebacks.
        options.update(timeout=settings.PODCAST_AI_TIMEOUT, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    subprocess.run(command, **options)


def _publish(job):
    job.artifact_state = Job.ArtifactState.STAGED
    job.upload_attempts += 1
    job.lease_expires_at = timezone.now() + timedelta(minutes=20)
    job.save(update_fields=["artifact_state", "upload_attempts", "lease_expires_at"])

    if job.result_storage == "s3":
        artifact_store("s3").publish(job.run)
    elif not publish_download_audio(job.run_id):
        raise PipelineExecutionError("The AI pipeline did not produce podcast audio.")


def _finish_job(job, error_message=""):
    job.current_step = (get_current_step(job) or Job.Step.SCRIPT) if error_message else Job.Step.AUDIO
    job.status = Job.Status.FAILED if error_message else Job.Status.SUCCEEDED
    if not error_message:
        job.artifact_state = Job.ArtifactState.READY
    job.finished_at = timezone.now()
    job.lease_expires_at = None
    job.available_at = None
    job.error_message = error_message
    job.save(update_fields=[
        "status", "current_step", "finished_at", "error_message", "artifact_state", "lease_expires_at", "available_at",
    ])
    logger.info("podcast job ended run=%s status=%s", job.run_id, job.status)


def _retry_or_fail(job, message):
    if job.artifact_state == Job.ArtifactState.STAGED:
        retry = job.result_storage == "s3" and job.upload_attempts < settings.PODCAST_MAX_UPLOAD_ATTEMPTS
    else:
        retry = job.ai_attempts < settings.PODCAST_MAX_AI_ATTEMPTS

    if not retry:
        _finish_job(job, message)
        return

    job.status = Job.Status.QUEUED
    job.error_message = message
    job.lease_expires_at = None
    job.available_at = timezone.now() + timedelta(seconds=settings.PODCAST_RETRY_DELAY)
    job.save(update_fields=["status", "error_message", "lease_expires_at", "available_at"])
    logger.warning("podcast job queued for retry run=%s phase=%s", job.run_id, job.artifact_state)


def _recover_interrupted_jobs():
    running = Job.objects.filter(status=Job.Status.RUNNING)
    stale = running.filter(Q(lease_expires_at__isnull=True) | Q(lease_expires_at__lte=timezone.now()))
    for job in stale.iterator():
        _retry_or_fail(job, "The previous worker stopped before completing this job.")
    return running.exists()


def process_next_job() -> bool:
    with podcast_lock("worker") as acquired:
        if not acquired or _recover_interrupted_jobs():
            return False
        job = _claim_next_job()
        if job is None:
            return False

        try:
            if job.artifact_state != Job.ArtifactState.STAGED:
                if job.ai_attempts > 1:
                    reset_render_workspace(job.run_id)
                _run_pipeline(job.run)
            _publish(job)
        except PipelineExecutionError as error:
            _retry_or_fail(job, str(error))
        except subprocess.CalledProcessError as error:
            _retry_or_fail(job, f"The AI pipeline exited with code {error.returncode}.")
        except subprocess.TimeoutExpired:
            _retry_or_fail(job, "The AI pipeline exceeded its time limit.")
        except ArtifactStorageError:
            _retry_or_fail(job, "The result could not be published to object storage.")
        except OSError:
            _retry_or_fail(job, "Could not execute the AI pipeline or access its files.")
        except KeyboardInterrupt:
            _retry_or_fail(job, "The AI pipeline was interrupted.")
            raise
        else:
            _finish_job(job)
        return True
