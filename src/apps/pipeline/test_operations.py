import io
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch
from uuid import uuid4

from botocore.exceptions import ClientError
from django.contrib.auth import get_user_model
from django.contrib.auth.models import Permission
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import connection, connections
from django.test import Client, TestCase, TransactionTestCase, override_settings
from django.urls import reverse
from django.utils import timezone
from rest_framework.test import APIClient

from apps.podcasts.access import CREATION_SESSION_KEY
from apps.podcasts.models import Episode, EpisodeSource
from apps.podcasts.services import register_podcast

from .locks import podcast_lock
from .models import ArtifactAudit, Job, PipelineRun
from .storage import AUDIO, MANIFEST, SCRIPT, TIMELINE, S3ArtifactStore, source_key, workspace_path
from .worker import process_next_job


DRAFT = {
    "broadcast_date": date(2026, 11, 27),
    "sources": [{
        "title": "기사 제목",
        "published_date": date(2026, 11, 20),
        "body_text": "기사의 원문입니다.",
        "source_order": 1,
    }],
}


class OperationsTests(TestCase):
    def setUp(self):
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(self.settings(
            STORAGE_ROOT=root, INPUTS_DIR=root / "inputs", RUNS_DIR=root / "runs", OUTPUTS_DIR=root / "outputs",
            PODCAST_RESULT_STORAGE="local", PODCAST_S3_BUCKET="test-bucket", PODCAST_S3_PREFIX="results",
            PODCAST_RETRY_DELAY=0,
        ))
        self.job = register_podcast(**DRAFT, creation_session_id=None)
        self.source = self.job.run.episode.sources.get()
        self.client = APIClient()
        session = self.client.session
        session_id = uuid4()
        session[CREATION_SESSION_KEY] = str(session_id)
        session.save()
        self.job.run.episode.creation_session_id = session_id
        self.job.run.episode.save(update_fields=["creation_session_id"])
        self.path = f"/api/podcasts/{self.job.run_id}"

    def write_results(self):
        uid = f"{self.job.run.episode_id}:opening:0"
        values = {
            AUDIO: b"0123456789",
            SCRIPT: json.dumps({
                "opening": [{"speaker": "ANNOUNCER", "turn_uid": uid, "text": "문장입니다."}],
                "segments": [], "closing": [],
            }).encode(),
            TIMELINE: json.dumps({
                "episode_id": str(self.job.run.episode_id), "version": 1, "duration_ms": 1000,
                "sentences": [{"index": 0, "turn_uid": uid, "text": "문장입니다.", "start_ms": 0, "end_ms": 1000}],
            }).encode(),
        }
        for key, value in values.items():
            path = workspace_path(self.job.run_id, key)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(value)
        return values

    def finish(self, age=timedelta()):
        self.write_results()
        self.job.status = Job.Status.SUCCEEDED
        self.job.artifact_state = Job.ArtifactState.READY
        self.job.result_storage = "local"
        self.job.finished_at = timezone.now() - age
        self.job.save()

    def test_local_range_and_content_expiry(self):
        self.finish()
        response = self.client.get(self.path + "/download/", HTTP_RANGE="bytes=3-6")
        self.assertEqual(response.status_code, 206)
        self.assertEqual(response["Content-Range"], "bytes 3-6/10")
        self.assertEqual(response["Content-Length"], "4")
        self.assertEqual(response["Cache-Control"], "no-store")
        self.assertEqual(b"".join(response.streaming_content), b"3456")
        suffix = self.client.get(self.path + "/download/", HTTP_RANGE="bytes=-3")
        self.assertEqual(b"".join(suffix.streaming_content), b"789")
        self.assertEqual(self.client.get(self.path + "/download/", HTTP_RANGE="bytes=10-").status_code, 416)
        self.assertEqual(self.client.head(self.path + "/download/")["Content-Length"], "10")
        self.assertEqual(self.client.get(self.path + "/transcript/").json()["segments"][0]["start_ms"], 0)
        self.assertContains(self.client.get(self.path + "/script/"), "문장입니다.")
        self.job.finished_at -= timedelta(hours=1)
        self.job.save(update_fields=["finished_at"])
        for endpoint in ("download", "script", "transcript"):
            self.assertEqual(self.client.get(f"{self.path}/{endpoint}/").status_code, 410)
        self.assertTrue(workspace_path(self.job.run_id, AUDIO).exists())

    def test_s3_reads_only_after_session_checks_and_forwards_range(self):
        self.finish()
        self.job.result_storage = "s3"
        self.job.save(update_fields=["result_storage"])
        client = Mock()
        store = S3ArtifactStore(client)
        key = store.prefix(self.job.run_id) + AUDIO
        client.head_object.return_value = {"ContentLength": 10}
        client.get_object.return_value = {"Body": io.BytesIO(b"34")}
        with patch("apps.podcasts.delivery.artifact_store", return_value=store) as factory:
            self.assertEqual(APIClient().get(self.path + "/download/").status_code, 403)
            factory.assert_not_called()
            response = self.client.get(self.path + "/download/", HTTP_RANGE="bytes=3-4")
            self.assertEqual(response.status_code, 206)
            self.assertEqual(b"".join(response.streaming_content), b"34")
        client.get_object.assert_called_once_with(Bucket="test-bucket", Key=key, Range="bytes=3-4")

    def test_s3_worker_retries_upload_without_rerendering(self):
        self.write_results()
        client = Mock()
        store = S3ArtifactStore(client)
        observed_keys = []

        def upload(filename, bucket, key, **options):
            self.job.refresh_from_db()
            self.assertEqual(self.job.status, Job.Status.RUNNING)
            self.assertEqual(self.job.artifact_state, Job.ArtifactState.STAGED)
            observed_keys.append(key)
            if len(observed_keys) == 2:
                raise ClientError({"Error": {"Code": "InternalError"}}, "PutObject")

        client.upload_file.side_effect = upload
        with (
            self.settings(PODCAST_RESULT_STORAGE="s3", PODCAST_MAX_UPLOAD_ATTEMPTS=2),
            patch("apps.pipeline.worker.subprocess.run") as render,
            patch("apps.pipeline.worker.artifact_store", return_value=store),
        ):
            self.assertTrue(process_next_job())
            self.job.refresh_from_db()
            self.assertEqual(self.job.status, Job.Status.QUEUED)
            self.assertIsNone(self.job.finished_at)
            self.assertTrue(process_next_job())

        render.assert_called_once()
        self.job.refresh_from_db()
        self.assertEqual(self.job.status, Job.Status.SUCCEEDED)
        self.assertEqual(self.job.result_storage, "s3")
        self.assertEqual(self.job.upload_attempts, 2)
        self.assertEqual(self.job.ai_attempts, 1)
        prefix = store.prefix(self.job.run_id)
        saved = {key.removeprefix(prefix) for key in observed_keys}
        self.assertEqual(saved, {AUDIO, SCRIPT, TIMELINE, MANIFEST, source_key(self.source.pk)})
        self.assertEqual([key for key in saved if key.endswith(".mp3")], [AUDIO])
        call_command("cleanup_podcasts", stdout=io.StringIO())
        self.assertFalse(workspace_path(self.job.run_id, AUDIO).exists())
        self.job.refresh_from_db()
        self.assertEqual(self.job.artifact_state, Job.ArtifactState.ARCHIVED)

    def test_workers_do_not_claim_a_live_job_and_recover_an_expired_lease(self):
        self.job.status = Job.Status.RUNNING
        self.job.lease_expires_at = timezone.now() + timedelta(minutes=1)
        self.job.ai_attempts = 1
        self.job.save()

        def render(*args, **kwargs):
            self.write_results()

        with (
            self.settings(PODCAST_MAX_AI_ATTEMPTS=2),
            patch("apps.pipeline.worker.subprocess.run", side_effect=render) as pipeline,
        ):
            self.assertFalse(process_next_job())
            self.job.lease_expires_at = timezone.now() - timedelta(seconds=1)
            self.job.save(update_fields=["lease_expires_at"])
            self.assertTrue(process_next_job())
            self.assertFalse(process_next_job())
        pipeline.assert_called_once()
        self.job.refresh_from_db()
        self.assertEqual(self.job.status, Job.Status.SUCCEEDED)
        self.assertEqual(self.job.ai_attempts, 2)

    def test_cleanup_dry_run_retries_s3_and_preserves_unfinished_jobs(self):
        self.finish(timedelta(days=30))
        episode_id = self.job.run.episode_id
        self.job.result_storage = "s3"
        self.job.save(update_fields=["result_storage"])
        queued = register_podcast(**DRAFT, creation_session_id=None)
        client = Mock()
        store = S3ArtifactStore(client)
        client.get_paginator.return_value.paginate.return_value = [
            {"Contents": [{"Key": store.prefix(self.job.run_id) + AUDIO}]},
        ]
        client.delete_objects.side_effect = [{"Errors": [{"Code": "AccessDenied"}]}, {}]
        output = io.StringIO()
        with patch("apps.pipeline.retention.artifact_store", return_value=store):
            call_command("cleanup_podcasts", dry_run=True, stdout=output)
            self.assertIn("delete artifacts", output.getvalue())
            client.delete_objects.assert_not_called()
            with self.assertRaises(CommandError):
                call_command("cleanup_podcasts", stdout=output)
            self.job.refresh_from_db()
            self.assertEqual(self.job.artifact_state, Job.ArtifactState.DELETING)
            self.assertTrue(workspace_path(self.job.run_id, AUDIO).exists())
            call_command("cleanup_podcasts", stdout=output)
            call_command("cleanup_podcasts", stdout=output)
        self.job.refresh_from_db()
        self.assertEqual(client.delete_objects.call_count, 2)
        self.assertEqual(self.job.artifact_state, Job.ArtifactState.DELETED)
        self.assertIsNotNone(self.job.artifacts_deleted_at)
        self.assertFalse(EpisodeSource.objects.filter(pk=self.source.pk).exists())
        self.assertTrue(workspace_path(queued.run_id, MANIFEST).exists())
        self.assertTrue(Job.objects.filter(pk=self.job.pk).exists())
        self.job.finished_at -= timedelta(days=61)
        self.job.save(update_fields=["finished_at"])
        call_command("cleanup_podcasts", stdout=output)
        self.assertFalse(Episode.objects.filter(pk=episode_id).exists())

    def test_admin_requires_permissions_and_enforces_thirty_days(self):
        self.finish(timedelta(hours=2))
        user = get_user_model().objects.create_user(username="operator", is_staff=True)
        admin_client = Client()
        bundle = reverse("admin:pipeline_job_artifacts", args=[self.job.pk])
        audio = reverse("admin:pipeline_job_audio", args=[self.job.pk])
        purge = reverse("admin:pipeline_job_purge", args=[self.job.pk])
        self.assertEqual(admin_client.get(bundle).status_code, 302)
        admin_client.force_login(user)
        self.assertEqual(admin_client.get(bundle).status_code, 403)
        user.user_permissions.add(Permission.objects.get(codename="view_job"))
        page = admin_client.get(bundle)
        self.assertContains(page, "기사의 원문입니다.")
        self.assertContains(page, "문장별 재생 시간")
        self.assertEqual(self.client.get(self.path + "/download/").status_code, 410)
        response = admin_client.get(audio, HTTP_RANGE="bytes=1-2")
        self.assertEqual(response.status_code, 206)
        self.assertEqual(b"".join(response.streaming_content), b"12")
        self.assertEqual(admin_client.post(purge).status_code, 403)
        self.job.finished_at -= timedelta(days=30)
        self.job.save(update_fields=["finished_at"])
        self.assertEqual(admin_client.get(audio).status_code, 410)
        self.assertNotContains(admin_client.get(bundle), "기사의 원문입니다.")
        user.user_permissions.add(Permission.objects.get(codename="purge_job_artifacts"))
        self.assertEqual(admin_client.get(purge).status_code, 405)
        self.assertEqual(admin_client.post(purge).status_code, 302)
        self.assertFalse(workspace_path(self.job.run_id, AUDIO).exists())
        self.assertTrue(ArtifactAudit.objects.filter(actor=user, action="delete", succeeded=True).exists())
        self.assertTrue(ArtifactAudit.objects.filter(actor=user, action="audio", succeeded=False).exists())


