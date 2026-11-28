from contextlib import closing
from os import walk
from pathlib import Path
from shutil import rmtree
from stat import S_ISREG

from django.conf import settings


AUDIO = "podcast.mp3"
SCRIPT = "episode_merged.json"
TIMELINE = "timeline.json"
MANIFEST = "manifest.json"

_RUN_PATHS = {
    AUDIO: ("tts", "episode.mp3"),
    SCRIPT: ("p4", SCRIPT),
    TIMELINE: ("tts", TIMELINE),
    MANIFEST: (MANIFEST,),
}


class ArtifactStorageError(Exception):
    pass


def source_key(source_id):
    return f"inputs/{source_id}.txt"


def workspace_path(run_id, key):
    if key.startswith("inputs/"):
        return settings.INPUTS_DIR / str(run_id) / key.removeprefix("inputs/")
    return settings.RUNS_DIR.joinpath(str(run_id), *_RUN_PATHS[key])


def file_size(path):
    try:
        info = path.lstat()
        if S_ISREG(info.st_mode) and info.st_size:
            with path.open("rb") as stream:
                if stream.read(1):
                    return info.st_size
    except OSError:
        pass
    return None


class LocalArtifactStore:
    def path(self, run_id, key):
        if key == AUDIO:
            published = settings.OUTPUTS_DIR / str(run_id) / AUDIO
            if file_size(published):
                return published
        return workspace_path(run_id, key)

    def size(self, run_id, key):
        return file_size(self.path(run_id, key))

    def open(self, run_id, key, span=None):
        path = self.path(run_id, key)
        try:
            info = path.lstat()
            if not S_ISREG(info.st_mode) or not info.st_size:
                return None
            stream = path.open("rb")
        except (FileNotFoundError, NotADirectoryError, IsADirectoryError, PermissionError):
            return None
        if span:
            stream.seek(span[0])
        return stream


class S3ArtifactStore:
    def __init__(self, client=None):
        import boto3
        from botocore.config import Config

        self.bucket = settings.PODCAST_S3_BUCKET
        self.root = settings.PODCAST_S3_PREFIX
        self.client = client or boto3.client(
            "s3", config=Config(connect_timeout=5, read_timeout=30, retries={"total_max_attempts": 3})
        )

    def prefix(self, run_id):
        return f"{self.root}/{run_id}/"

    def _request(self, method, run_id, key, **kwargs):
        from botocore.exceptions import BotoCoreError, ClientError

        try:
            return method(Bucket=self.bucket, Key=self.prefix(run_id) + key, **kwargs)
        except ClientError as error:
            if error.response["Error"]["Code"] in {"NoSuchKey", "NotFound", "404"}:
                return None
            raise ArtifactStorageError("S3 artifact request failed") from error
        except BotoCoreError as error:
            raise ArtifactStorageError("S3 artifact request failed") from error

    def size(self, run_id, key):
        response = self._request(self.client.head_object, run_id, key)
        if response:
            return response["ContentLength"] or None

    def open(self, run_id, key, span=None):
        options = {"Range": f"bytes={span[0]}-{span[1]}"} if span else {}
        response = self._request(self.client.get_object, run_id, key, **options)
        return response["Body"] if response else None

    def publish(self, run):
        from boto3.exceptions import S3UploadFailedError
        from botocore.exceptions import BotoCoreError, ClientError

        objects = {
            AUDIO: "audio/mpeg",
            SCRIPT: "application/json",
            TIMELINE: "application/json",
            MANIFEST: "application/json",
        }
        for source_id in run.episode.sources.values_list("pk", flat=True):
            objects[source_key(source_id)] = "text/plain; charset=utf-8"

        files = {key: workspace_path(run.pk, key) for key in objects}
        if any(not file_size(path) for path in files.values()):
            raise ArtifactStorageError("A required publication file is missing")

        try:
            for key, path in files.items():
                self.client.upload_file(
                    str(path), self.bucket, self.prefix(run.pk) + key,
                    ExtraArgs={"ContentType": objects[key], "CacheControl": "no-store"},
                )
        except (BotoCoreError, ClientError, S3UploadFailedError, OSError) as error:
            raise ArtifactStorageError("S3 publication failed") from error

    def delete(self, run_id):
        from botocore.exceptions import BotoCoreError, ClientError

        try:
            paginator = self.client.get_paginator("list_objects_v2")
            for page in paginator.paginate(Bucket=self.bucket, Prefix=self.prefix(run_id)):
                keys = [{"Key": obj["Key"]} for obj in page.get("Contents", [])]
                if not keys:
                    continue
                result = self.client.delete_objects(Bucket=self.bucket, Delete={"Objects": keys, "Quiet": True})
                if result.get("Errors"):
                    raise ArtifactStorageError("S3 returned object deletion errors")
        except (BotoCoreError, ClientError) as error:
            raise ArtifactStorageError("S3 deletion failed") from error


def artifact_store(kind=None):
    if (kind or settings.PODCAST_RESULT_STORAGE) == "s3":
        try:
            return S3ArtifactStore()
        except Exception as error:
            # Credential discovery and SDK initialization must not leak configuration via API errors.
            raise ArtifactStorageError("S3 client initialization failed") from error
    return LocalArtifactStore()


def read_text(store, run_id, key):
    body = store.open(run_id, key)
    if body is not None:
        with closing(body):
            try:
                return body.read().decode("utf-8")
            except UnicodeError:
                return None
            except Exception as error:
                raise ArtifactStorageError("Artifact body could not be read") from error


def remove_workspace(run_id, keep_local=False):
    if keep_local:
        keep = {workspace_path(run_id, key) for key in (SCRIPT, TIMELINE, MANIFEST)}
        if not file_size(settings.OUTPUTS_DIR.joinpath(str(run_id), AUDIO)):
            keep.add(workspace_path(run_id, AUDIO))
        run_dir = settings.RUNS_DIR / str(run_id)
        if not run_dir.exists():
            return

        def raise_walk_error(error):
            raise error

        for directory, dirs, files in walk(run_dir, topdown=False, onerror=raise_walk_error):
            parent = Path(directory)
            for name in files:
                if parent / name not in keep:
                    (parent / name).unlink(missing_ok=True)
            for name in dirs:
                child = parent / name
                if child.is_symlink():
                    child.unlink(missing_ok=True)
                elif not any(child.iterdir()):
                    child.rmdir()
        return

    for root in (settings.INPUTS_DIR, settings.RUNS_DIR, settings.OUTPUTS_DIR):
        path = root / str(run_id)
        try:
            rmtree(path)
        except FileNotFoundError:
            pass


def reset_render_workspace(run_id):
    run_dir = settings.RUNS_DIR / str(run_id)
    for path in run_dir.iterdir():
        if path.name == MANIFEST:
            continue
        if path.is_dir() and not path.is_symlink():
            rmtree(path)
        else:
            path.unlink()
