import json
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch
from uuid import UUID

from django.db import IntegrityError
from rest_framework.test import APIClient, APITestCase

from apps.pipeline.models import Job, PipelineRun

from .models import Episode, EpisodeSource


def article(order):
    return {
        "title": f" 기사 {order} 제목 ",
        "published_date": "2026-11-20",
        "body_text": f"기사 {order} 본문입니다.\n\n다음 문단입니다.\n",
        "source_order": order,
    }


class CreatePodcastTests(APITestCase):
    url = "/api/podcasts/"

    def setUp(self):
        temp_storage = TemporaryDirectory()
        self.addCleanup(temp_storage.cleanup)
        self.storage = Path(temp_storage.name)
        self.inputs = self.storage / "inputs"
        self.runs = self.storage / "runs"
        self.inputs.mkdir()
        self.runs.mkdir()
        storage_settings = self.settings(
            STORAGE_ROOT=self.storage,
            INPUTS_DIR=self.inputs,
            RUNS_DIR=self.runs,
            OUTPUTS_DIR=self.storage / "outputs",
        )
        storage_settings.enable()
        self.addCleanup(storage_settings.disable)
        self.payload = {
            "broadcast_date": "2026-11-27",
            "sources": [article(2), article(1)],
        }

    def assert_no_registration(self):
        for model in (Episode, EpisodeSource, PipelineRun, Job):
            self.assertFalse(model.objects.exists(), model.__name__)
        self.assertEqual(list(self.inputs.iterdir()), [])
        self.assertEqual(list(self.runs.iterdir()), [])

    def test_creates_queued_job_and_writes_ordered_manifest(self):
        response = self.client.post(self.url, self.payload, format="json")
        self.assertEqual(response.status_code, 202, response.data)
        data = response.json()
        self.assertEqual(set(data), {"episode_id", "run_id", "status", "created_at"})
        self.assertEqual(data["status"], "queued")
        self.assertTrue(data["created_at"].endswith("Z"))
        self.assertEqual(datetime.fromisoformat(data["created_at"]).tzinfo, timezone.utc)

        episode = Episode.objects.get(pk=UUID(data["episode_id"]))
        self.assertEqual(episode.broadcast_date, date(2026, 11, 27))
        run = PipelineRun.objects.get(pk=UUID(data["run_id"]), episode=episode)
        self.assertEqual(Job.objects.get(run=run).status, Job.Status.QUEUED)

        manifest_key = f"runs/{run.pk}/manifest.json"
        self.assertEqual(run.manifest_key, manifest_key)
        manifest = json.loads((self.storage / manifest_key).read_text(encoding="utf-8"))
        self.assertEqual(manifest["episode_id"], str(episode.pk))
        self.assertEqual(manifest["broadcast_date"], self.payload["broadcast_date"])
        self.assertEqual([item["order"] for item in manifest["sources"]], [1, 2])

        sources = EpisodeSource.objects.filter(episode=episode).order_by("source_order")
        self.assertEqual(sources.count(), 2)
        for source, entry in zip(sources, manifest["sources"], strict=True):
            submitted = article(source.source_order)
            self.assertEqual(source.title, submitted["title"].strip())
            self.assertEqual(source.published_date, date(2026, 11, 20))
            self.assertEqual(entry["source_id"], str(source.pk))
            self.assertEqual(entry["kind"], "text")
            self.assertEqual(entry["order"], source.source_order)
            self.assertEqual(entry["storage_key"], source.storage_key)
            source_file = self.storage / source.storage_key
            self.assertEqual(source_file.parent, self.inputs / str(run.pk))
            expected_text = f"{source.title}\n{source.published_date}\n\n{submitted['body_text']}"
            self.assertEqual(source_file.read_text(encoding="utf-8"), expected_text)

    def test_accepts_one_and_five_articles(self):
        for count in (1, 5):
            with self.subTest(count=count):
                payload = {
                    **self.payload,
                    "sources": [article(order) for order in range(1, count + 1)],
                }
                response = self.client.post(self.url, payload, format="json")
                self.assertEqual(response.status_code, 202, response.data)
                self.assertEqual(
                    EpisodeSource.objects.filter(episode_id=response.json()["episode_id"]).count(),
                    count,
                )

    def test_rejects_invalid_sources_or_broadcast_dates_without_writes(self):
        first, second = article(1), article(2)
        cases = {
            "no articles": {"sources": []},
            "too many articles": {"sources": [article(order) for order in range(1, 7)]},
            "compact date": {"broadcast_date": "20261127"},
            "nonexistent date": {"broadcast_date": "2026-02-30"},
            "nonexistent publication date": {"sources": [{**first, "published_date": "2026-11-31"}]},
            "blank title": {"sources": [{**first, "title": " \t"}]},
            "multiline title": {"sources": [{**first, "title": "첫째 줄\n둘째 줄"}]},
            "blank text": {"sources": [{**first, "body_text": "\n  \t"}]},
            "number for text": {"sources": [{**first, "body_text": 123}]},
            "number for title": {"sources": [{**first, "title": 123}]},
            "repeated order": {"sources": [first, {**second, "source_order": 1}]},
            "gap in order": {"sources": [first, {**second, "source_order": 3}]},
            "zero order": {"sources": [{**first, "source_order": 0}]},
            "string order": {"sources": [{**first, "source_order": "1"}]},
            "float order": {"sources": [{**first, "source_order": 1.0}]},
            "boolean order": {"sources": [{**first, "source_order": True}]},
        }
        for case, overrides in cases.items():
            with self.subTest(case=case):
                response = self.client.post(self.url, {**self.payload, **overrides}, format="json")
                self.assertEqual(response.status_code, 400, response.data)
                self.assert_no_registration()

    def test_database_failure_rolls_back_rows_and_removes_artifacts(self):
        with patch("apps.podcasts.services.Job.objects.create", side_effect=IntegrityError):
            response = APIClient(raise_request_exception=False).post(
                self.url, self.payload, format="json"
            )

        self.assertEqual(response.status_code, 500)
        self.assert_no_registration()

    def test_manifest_write_failure_removes_prepared_article_files(self):
        write_text = Path.write_text

        def fail_manifest(path, *args, **kwargs):
            if path.name == "manifest.json":
                raise OSError("could not write manifest")
            return write_text(path, *args, **kwargs)

        with patch.object(Path, "write_text", fail_manifest):
            response = APIClient(raise_request_exception=False).post(
                self.url, self.payload, format="json"
            )

        self.assertEqual(response.status_code, 500)
        self.assert_no_registration()


