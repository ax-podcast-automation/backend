import json
import shutil
from contextlib import ExitStack
from datetime import timedelta

from django.conf import settings
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.crypto import salted_hmac

from apps.pipeline.locks import podcast_lock
from apps.pipeline.models import Job, PipelineRun
from apps.pipeline.retention import UNAVAILABLE_STATES, USER_ACCESS

from .models import Episode, EpisodeSource


class AdmissionRejected(Exception):
    pass


def submit_podcast(*, broadcast_date, sources, creation_session_id):
    canonical = json.dumps(
        [broadcast_date, sorted(sources, key=lambda source: source["source_order"])],
        default=str, ensure_ascii=False, sort_keys=True,
    )
    digest = salted_hmac("podcast.submission", canonical, algorithm="sha256").hexdigest()
    with podcast_lock("submit", timeout=3) as acquired:
        if not acquired:
            raise AdmissionRejected("요청이 몰리고 있습니다. 잠시 후 다시 시도해 주세요.")

        now = timezone.now()
        jobs = Job.objects.all()
        pending = jobs.filter(status__in=(Job.Status.QUEUED, Job.Status.RUNNING))
        session_jobs = jobs.filter(run__episode__creation_session_id=creation_session_id)
        duplicate = session_jobs.filter(request_digest=digest).exclude(artifact_state__in=UNAVAILABLE_STATES).filter(
            Q(status__in=(Job.Status.QUEUED, Job.Status.RUNNING))
            | Q(status=Job.Status.SUCCEEDED, finished_at__gt=now - USER_ACCESS)
        ).select_related("run").order_by("-created_at").first()
        if duplicate:
            return duplicate

        cutoff = now - timedelta(hours=1)
        limits = (
            (session_jobs.filter(created_at__gte=cutoff), settings.PODCAST_SESSION_JOBS_PER_HOUR),
            (jobs.filter(created_at__gte=cutoff), settings.PODCAST_GLOBAL_JOBS_PER_HOUR),
            (pending, settings.PODCAST_MAX_PENDING_JOBS),
        )
        if any(limit and query.count() >= limit for query, limit in limits):
            raise AdmissionRejected("생성 요청 한도에 도달했습니다. 잠시 후 다시 시도해 주세요.")
        return register_podcast(
            broadcast_date=broadcast_date, sources=sources, creation_session_id=creation_session_id,
            request_digest=digest,
        )


def register_podcast(*, broadcast_date, sources, creation_session_id, request_digest=""):
    episode = Episode(broadcast_date=broadcast_date, creation_session_id=creation_session_id)
    run = PipelineRun(episode=episode)
    input_dir = settings.INPUTS_DIR / str(run.pk)
    run_dir = settings.RUNS_DIR / str(run.pk)
    manifest_path = run_dir / "manifest.json"
    run.manifest_key = manifest_path.relative_to(settings.STORAGE_ROOT).as_posix()

    manifest = {
        "episode_id": str(episode.pk),
        "broadcast_date": broadcast_date.isoformat(),
        "program_name": "둥실둥실",
        "sources": [],
    }
    article_rows = []

    with ExitStack() as cleanup:
        input_dir.mkdir(parents=True)
        cleanup.callback(shutil.rmtree, input_dir, ignore_errors=True)
        run_dir.mkdir(parents=True)
        cleanup.callback(shutil.rmtree, run_dir, ignore_errors=True)

        for article in sorted(sources, key=lambda source: source["source_order"]):
            source = EpisodeSource(
                episode=episode,
                title=article["title"],
                published_date=article["published_date"],
                source_order=article["source_order"],
            )
            input_path = input_dir / f"{source.pk}.txt"
            source.storage_key = input_path.relative_to(settings.STORAGE_ROOT).as_posix()
            input_path.write_text(
                f"{source.title}\n{source.published_date.isoformat()}\n\n{article['body_text']}",
                encoding="utf-8",
            )
            article_rows.append(source)
            manifest["sources"].append(
                {
                    "source_id": str(source.pk),
                    "kind": "text",
                    "order": source.source_order,
                    "storage_key": source.storage_key,
                }
            )

        manifest_path.write_text(
            json.dumps(manifest, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )

        with transaction.atomic(durable=True):
            episode.save(force_insert=True)
            EpisodeSource.objects.bulk_create(article_rows)
            run.save(force_insert=True)
            job = Job.objects.create(run=run, request_digest=request_digest)

        cleanup.pop_all()

    return job
