import json
import shutil
from contextlib import ExitStack

from django.conf import settings
from django.db import transaction

from apps.pipeline.models import Job, PipelineRun

from .models import Episode, EpisodeSource


def register_podcast(*, broadcast_date, sources, creation_session_id):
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
            job = Job.objects.create(run=run)

        cleanup.pop_all()

    return job
