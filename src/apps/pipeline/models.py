import uuid

from django.conf import settings
from django.db import models


class PipelineRun(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    episode = models.ForeignKey(
        "podcasts.Episode", on_delete=models.CASCADE, related_name="runs"
    )
    manifest_key = models.CharField(max_length=255)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "pipeline_runs"


class Job(models.Model):
    class Status(models.TextChoices):
        QUEUED = "queued", "Queued"
        RUNNING = "running", "Running"
        SUCCEEDED = "succeeded", "Succeeded"
        FAILED = "failed", "Failed"

    class Step(models.TextChoices):
        SCRIPT = "script", "Script"
        AUDIO = "audio", "Audio"

    class ArtifactState(models.TextChoices):
        PENDING = "pending", "Pending"
        STAGED = "staged", "Awaiting publication"
        READY = "ready", "Stored"
        ARCHIVED = "archived", "Stored and workspace cleaned"
        DELETING = "deleting", "Deletion pending"
        DELETED = "deleted", "Deleted"

    run = models.OneToOneField(
        PipelineRun, on_delete=models.CASCADE, related_name="job"
    )
    status = models.CharField(
        max_length=9,
        choices=Status.choices,
        default=Status.QUEUED,
    )
    current_step = models.CharField(max_length=6, choices=Step.choices, null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    started_at = models.DateTimeField(null=True, blank=True)
    finished_at = models.DateTimeField(null=True, blank=True)
    error_message = models.TextField(blank=True)
    artifact_state = models.CharField(
        max_length=8, choices=ArtifactState, default=ArtifactState.PENDING, db_default=ArtifactState.PENDING,
    )
    result_storage = models.CharField(max_length=5, blank=True, default="", db_default="")
    artifacts_deleted_at = models.DateTimeField(null=True, blank=True)
    ai_attempts = models.PositiveSmallIntegerField(default=0, db_default=0)
    upload_attempts = models.PositiveSmallIntegerField(default=0, db_default=0)
    available_at = models.DateTimeField(null=True, blank=True)
    lease_expires_at = models.DateTimeField(null=True, blank=True)
    request_digest = models.CharField(max_length=64, blank=True, default="", db_default="")

    class Meta:
        db_table = "jobs"
        permissions = [("purge_job_artifacts", "Can delete podcast artifacts")]
        indexes = [
            models.Index(fields=["status", "created_at", "id"], name="jobs_queue_order_idx"),
            models.Index(fields=["created_at"], name="jobs_created_at_idx"),
            models.Index(fields=["status", "finished_at"], name="jobs_status_finished_idx"),
        ]


class ArtifactAudit(models.Model):
    run_id = models.UUIDField(db_index=True)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.SET_NULL, null=True, blank=True)
    action = models.CharField(max_length=32)
    succeeded = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True, db_index=True)
