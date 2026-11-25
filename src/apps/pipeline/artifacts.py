from os import replace
from pathlib import Path
from shutil import copyfile
from stat import S_ISREG
from tempfile import TemporaryDirectory
from uuid import UUID

from django.conf import settings


def _download_audio_path(run_id: UUID) -> Path:
    return settings.OUTPUTS_DIR / str(run_id) / "podcast.mp3"


def _legacy_audio_path(run_id: UUID) -> Path:
    return settings.RUNS_DIR / str(run_id) / "tts" / "episode.mp3"


def _audio_available(path: Path) -> bool:
    try:
        metadata = path.lstat()
        if not S_ISREG(metadata.st_mode) or metadata.st_size == 0:
            return False
        with path.open("rb") as audio:
            return bool(audio.read(1))
    except OSError:
        return False


def find_download_audio(run_id: UUID) -> Path | None:
    for path in (_download_audio_path(run_id), _legacy_audio_path(run_id)):
        if _audio_available(path):
            return path
    return None


def publish_download_audio(run_id: UUID) -> bool:
    source = _legacy_audio_path(run_id)
    if not _audio_available(source):
        return False

    destination = _download_audio_path(run_id)
    destination.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(dir=destination.parent) as temporary_directory:
        temporary_audio = Path(temporary_directory) / destination.name
        copyfile(source, temporary_audio)
        if temporary_audio.stat().st_size == 0:
            return False
        replace(temporary_audio, destination)
    return True