class PodcastStatusTests(APITestCase):
    started_at = datetime(2026, 11, 23, 23, 20, tzinfo=timezone.utc)
    finished_at = datetime(2026, 11, 23, 23, 30, tzinfo=timezone.utc)
    internal_error = "Private worker error at /app/storage/runs/secret/tts/episode.mp3"

    @classmethod
    def setUpTestData(cls):
        cls.episode = Episode.objects.create(broadcast_date=date(2026, 11, 27))

    def setUp(self):
        temp_storage = TemporaryDirectory()
        self.addCleanup(temp_storage.cleanup)
        storage = Path(temp_storage.name)
        self.runs = storage / "runs"
        self.enterContext(
            self.settings(
                STORAGE_ROOT=storage,
                INPUTS_DIR=storage / "inputs",
                RUNS_DIR=self.runs,
                OUTPUTS_DIR=storage / "outputs",
            )
        )

    def create_job(self, **fields):
        run = PipelineRun(episode=self.episode)
        run.manifest_key = f"runs/{run.pk}/manifest.json"
        run.save()
        return Job.objects.create(run=run, **fields)

    def write_tts_plan(self, job):
        directory = self.runs / str(job.run_id) / "tts"
        directory.mkdir(parents=True)
        (directory / "plan.json").write_text("{}", encoding="utf-8")
        return directory

    def assert_status(self, job, status, **fields):
        response = self.client.get(f"/api/podcasts/{job.run_id}/status/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {
                "run_id": str(job.run_id),
                "status": status,
                "current_step": None,
                "started_at": None,
                "finished_at": None,
                "error_message": None,
                "download_url": None,
                "expires_at": None,
                **fields,
            },
        )

    def test_queued_job_has_no_progress_or_result_metadata(self):
        job = self.create_job()
        self.assert_status(job, "queued")

    def test_running_job_switches_to_audio_when_tts_plan_exists(self):
        job = self.create_job(
            status=Job.Status.RUNNING, current_step=Job.Step.SCRIPT, started_at=self.started_at
        )
        self.assert_status(job, "running", current_step="script", started_at="2026-11-23T23:20:00Z")

        self.write_tts_plan(job)

        self.assert_status(job, "running", current_step="audio", started_at="2026-11-23T23:20:00Z")

    def test_succeeded_job_returns_expiry_even_after_it_passes(self):
        job = self.create_job(
            status=Job.Status.SUCCEEDED,
            current_step=Job.Step.AUDIO,
            started_at=self.started_at,
            finished_at=self.finished_at,
        )
        audio_directory = self.write_tts_plan(job)
        (audio_directory / "episode.mp3").write_bytes(b"podcast audio")

        with patch("django.utils.timezone.now", return_value=self.finished_at + timedelta(hours=2)):
            self.assert_status(
                job,
                "succeeded",
                current_step="audio",
                started_at="2026-11-23T23:20:00Z",
                finished_at="2026-11-23T23:30:00Z",
                expires_at="2026-11-24T00:30:00Z",
            )

    def test_failed_job_exposes_only_a_public_message_for_its_step(self):
        for step, message in (
            (Job.Step.SCRIPT, "대본 생성 중 오류가 발생했습니다."),
            (Job.Step.AUDIO, "음성 생성 중 오류가 발생했습니다."),
        ):
            with self.subTest(step=step):
                job = self.create_job(
                    status=Job.Status.FAILED,
                    current_step=step,
                    started_at=self.started_at,
                    finished_at=self.finished_at,
                    error_message=self.internal_error,
                )
                self.assert_status(
                    job,
                    "failed",
                    current_step=step,
                    started_at="2026-11-23T23:20:00Z",
                    finished_at="2026-11-23T23:30:00Z",
                    error_message=message,
                    expires_at="2026-11-24T00:30:00Z",
                )

    def test_older_terminal_jobs_use_status_and_artifact_fallbacks(self):
        succeeded = self.create_job(status=Job.Status.SUCCEEDED, finished_at=self.finished_at)
        self.assert_status(
            succeeded,
            "succeeded",
            current_step="audio",
            finished_at="2026-11-23T23:30:00Z",
            expires_at="2026-11-24T00:30:00Z",
        )

        failed = self.create_job(
            status=Job.Status.FAILED, finished_at=self.finished_at, error_message=self.internal_error
        )
        self.assert_status(
            failed,
            "failed",
            finished_at="2026-11-23T23:30:00Z",
            error_message="팟캐스트 생성 중 오류가 발생했습니다.",
            expires_at="2026-11-24T00:30:00Z",
        )

        self.write_tts_plan(failed)

        self.assert_status(
            failed,
            "failed",
            current_step="audio",
            finished_at="2026-11-23T23:30:00Z",
            error_message="음성 생성 중 오류가 발생했습니다.",
            expires_at="2026-11-24T00:30:00Z",
        )

    def test_unknown_and_malformed_run_ids_return_not_found(self):
        for run_id in ("550e8400-e29b-41d4-a716-446655440099", "not-a-uuid"):
            with self.subTest(run_id=run_id):
                response = self.client.get(f"/api/podcasts/{run_id}/status/")
                self.assertEqual(response.status_code, 404)


