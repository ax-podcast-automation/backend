import uuid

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

    class Meta:
        db_table = "jobs"
        indexes = [
            models.Index(fields=["status", "created_at", "id"], name="jobs_queue_order_idx"),
        ]
