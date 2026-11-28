from importlib.util import find_spec
from os import getenv
from pathlib import Path
from time import sleep

from django.core.management.base import BaseCommand, CommandError

from ...worker import process_next_job


AI_MODULES = ("pydantic", "yaml", "numpy", "soundfile", "soxr")
TTS_RUNTIME = {
    "local": (("torch", "qwen_tts"), "tts"),
    "modal": (("modal",), "tts-remote"),
}
PROVIDER_RUNTIME = {
    "gemini": ("google.genai", "GEMINI_API_KEY"),
    "anthropic": ("anthropic", "ANTHROPIC_API_KEY"),
}


def _module_available(name):
    try:
        return find_spec(name) is not None
    except ModuleNotFoundError:
        return False


def _load_ai_config():
    from ax_podcast.config import Config
    from yaml import YAMLError

    try:
        return Config.load()
    except (OSError, YAMLError, ValueError, TypeError, AttributeError) as error:
        raise CommandError("Check the AI configuration selected by AX_CONFIG.") from error


def _check_provider_runtime(models):
    if not isinstance(models, dict) or not {"p3", "j1"} <= models.keys():
        raise CommandError("Use the full AI configuration, including the script and review model settings.")
    for stage, spec in models.items():
        # The current AI run skips P5b even when a model is listed in the preset.
        if stage == "p5b":
            continue
        if isinstance(spec, str):
            options = {"provider": spec.partition(":")[0]}
        elif isinstance(spec, dict):
            options = spec
        else:
            raise CommandError(f"Configure a valid AI provider for stage {stage}.")
        provider = options.get("provider")
        if provider not in PROVIDER_RUNTIME:
            continue

        module, default_key = PROVIDER_RUNTIME[provider]
        if not _module_available(module):
            raise CommandError(f"Install ax-podcast[providers] to provide {module} for the worker.")
        key_env = options.get("api_key_env", default_key)
        if not isinstance(key_env, str) or not key_env:
            raise CommandError(f"Configure a valid api_key_env for {provider}.")
        if not getenv(key_env, "").strip():
            raise CommandError(f"Set {key_env} in the worker environment.")


def _check_voice_references(tts):
    voices = tts.get("voices") or {}
    if not isinstance(voices, dict) or "ANNOUNCER" not in voices:
        raise CommandError("Configure ANNOUNCER reference audio in tts.voices.")

    root = Path(getenv("AX_VOICES_ROOT") or ".")
    for speaker, voice in voices.items():
        if isinstance(voice, str) and voice:
            path = root / voice
            try:
                if path.is_file():
                    with path.open("rb") as reference:
                        if reference.read(1):
                            continue
            except OSError:
                pass
        raise CommandError(f"Provide readable reference audio for {speaker}. Check AX_VOICES_ROOT.")


def check_ai_runtime():
    if not _module_available("ax_podcast"):
        raise CommandError("The ax_podcast package must be installed in the worker environment.")

    missing_modules = [module for module in AI_MODULES if not _module_available(module)]
    if missing_modules:
        missing = ", ".join(missing_modules)
        raise CommandError(f"Install the AI worker dependencies to provide missing modules ({missing}).")

    config = _load_ai_config()
    backend = config.tts.get("backend", "local") if isinstance(config.tts, dict) else None
    if not isinstance(backend, str) or backend not in TTS_RUNTIME:
        raise CommandError("Set tts.backend to 'local' or 'modal' in the AI configuration.")

    modules, extra = TTS_RUNTIME[backend]
    missing_modules = [module for module in modules if not _module_available(module)]
    if missing_modules:
        missing = ", ".join(missing_modules)
        raise CommandError(f"Install ax-podcast[{extra}] to provide missing worker modules ({missing}).")

    if backend == "modal":
        for key in ("MODAL_TOKEN_ID", "MODAL_TOKEN_SECRET"):
            if not getenv(key, "").strip():
                raise CommandError(f"Set {key} in the worker environment.")

    _check_provider_runtime(config.models)
    _check_voice_references(config.tts)


class Command(BaseCommand):
    help = "Process queued podcasts with the installed ax_podcast package."

    def add_arguments(self, parser):
        parser.add_argument("--once", action="store_true", help="Process at most one queued job.")

    def handle(self, *args, **options):
        marker = getenv("PODCAST_WORKER_READY_FILE")
        ready = Path(marker) if marker else None
        if ready:
            ready.unlink(missing_ok=True)
        check_ai_runtime()

        try:
            while True:
                if ready:
                    ready.touch(mode=0o600)
                processed = process_next_job()
                if options["once"]:
                    return
                if not processed:
                    sleep(1)
        except KeyboardInterrupt:
            return
        finally:
            if ready:
                ready.unlink(missing_ok=True)
