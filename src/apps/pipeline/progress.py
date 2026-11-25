from django.conf import settings

from .models import Job


def get_current_step(job: Job) -> str | None:
    if job.status == Job.Status.QUEUED:
        return None
    if job.status == Job.Status.SUCCEEDED:
        return job.current_step or Job.Step.AUDIO
    if job.status == Job.Status.FAILED and job.current_step is not None:
        return job.current_step

    tts_plan = settings.RUNS_DIR / str(job.run_id) / "tts" / "plan.json"
    try:
        audio_started = tts_plan.is_file()
    except OSError:
        audio_started = False
    if audio_started:
        return Job.Step.AUDIO
    return Job.Step.SCRIPT if job.status == Job.Status.RUNNING else None
