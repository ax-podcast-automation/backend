import logging
from datetime import timedelta

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db.models import Q
from django.utils import timezone

from ...locks import podcast_lock
from ...models import ArtifactAudit, Job
from ...retention import ARTIFACT_RETENTION, TERMINAL_STATUSES, purge_artifacts, purge_old_metadata
from ...storage import ArtifactStorageError, remove_workspace


logger = logging.getLogger(__name__)


class Command(BaseCommand):
    help = "Prune completed workspaces and remove expired podcast artifacts and metadata."

    def add_arguments(self, parser):
        parser.add_argument("--dry-run", action="store_true")

    def handle(self, *args, **options):
        dry_run = options["dry_run"]
        with podcast_lock("cleanup") as acquired:
            if not acquired:
                self.stdout.write("Another cleanup is already running.")
                return
            self.cleanup(dry_run)

    def cleanup(self, dry_run):
        now = timezone.now()
        expiry = now - ARTIFACT_RETENTION
        db_cutoff = now - timedelta(days=settings.PODCAST_DB_RETENTION_DAYS)
        candidates = Job.objects.filter(status__in=TERMINAL_STATUSES, finished_at__isnull=False)
        candidates = candidates.filter(
            Q(artifact_state=Job.ArtifactState.DELETED, finished_at__lte=db_cutoff)
            | (
                ~Q(artifact_state=Job.ArtifactState.DELETED)
                & (
                    Q(status=Job.Status.FAILED)
                    | Q(finished_at__lte=expiry)
                    | Q(artifact_state__in=(Job.ArtifactState.DELETING, Job.ArtifactState.PENDING, Job.ArtifactState.READY))
                )
            )
        ).select_related("run__episode")

        failures = 0
        for job in candidates.iterator(chunk_size=100):
            try:
                self.cleanup_job(job, now, expiry, dry_run)
            except (OSError, ArtifactStorageError) as error:
                failures += 1
                logger.warning("podcast cleanup failed run=%s error_type=%s", job.run_id, type(error).__name__)

        audits = ArtifactAudit.objects.filter(created_at__lte=db_cutoff)
        if dry_run:
            self.stdout.write(f"Expired admin audit records: {audits.count()}")
        else:
            audits.delete()
        if failures:
            raise CommandError(f"{failures} cleanup operation(s) failed and may be retried.")

    def cleanup_job(self, job, now, expiry, dry_run):
        if job.artifact_state == Job.ArtifactState.DELETED:
            self.stdout.write(f"delete metadata run={job.run_id}")
        elif (job.status == Job.Status.FAILED or job.finished_at <= expiry
              or job.artifact_state == Job.ArtifactState.DELETING):
            self.stdout.write(f"delete artifacts run={job.run_id}")
            if not dry_run:
                purge_artifacts(job)
        else:
            self.stdout.write(f"prune workspace run={job.run_id}")
            if not dry_run:
                remove_workspace(job.run_id, keep_local=job.result_storage != "s3")
                job.artifact_state = Job.ArtifactState.ARCHIVED
                job.save(update_fields=["artifact_state"])

        if not dry_run:
            purge_old_metadata(job, now)
