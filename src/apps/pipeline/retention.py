import logging
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.utils import timezone

from .models import Job
from .storage import S3ArtifactStore, artifact_store, remove_workspace


logger = logging.getLogger(__name__)
USER_ACCESS = timedelta(hours=1)
ARTIFACT_RETENTION = timedelta(days=30)
TERMINAL_STATUSES = (Job.Status.SUCCEEDED, Job.Status.FAILED)
UNAVAILABLE_STATES = (Job.ArtifactState.DELETING, Job.ArtifactState.DELETED)


def user_expiry(job):
    if job.finished_at and job.status in TERMINAL_STATUSES:
        return job.finished_at + USER_ACCESS


def deletion_due(job):
    if job.finished_at and job.status in TERMINAL_STATUSES:
        return job.finished_at + ARTIFACT_RETENTION


def purge_artifacts(job):
    # The caller holds the cleanup lock through the DB marker, file removal and final update.
    if job.status not in TERMINAL_STATUSES or job.artifact_state == Job.ArtifactState.DELETED:
        return False
    job.artifact_state = Job.ArtifactState.DELETING
    job.save(update_fields=["artifact_state"])

    if job.result_storage == "s3":
        store: S3ArtifactStore = artifact_store("s3")
        store.delete(job.run_id)
    remove_workspace(job.run_id)

    with transaction.atomic():
        job.artifact_state = Job.ArtifactState.DELETED
        job.artifacts_deleted_at = timezone.now()
        job.request_digest = ""
        job.save(update_fields=["artifact_state", "artifacts_deleted_at", "request_digest"])
        episode = job.run.episode
        if not episode.runs.exclude(job__artifact_state=Job.ArtifactState.DELETED).exists():
            episode.sources.all().delete()
            episode.creation_session_id = None
            episode.save(update_fields=["creation_session_id"])
    logger.info("podcast artifacts deleted run=%s", job.run_id)
    return True


def purge_old_metadata(job, now):
    cutoff = now - timedelta(days=settings.PODCAST_DB_RETENTION_DAYS)
    if job.artifact_state != Job.ArtifactState.DELETED or job.finished_at > cutoff:
        return False
    with transaction.atomic():
        episode = job.run.episode
        job.run.delete()
        if not episode.runs.exists():
            episode.delete()
    return True
