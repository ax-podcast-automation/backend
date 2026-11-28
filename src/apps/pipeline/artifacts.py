import json
from dataclasses import dataclass
from os import replace
from pathlib import Path
from shutil import copyfile
from stat import S_ISREG
from tempfile import TemporaryDirectory
from typing import TypedDict
from uuid import UUID

from django.conf import settings


_SPEAKER_LABELS = {"ANNOUNCER": "진행자", "ANCHOR": "앵커", "REPORTER": "리포터"}


@dataclass(frozen=True)
class _ScriptTurn:
    uid: str | None
    speaker: str
    text: str


class TranscriptSegment(TypedDict):
    speaker: str
    text: str
    start_ms: int | None
    end_ms: int | None


def _download_audio_path(run_id: UUID) -> Path:
    return settings.OUTPUTS_DIR / str(run_id) / "podcast.mp3"


def _legacy_audio_path(run_id: UUID) -> Path:
    return settings.RUNS_DIR / str(run_id) / "tts" / "episode.mp3"


def _artifact_available(path: Path) -> bool:
    try:
        metadata = path.lstat()
        if not S_ISREG(metadata.st_mode) or metadata.st_size == 0:
            return False
        with path.open("rb") as artifact:
            return bool(artifact.read(1))
    except OSError:
        return False


def find_download_audio(run_id: UUID) -> Path | None:
    for path in (_download_audio_path(run_id), _legacy_audio_path(run_id)):
        if _artifact_available(path):
            return path
    return None


def publish_download_audio(run_id: UUID) -> bool:
    source = _legacy_audio_path(run_id)
    if not _artifact_available(source):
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


def _read_json_artifact(path: Path) -> object:
    if not _artifact_available(path):
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _read_script_turns(run_id: UUID) -> list[_ScriptTurn]:
    episode = _read_json_artifact(settings.RUNS_DIR / str(run_id) / "p4" / "episode_merged.json")
    if not isinstance(episode, dict):
        return []

    opening, segments, closing = (episode.get(name) for name in ("opening", "segments", "closing"))
    if not all(isinstance(section, list) for section in (opening, segments, closing)):
        return []

    groups = [opening]
    for segment in segments:
        if not isinstance(segment, dict) or not isinstance(segment.get("turns"), list):
            return []
        groups.append(segment["turns"])
    groups.append(closing)

    script = []
    for turns in groups:
        for turn in turns:
            if not isinstance(turn, dict):
                return []
            speaker, text = turn.get("speaker"), turn.get("text")
            if not isinstance(speaker, str) or speaker not in _SPEAKER_LABELS or not isinstance(text, str):
                return []
            uid = turn.get("turn_uid")
            script.append(_ScriptTurn(uid if isinstance(uid, str) and uid else None, speaker, text.strip()))
    return script


def read_download_script(run_id: UUID) -> str | None:
    lines = [
        f"{_SPEAKER_LABELS[turn.speaker]}: {turn.text}"
        for turn in _read_script_turns(run_id)
        if turn.text
    ]
    return "\n\n".join(lines) + "\n" if lines else None


def _read_sentence_timeline(run_id: UUID, episode_id: UUID, turns: list[_ScriptTurn]) -> list[TranscriptSegment]:
    timeline = _read_json_artifact(settings.RUNS_DIR / str(run_id) / "tts" / "timeline.json")
    if not isinstance(timeline, dict) or timeline.get("episode_id") != str(episode_id):
        return []
    if type(timeline.get("version")) is not int or timeline["version"] != 1:
        return []

    sentences, duration = timeline.get("sentences"), timeline.get("duration_ms")
    if not isinstance(sentences, list) or type(duration) is not int or duration <= 0:
        return []

    turns_by_uid = {turn.uid: turn for turn in turns if turn.uid}
    segments: list[TranscriptSegment] = []
    sentence_turns: list[str] = []
    previous_end = 0
    for index, sentence in enumerate(sentences):
        if not isinstance(sentence, dict) or sentence.get("index") != index:
            return []
        uid, text = sentence.get("turn_uid"), sentence.get("text")
        if not isinstance(uid, str) or uid not in turns_by_uid or not isinstance(text, str) or not text.strip():
            return []
        start_ms, end_ms = sentence.get("start_ms"), sentence.get("end_ms")
        if type(start_ms) is not int or type(end_ms) is not int or not previous_end <= start_ms < end_ms <= duration:
            return []
        segments.append({
            "speaker": _SPEAKER_LABELS[turns_by_uid[uid].speaker],
            "text": text,
            "start_ms": start_ms,
            "end_ms": end_ms,
        })
        if not sentence_turns or sentence_turns[-1] != uid:
            sentence_turns.append(uid)
        previous_end = end_ms

    return segments if sentence_turns == [turn.uid for turn in turns] else []


def read_playback_transcript(run_id: UUID, episode_id: UUID) -> list[TranscriptSegment]:
    turns = [turn for turn in _read_script_turns(run_id) if turn.text]
    if not turns:
        return []
    timeline = _read_sentence_timeline(run_id, episode_id, turns)
    return timeline or [
        {"speaker": _SPEAKER_LABELS[turn.speaker], "text": turn.text, "start_ms": None, "end_ms": None}
        for turn in turns
    ]