class PodcastDownloadTests(APITestCase):
    finished_at = datetime(2026, 11, 23, 23, 30, tzinfo=timezone.utc)
    expires_at = finished_at + timedelta(hours=1)

    @classmethod
    def setUpTestData(cls):
        cls.episode = Episode.objects.create(broadcast_date=date(2026, 11, 27))

    def setUp(self):
        temp_storage = TemporaryDirectory()
        self.addCleanup(temp_storage.cleanup)
        storage = Path(temp_storage.name)
        self.runs = storage / "runs"
        self.outputs = storage / "outputs"
        self.enterContext(
            self.settings(
                STORAGE_ROOT=storage,
                INPUTS_DIR=storage / "inputs",
                RUNS_DIR=self.runs,
                OUTPUTS_DIR=self.outputs,
            )
        )
        self.clock = self.enterContext(
            patch("django.utils.timezone.now", return_value=self.finished_at + timedelta(minutes=30))
        )

    def create_job(self, *, run_id=None, **fields):
        run = PipelineRun(episode=self.episode)
        if run_id is not None:
            run.pk = run_id
        run.manifest_key = f"runs/{run.pk}/manifest.json"
        run.save()
        return Job.objects.create(
            run=run, **{"status": Job.Status.SUCCEEDED, "finished_at": self.finished_at, **fields}
        )

    def write_audio(self, job, content, *, legacy=False):
        if legacy:
            path = self.runs / str(job.run_id) / "tts" / "episode.mp3"
        else:
            path = self.outputs / str(job.run_id) / "podcast.mp3"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)

    def download_url(self, job):
        return f"/api/podcasts/{job.run_id}/download/"

    def assert_download_url(self, job, expected):
        response = self.client.get(f"/api/podcasts/{job.run_id}/status/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["download_url"], expected)

    def test_streams_canonical_mp3_before_legacy_audio(self):
        job = self.create_job()
        content = b"ID3\x00\x80\xffcanonical"
        self.write_audio(job, b"legacy audio", legacy=True)
        self.write_audio(job, content)

        response = self.client.get(self.download_url(job), HTTP_ACCEPT="audio/mpeg")

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.streaming)
        self.assertEqual(response["Content-Type"], "audio/mpeg")
        self.assertEqual(
            response["Content-Disposition"], 'attachment; filename="podcast_20261127.mp3"'
        )
        self.assertEqual(response["Cache-Control"], "no-store")
        self.assertEqual(b"".join(response.streaming_content), content)
        self.assert_download_url(job, self.download_url(job))

    def test_uses_legacy_audio_when_canonical_file_is_missing(self):
        job = self.create_job()
        content = b"ID3\x00\xfflegacy"
        self.write_audio(job, content, legacy=True)

        response = self.client.get(self.download_url(job))

        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.streaming)
        self.assertEqual(b"".join(response.streaming_content), content)
        self.assert_download_url(job, self.download_url(job))

    def test_missing_and_empty_audio_return_not_found_without_download_link(self):
        job = self.create_job()
        for missing in (True, False):
            with self.subTest(missing=missing):
                if not missing:
                    self.write_audio(job, b"")
                    self.write_audio(job, b"", legacy=True)
                response = self.client.get(self.download_url(job), HTTP_ACCEPT="audio/mpeg")
                self.assertEqual(response.status_code, 404)
                self.assert_download_url(job, None)

    def test_unknown_and_noncanonical_run_ids_return_not_found(self):
        job = self.create_job(run_id=UUID("550e8400-e29b-41d4-a716-446655440001"))
        self.write_audio(job, b"podcast audio")
        for run_id in (
            "550e8400-e29b-41d4-a716-446655440099",
            "not-a-uuid",
            str(job.run_id).upper(),
            job.run_id.hex,
        ):
            with self.subTest(run_id=run_id):
                url = f"/api/podcasts/{run_id}/download/"
                response = self.client.get(url, HTTP_ACCEPT="audio/mpeg")
                self.assertEqual(response.status_code, 404)

    def test_unfinished_or_failed_job_returns_conflict_even_with_audio(self):
        for status in (Job.Status.QUEUED, Job.Status.RUNNING, Job.Status.FAILED):
            with self.subTest(status=status):
                finished_at = self.finished_at if status == Job.Status.FAILED else None
                job = self.create_job(status=status, finished_at=finished_at)
                self.write_audio(job, b"audio from an incomplete job")

                response = self.client.get(self.download_url(job), HTTP_ACCEPT="audio/mpeg")

                self.assertEqual(response.status_code, 409)
                self.assert_download_url(job, None)

    def test_audio_expires_at_exactly_one_hour_after_completion(self):
        job = self.create_job()
        self.write_audio(job, b"podcast audio")

        self.clock.return_value = self.expires_at - timedelta(microseconds=1)
        response = self.client.get(self.download_url(job))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(b"".join(response.streaming_content), b"podcast audio")
        self.assert_download_url(job, self.download_url(job))

        self.clock.return_value = self.expires_at
        response = self.client.get(self.download_url(job), HTTP_ACCEPT="audio/mpeg")
        self.assertEqual(response.status_code, 410)
        self.assert_download_url(job, None)
