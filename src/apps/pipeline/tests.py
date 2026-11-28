import subprocess
import sys
from datetime import date
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import SimpleTestCase, TestCase

from apps.podcasts.models import Episode

from .models import Job, PipelineRun
from .progress import get_current_step
from .worker import process_next_job


class WorkerTests(TestCase):
    def setUp(self):
        self.storage = Path(self.enterContext(TemporaryDirectory()))
        self.runs = self.storage / "runs"
        self.outputs = self.storage / "outputs"
        self.enterContext(
            self.settings(STORAGE_ROOT=self.storage, RUNS_DIR=self.runs, OUTPUTS_DIR=self.outputs)
        )
        episode = Episode.objects.create(broadcast_date=date(2026, 11, 27))
        run_id = uuid4()
        manifest_key = f"runs/{run_id}/manifest.json"
        self.run = PipelineRun.objects.create(id=run_id, episode=episode, manifest_key=manifest_key)
        self.job = Job.objects.create(run=self.run)
        self.manifest = self.storage / manifest_key
        self.manifest.parent.mkdir(parents=True)
        self.manifest.write_text("{}", encoding="utf-8")
        self.tts_plan = self.manifest.parent / "tts" / "plan.json"
        self.legacy_audio = self.tts_plan.parent / "episode.mp3"
        self.download_audio = self.outputs / str(run_id) / "podcast.mp3"

    def test_processes_oldest_job_with_the_same_run_id(self):
        next_run = PipelineRun.objects.create(episode=self.run.episode, manifest_key="other.json")
        next_job = Job.objects.create(run=next_run)

        def render_audio(command, check):
            self.job.refresh_from_db()
            self.assertEqual(self.job.status, Job.Status.RUNNING)
            self.assertEqual(get_current_step(self.job), Job.Step.SCRIPT)
            self.assertIsNotNone(self.job.started_at)
            self.tts_plan.parent.mkdir()
            self.tts_plan.write_text("{}", encoding="utf-8")
            self.assertEqual(get_current_step(self.job), Job.Step.AUDIO)
            self.legacy_audio.write_bytes(b"generated audio")

        with (
            patch.dict("os.environ", {"AX_VOICES_ROOT": ""}),
            patch("apps.pipeline.worker.subprocess.run", side_effect=render_audio) as render,
        ):
            self.assertTrue(process_next_job())

        render.assert_called_once_with(
            [
                sys.executable,
                "-m",
                "ax_podcast",
                "run",
                "--manifest",
                str(self.manifest),
                "--root",
                str(self.storage),
                "--runs-dir",
                str(self.runs),
                "--run-id",
                str(self.run.id),
                "--audio",
            ],
            check=True,
        )
        self.job.refresh_from_db()
        next_job.refresh_from_db()
        self.assertEqual(self.job.status, Job.Status.SUCCEEDED)
        self.assertEqual(self.job.current_step, Job.Step.AUDIO)
        self.assertIsNotNone(self.job.finished_at)
        self.assertEqual(self.job.error_message, "")
        self.assertEqual(next_job.status, Job.Status.QUEUED)
        self.assertEqual(self.download_audio.read_bytes(), b"generated audio")
        self.assertEqual(self.legacy_audio.read_bytes(), b"generated audio")

    def test_forwards_the_configured_voice_root_to_the_ai_cli(self):
        voice_root = str(self.storage / "voice references")
        self.legacy_audio.parent.mkdir()
        self.legacy_audio.write_bytes(b"generated audio")
        with (
            patch.dict("os.environ", {"AX_VOICES_ROOT": voice_root}),
            patch("apps.pipeline.worker.subprocess.run") as render,
        ):
            self.assertTrue(process_next_job())

        self.assertEqual(render.call_args.args[0][-2:], ["--voices-root", voice_root])

    def test_cli_failure_finishes_the_job_as_failed(self):
        with patch(
            "apps.pipeline.worker.subprocess.run",
            side_effect=subprocess.CalledProcessError(3, "ax_podcast"),
        ):
            self.assertTrue(process_next_job())

        self.job.refresh_from_db()
        self.assertEqual(self.job.status, Job.Status.FAILED)
        self.assertEqual(self.job.current_step, Job.Step.SCRIPT)
        self.assertIsNotNone(self.job.finished_at)
        self.assertIn("code 3", self.job.error_message)
        self.assertFalse(process_next_job())

    def test_missing_audio_finishes_the_job_as_failed_after_a_successful_exit(self):
        self.tts_plan.parent.mkdir()
        self.tts_plan.write_text("{}", encoding="utf-8")
        with patch("apps.pipeline.worker.subprocess.run"):
            self.assertTrue(process_next_job())

        self.tts_plan.unlink()
        self.job.refresh_from_db()
        self.assertEqual(self.job.status, Job.Status.FAILED)
        self.assertEqual(self.job.current_step, Job.Step.AUDIO)
        self.assertEqual(get_current_step(self.job), Job.Step.AUDIO)
        self.assertIn("did not produce podcast audio", self.job.error_message)

    def test_publish_failure_preserves_existing_audio_and_removes_temporary_copy(self):
        self.tts_plan.parent.mkdir()
        self.tts_plan.write_text("{}", encoding="utf-8")
        self.legacy_audio.write_bytes(b"new audio")
        self.download_audio.parent.mkdir(parents=True)
        self.download_audio.write_bytes(b"existing audio")

        with (
            patch("apps.pipeline.worker.subprocess.run"),
            patch("apps.pipeline.artifacts.replace", side_effect=OSError),
        ):
            self.assertTrue(process_next_job())

        self.job.refresh_from_db()
        self.assertEqual(self.job.status, Job.Status.FAILED)
        self.assertEqual(self.job.current_step, Job.Step.AUDIO)
        self.assertEqual(self.legacy_audio.read_bytes(), b"new audio")
        self.assertEqual(self.download_audio.read_bytes(), b"existing audio")
        self.assertEqual(list(self.download_audio.parent.iterdir()), [self.download_audio])

    def test_interrupted_job_persists_the_current_step(self):
        self.tts_plan.parent.mkdir()
        self.tts_plan.write_text("{}", encoding="utf-8")
        with patch("apps.pipeline.worker.subprocess.run", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                process_next_job()

        self.job.refresh_from_db()
        self.assertEqual(self.job.status, Job.Status.FAILED)
        self.assertEqual(self.job.current_step, Job.Step.AUDIO)
        self.assertIsNotNone(self.job.finished_at)

    def test_worker_leaves_the_queue_intact_without_the_ai_package(self):
        with patch("apps.pipeline.management.commands.run_worker.find_spec", return_value=None):
            with self.assertRaisesMessage(CommandError, "ax_podcast package must be installed"):
                call_command("run_worker", once=True)

        self.job.refresh_from_db()
        self.assertEqual(self.job.status, Job.Status.QUEUED)
        self.assertIsNone(self.job.started_at)


class WorkerRuntimeTests(SimpleTestCase):
    command_module = "apps.pipeline.management.commands.run_worker"

    def setUp(self):
        voice_root = Path(self.enterContext(TemporaryDirectory()))
        self.announcer_voice = voice_root / "refs" / "anchor.wav"
        self.announcer_voice.parent.mkdir()
        self.announcer_voice.write_bytes(b"announcer reference")
        self.config = SimpleNamespace(
            models={
                "p3": {
                    "provider": "gemini",
                    "model": "test-model",
                    "api_key_env": "PODCAST_GEMINI_KEY",
                },
                "j1": "offline:test-judge",
                "p5b": "anthropic:optional-model",
            },
            tts={"voices": {"ANNOUNCER": "refs/anchor.wav"}},
        )
        self.enterContext(
            patch.dict(
                "os.environ",
                {
                    "AX_VOICES_ROOT": str(voice_root),
                    "PODCAST_GEMINI_KEY": "configured-test-key",
                    "GEMINI_API_KEY": "",
                    "ANTHROPIC_API_KEY": "",
                },
            )
        )
        self.enterContext(patch(f"{self.command_module}._load_ai_config", return_value=self.config))
        self.find_spec = self.enterContext(
            patch(f"{self.command_module}.find_spec", return_value=object())
        )
        self.process = self.enterContext(
            patch(f"{self.command_module}.process_next_job", return_value=True)
        )

    def test_checks_tts_dependencies_before_polling(self):
        self.find_spec.side_effect = lambda name: None if name == "qwen_tts" else object()

        with self.assertRaisesMessage(CommandError, "qwen_tts"):
            call_command("run_worker", once=True)
        self.process.assert_not_called()

    def test_modal_checks_sdk_and_tokens_without_local_tts_dependencies(self):
        self.config.tts["backend"] = "modal"
        self.find_spec.side_effect = lambda name: None if name in {"modal", "torch", "qwen_tts"} else object()
        tokens = {"MODAL_TOKEN_ID": "", "MODAL_TOKEN_SECRET": ""}
        with patch.dict("os.environ", tokens):
            with self.assertRaisesMessage(CommandError, "ax-podcast[tts-remote]"):
                call_command("run_worker", once=True)
            self.find_spec.side_effect = lambda name: None if name in {"torch", "qwen_tts"} else object()
            with self.assertRaisesMessage(CommandError, "Set MODAL_TOKEN_ID"):
                call_command("run_worker", once=True)
            with patch.dict("os.environ", {"MODAL_TOKEN_ID": "test-id"}):
                with self.assertRaisesMessage(CommandError, "Set MODAL_TOKEN_SECRET"):
                    call_command("run_worker", once=True)
                self.process.assert_not_called()
                with patch.dict("os.environ", {"MODAL_TOKEN_SECRET": "test-secret"}):
                    call_command("run_worker", once=True)
        self.process.assert_called_once_with()

    def test_rejects_a_tts_only_config_before_polling(self):
        self.config.models = {}
        with self.assertRaisesMessage(CommandError, "Use the full AI configuration"):
            call_command("run_worker", once=True)
        self.process.assert_not_called()

    def test_uses_the_provider_specific_key_env(self):
        with patch.dict("os.environ", {"PODCAST_GEMINI_KEY": ""}):
            with self.assertRaisesMessage(CommandError, "Set PODCAST_GEMINI_KEY"):
                call_command("run_worker", once=True)
        self.process.assert_not_called()

        call_command("run_worker", once=True)
        self.process.assert_called_once_with()

    def test_checks_the_reference_audio_before_polling(self):
        self.announcer_voice.unlink()

        with self.assertRaisesMessage(CommandError, "readable reference audio for ANNOUNCER"):
            call_command("run_worker", once=True)
        self.process.assert_not_called()
