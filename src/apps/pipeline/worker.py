import os
import subprocess
import sys

from django.conf import settings
from django.db import connection, transaction
from django.utils import timezone

from .artifacts import publish_download_audio
from .models import Job, PipelineRun
from .progress import get_current_step


class PipelineExecutionError(Exception):
    """An AI run did not produce the requested podcast."""


def _claim_next_job() -> Job | None:
    with transaction.atomic():
        job = (
            Job.objects.filter(status=Job.Status.QUEUED)
            .order_by("created_at", "pk")
            .select_for_update(skip_locked=connection.features.has_select_for_update_skip_locked)
            .first()
        )
        if job is not None:
            job.status = Job.Status.RUNNING
            job.started_at = timezone.now()
            job.save(update_fields=["status", "started_at"])
        return job


def _run_pipeline(run: PipelineRun) -> None:
    manifest_path = settings.STORAGE_ROOT / run.manifest_key
    if not manifest_path.is_file():
        raise PipelineExecutionError("The AI input manifest is missing.")

    command = [
        sys.executable,
        "-m",
        "ax_podcast",
        "run",
        "--manifest",
        str(manifest_path),
        "--root",
        str(settings.STORAGE_ROOT),
        "--runs-dir",
        str(settings.RUNS_DIR),
        "--run-id",
        str(run.id),
        "--audio",
    ]
    if voices_root := os.getenv("AX_VOICES_ROOT"):
        command.extend(["--voices-root", voices_root])
    subprocess.run(command, check=True)

    # The CLI can finish the script while reporting that audio was skipped.
    if not publish_download_audio(run.id):
        raise PipelineExecutionError("The AI pipeline did not produce podcast audio.")


def _finish_job(job: Job, error_message: str = "") -> None:
    job.current_step = get_current_step(job) if error_message else Job.Step.AUDIO
    job.status = Job.Status.FAILED if error_message else Job.Status.SUCCEEDED
    job.finished_at = timezone.now()
    job.error_message = error_message
    job.save(update_fields=["status", "current_step", "finished_at", "error_message"])


def process_next_job() -> bool:
    job = _claim_next_job()
    if job is None:
        return False

    error_message = ""
    try:
        _run_pipeline(job.run)
    except PipelineExecutionError as error:
        error_message = str(error)
    except subprocess.CalledProcessError as error:
        error_message = f"The AI pipeline exited with code {error.returncode}."
    except OSError:
        error_message = "Could not execute the AI pipeline or access its files."
    except KeyboardInterrupt:
        _finish_job(job, "The AI pipeline was interrupted.")
        raise

    _finish_job(job, error_message)
    return True