class AdmissionTests(TestCase):
    @override_settings(PODCAST_SESSION_JOBS_PER_HOUR=1, PODCAST_GLOBAL_JOBS_PER_HOUR=2)
    def test_session_and_global_limits_and_duplicate_submission(self):
        client = APIClient()
        csrf = client.get("/api/podcasts/session/")
        self.assertIn("sessionid", csrf.cookies)
        payload = json.loads(json.dumps(DRAFT, default=str))
        root = Path(self.enterContext(TemporaryDirectory()))
        with self.settings(STORAGE_ROOT=root, INPUTS_DIR=root / "inputs", RUNS_DIR=root / "runs"):
            first = client.post("/api/podcasts/", payload, format="json")
            self.assertEqual(first.status_code, 202)
            duplicate = client.post("/api/podcasts/", payload, format="json")
            self.assertEqual(duplicate.json(), first.json())
            payload["sources"][0]["title"] = "다른 제목"
            self.assertEqual(client.post("/api/podcasts/", payload, format="json").status_code, 429)
            self.assertEqual(APIClient().post("/api/podcasts/", payload, format="json").status_code, 202)
            self.assertEqual(APIClient().post("/api/podcasts/", payload, format="json").status_code, 429)

    def test_request_body_and_article_size_limits(self):
        client = APIClient()
        payload = json.loads(json.dumps(DRAFT, default=str))
        payload["sources"][0]["body_text"] = "가" * 50001
        self.assertEqual(client.post("/api/podcasts/", payload, format="json").status_code, 400)
        payload["sources"][0]["body_text"] = "a" * (512 * 1024)
        self.assertEqual(client.post("/api/podcasts/", payload, format="json").status_code, 413)
        self.assertFalse(Job.objects.exists())


class WorkerLockTests(TransactionTestCase):
    def test_worker_on_another_connection_cannot_take_an_occupied_slot(self):
        def compete():
            try:
                with podcast_lock("worker") as acquired:
                    return acquired
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as executor:
            with podcast_lock("worker") as acquired:
                self.assertTrue(acquired)
                self.assertFalse(executor.submit(compete).result(timeout=5))
            self.assertTrue(executor.submit(compete).result(timeout=5))

    def test_previous_job_insert_can_use_database_defaults_after_migration(self):
        episode = Episode.objects.create(broadcast_date=DRAFT["broadcast_date"])
        run = PipelineRun.objects.create(episode=episode, manifest_key="old.json")
        created_at = connection.ops.adapt_datetimefield_value(timezone.now())
        with connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO jobs (run_id, status, created_at, error_message) VALUES (%s, %s, %s, %s)",
                [run.pk.hex, Job.Status.QUEUED, created_at, ""],
            )
        job = run.job
        self.assertEqual(job.artifact_state, Job.ArtifactState.PENDING)
        self.assertEqual(job.ai_attempts, 0)
