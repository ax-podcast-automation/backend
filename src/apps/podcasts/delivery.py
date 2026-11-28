import re

from django.http import Http404, HttpResponse, StreamingHttpResponse

from apps.pipeline.artifacts import read_download_script
from apps.pipeline.storage import AUDIO, artifact_store


def job_store(job):
    return artifact_store(job.result_storage or "local")


def _byte_span(header, size):
    match = re.fullmatch(r"bytes=([0-9]{0,20})-([0-9]{0,20})", header)
    if not match or not any(match.groups()):
        return None
    first, last = match.groups()
    if not first:
        suffix = int(last)
        return (max(0, size - suffix), size - 1) if suffix else None
    start = int(first)
    end = min(int(last), size - 1) if last else size - 1
    return (start, end) if start <= end else None


class _BoundedBody:
    def __init__(self, stream, remaining):
        self.stream = stream
        self.remaining = remaining

    def __iter__(self):
        while self.remaining:
            chunk = self.stream.read(min(self.remaining, 64 * 1024))
            if not chunk:
                break
            self.remaining -= len(chunk)
            yield chunk

    def close(self):
        self.stream.close()


def audio_response(request, job, attachment=True):
    store = job_store(job)
    size = store.size(job.run_id, AUDIO)
    if size is None:
        raise Http404("다운로드할 음성 파일을 찾을 수 없습니다.")

    headers = {"Accept-Ranges": "bytes", "Cache-Control": "no-store"}
    range_header = request.headers.get("Range")
    # A multipart range is optional and can be served as a full representation.
    ranged = (
        range_header and range_header.startswith("bytes=") and "," not in range_header
        and not request.headers.get("If-Range")
    )
    span = _byte_span(range_header, size) if ranged else None
    if ranged and span is None:
        return HttpResponse(status=416, headers={**headers, "Content-Range": f"bytes */{size}"})
    length = size
    if span:
        start, end = span
        length = end - start + 1
        headers["Content-Range"] = f"bytes {start}-{end}/{size}"
    mode = "attachment" if attachment else "inline"
    headers["Content-Disposition"] = f'{mode}; filename="podcast_{job.run.episode.broadcast_date:%Y%m%d}.mp3"'
    headers["Content-Length"] = str(length)
    code = 206 if span else 200
    if request.method == "HEAD":
        return HttpResponse(status=code, content_type="audio/mpeg", headers=headers)

    stream = store.open(job.run_id, AUDIO, span=span)
    if stream is None:
        raise Http404("다운로드할 음성 파일을 찾을 수 없습니다.")
    return StreamingHttpResponse(
        _BoundedBody(stream, length), status=code, content_type="audio/mpeg", headers=headers
    )


def script_response(job):
    script = read_download_script(job.run_id, job_store(job))
    if script is None:
        raise Http404("다운로드할 대본 파일을 찾을 수 없습니다.")
    filename = f"podcast_script_{job.run.episode.broadcast_date:%Y%m%d}.txt"
    return HttpResponse(script, content_type="text/plain; charset=utf-8", headers={
        "Content-Disposition": f'attachment; filename="{filename}"',
        "Cache-Control": "no-store",
    })
