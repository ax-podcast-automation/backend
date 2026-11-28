from io import BytesIO

from django.conf import settings
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils import timezone
from django.utils.decorators import method_decorator
from django.views.decorators.csrf import csrf_protect
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiExample, OpenApiParameter, OpenApiResponse, extend_schema
from rest_framework import status
from rest_framework.exceptions import APIException, NotFound
from rest_framework.parsers import JSONParser
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.pipeline.artifacts import read_download_script, read_playback_transcript
from apps.pipeline.models import Job
from apps.pipeline.progress import get_current_step
from apps.pipeline.retention import UNAVAILABLE_STATES, user_expiry
from apps.pipeline.storage import AUDIO, ArtifactStorageError

from .access import CREATION_SESSION_KEY, CSRF_HEADER, HasPodcastSession, get_or_create_podcast_session
from .delivery import audio_response, job_store, script_response
from .serializers import (
    PodcastAcceptedSerializer,
    PodcastCreateSerializer,
    PodcastStatusSerializer,
    PodcastTranscriptSerializer,
)
from .services import AdmissionRejected, submit_podcast

_FAILED_MESSAGES = {
    Job.Step.SCRIPT: "대본 생성 중 오류가 발생했습니다.",
    Job.Step.AUDIO: "음성 생성 중 오류가 발생했습니다.",
}
_DOWNLOAD_ERRORS = {
    status.HTTP_409_CONFLICT: "팟캐스트 생성이 완료된 작업만 다운로드할 수 있습니다.",
    status.HTTP_410_GONE: "음성 파일의 다운로드 기간이 만료되었습니다.",
}

_RUNNING_EXAMPLE = {
    "run_id": "550e8400-e29b-41d4-a716-446655440002",
    "status": "running",
    "current_step": "script",
    "started_at": "2026-11-24T06:00:02Z",
    "finished_at": None,
    "error_message": None,
    "download_url": None,
    "script_download_url": None,
    "transcript_url": None,
    "expires_at": None,
}
_SUCCEEDED_EXAMPLE = {
    **_RUNNING_EXAMPLE,
    "status": "succeeded",
    "current_step": "audio",
    "finished_at": "2026-11-24T06:02:00Z",
    "download_url": "/api/podcasts/550e8400-e29b-41d4-a716-446655440002/download/",
    "script_download_url": "/api/podcasts/550e8400-e29b-41d4-a716-446655440002/script/",
    "transcript_url": "/api/podcasts/550e8400-e29b-41d4-a716-446655440002/transcript/",
    "expires_at": "2026-11-24T07:02:00Z",
}


def _download_error_status(job, expires_at):
    if job.status != Job.Status.SUCCEEDED or expires_at is None:
        return status.HTTP_409_CONFLICT
    if timezone.now() >= expires_at:
        return status.HTTP_410_GONE
    if job.artifact_state in UNAVAILABLE_STATES:
        return status.HTTP_404_NOT_FOUND
    return None


class PodcastSessionRequiredView(APIView):
    authentication_classes = []
    permission_classes = [HasPodcastSession]

    def handle_exception(self, exc):
        if isinstance(exc, ArtifactStorageError):
            return Response({"detail": "결과 저장소에 일시적으로 연결할 수 없습니다."}, status=503)
        return super().handle_exception(exc)

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response["Cache-Control"] = "no-store"
        return response

    def get_job(self, request, run_id):
        return get_object_or_404(
            Job.objects.select_related("run__episode"),
            run_id=run_id,
            run__episode__creation_session_id=request.session[CREATION_SESSION_KEY],
        )


class RequestTooLarge(APIException):
    status_code = 413
    default_detail = "요청 본문은 최대 512 KiB까지 허용됩니다."


class PodcastJSONParser(JSONParser):
    def parse(self, stream, media_type=None, parser_context=None):
        limit = settings.PODCAST_MAX_REQUEST_BYTES
        body = stream.read(limit + 1)
        if len(body) > limit:
            raise RequestTooLarge()
        return super().parse(BytesIO(body), media_type, parser_context)


@method_decorator(csrf_protect, name="dispatch")
class PodcastCreateView(APIView):
    authentication_classes = []
    parser_classes = [PodcastJSONParser]

    @extend_schema(
        tags=["Podcasts"],
        summary="팟캐스트 생성 요청 등록",
        description=(
            "방송 배포 날짜와 기사 목록으로 팟캐스트 생성 작업을 등록합니다. "
            "GET /api/podcasts/session/에서 받은 CSRF 토큰과 쿠키를 사용합니다."
        ),
        parameters=[CSRF_HEADER],
        request=PodcastCreateSerializer,
        responses={
            202: PodcastAcceptedSerializer,
            400: OpenApiResponse(
                response=OpenApiTypes.OBJECT,
                description="요청 필드 또는 기사 목록 검증 오류",
            ),
            413: OpenApiResponse(description="요청 크기 제한"),
            429: OpenApiResponse(description="생성 요청 한도"),
        },
        examples=[
            OpenApiExample(
                "팟캐스트 생성 요청",
                request_only=True,
                value={
                    "broadcast_date": "2026-11-27",
                    "sources": [
                        {
                            "title": "수강신청 제도 변경",
                            "published_date": "2026-11-20",
                            "body_text": "학교는 다음 학기부터 수강신청 제도를 변경한다.",
                            "source_order": 1,
                        }
                    ],
                },
            ),
            OpenApiExample(
                "접수 완료",
                response_only=True,
                status_codes=["202"],
                value={
                    "episode_id": "550e8400-e29b-41d4-a716-446655440001",
                    "run_id": "550e8400-e29b-41d4-a716-446655440002",
                    "status": "queued",
                    "created_at": "2026-11-24T06:00:00Z",
                },
            ),
            OpenApiExample(
                "기사 순서 오류",
                response_only=True,
                status_codes=["400"],
                value={"sources": ["기사 순서는 1부터 기사 수까지 중복 없이 지정해 주세요."]},
            ),
        ],
    )
    def post(self, request):
        serializer = PodcastCreateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        try:
            job = submit_podcast(
                **serializer.validated_data, creation_session_id=get_or_create_podcast_session(request)
            )
        except AdmissionRejected as error:
            return Response({"detail": str(error)}, status=429, headers={"Cache-Control": "no-store"})
        return Response(PodcastAcceptedSerializer(job).data, status=202, headers={"Cache-Control": "no-store"})


class PodcastStatusView(PodcastSessionRequiredView):
    @extend_schema(
        tags=["Podcasts"],
        summary="팟캐스트 생성 상태 조회",
        responses={
            200: PodcastStatusSerializer,
            404: OpenApiResponse(description="유효한 작업 ID를 찾을 수 없습니다."),
        },
        examples=[
            OpenApiExample(
                "대기 중",
                value={
                    **_RUNNING_EXAMPLE,
                    "status": "queued",
                    "current_step": None,
                    "started_at": None,
                },
                response_only=True,
                status_codes=["200"],
            ),
            OpenApiExample(
                "진행 중",
                value=_RUNNING_EXAMPLE,
                response_only=True,
                status_codes=["200"],
            ),
            OpenApiExample(
                "생성 완료",
                value=_SUCCEEDED_EXAMPLE,
                response_only=True,
                status_codes=["200"],
            ),
            OpenApiExample(
                "생성 실패",
                value={
                    **_SUCCEEDED_EXAMPLE,
                    "status": "failed",
                    "error_message": _FAILED_MESSAGES[Job.Step.AUDIO],
                    "download_url": None,
                    "script_download_url": None,
                    "transcript_url": None,
                },
                response_only=True,
                status_codes=["200"],
            ),
        ],
    )
    def get(self, request, run_id):
        job = self.get_job(request, run_id)
        current_step = get_current_step(job)
        error_message = None
        if job.status == Job.Status.FAILED:
            error_message = _FAILED_MESSAGES.get(current_step, "팟캐스트 생성 중 오류가 발생했습니다.")

        expires_at = user_expiry(job)
        download_url = None
        script_download_url = None
        transcript_url = None
        if _download_error_status(job, expires_at) is None:
            store = job_store(job)
            if store.size(run_id, AUDIO):
                download_url = reverse("podcasts:download", kwargs={"run_id": run_id})
            if read_download_script(run_id, store):
                script_download_url = reverse("podcasts:download-script", kwargs={"run_id": run_id})
                transcript_url = reverse("podcasts:transcript", kwargs={"run_id": run_id})

        serializer = PodcastStatusSerializer(
            {
                "run_id": job.run_id,
                "status": job.status,
                "current_step": current_step,
                "started_at": job.started_at,
                "finished_at": job.finished_at,
                "error_message": error_message,
                "download_url": download_url,
                "script_download_url": script_download_url,
                "transcript_url": transcript_url,
                "expires_at": expires_at,
            }
        )
        return Response(serializer.data, headers={"Cache-Control": "no-store"})


class ResultDownloadView(PodcastSessionRequiredView):
    renderer_classes = [JSONRenderer]

    def perform_content_negotiation(self, request, force=False):
        # The download uses its own media type. DRF only renders error responses.
        return super().perform_content_negotiation(request, force=True)

    def access_error(self, job, expired_message=None, unfinished_message=None):
        error = _download_error_status(job, user_expiry(job))
        if error == status.HTTP_404_NOT_FOUND:
            raise NotFound("결과물을 찾을 수 없습니다.")
        if error:
            message = {
                status.HTTP_410_GONE: expired_message,
                status.HTTP_409_CONFLICT: unfinished_message,
            }.get(error) or _DOWNLOAD_ERRORS[error]
            return Response({"detail": message}, status=error)


class PodcastDownloadView(ResultDownloadView):
    @extend_schema(
        tags=["Podcasts"],
        summary="팟캐스트 음성 다운로드",
        parameters=[
            OpenApiParameter(
                name="Content-Disposition",
                type=str,
                location=OpenApiParameter.HEADER,
                response=[200],
                description='attachment; filename="podcast_20261127.mp3"',
            ),
            OpenApiParameter(
                name="Cache-Control",
                type=str,
                location=OpenApiParameter.HEADER,
                response=[200],
                description="no-store",
            ),
        ],
        responses={
            (200, "audio/mpeg"): OpenApiResponse(
                response=OpenApiTypes.BINARY,
                description="팟캐스트 MP3 파일",
            ),
            (206, "audio/mpeg"): OpenApiResponse(OpenApiTypes.BINARY, description="오디오 구간"),
            416: OpenApiResponse(description="유효하지 않은 오디오 범위"),
            404: OpenApiResponse(
                response=OpenApiTypes.OBJECT,
                description="작업 또는 음성 파일을 찾을 수 없습니다.",
            ),
            409: OpenApiResponse(
                response=OpenApiTypes.OBJECT,
                description=_DOWNLOAD_ERRORS[status.HTTP_409_CONFLICT],
            ),
            410: OpenApiResponse(
                response=OpenApiTypes.OBJECT,
                description=_DOWNLOAD_ERRORS[status.HTTP_410_GONE],
            ),
        },
    )
    def get(self, request, run_id):
        job = self.get_job(request, run_id)
        return self.access_error(job) or audio_response(request, job)


class PodcastScriptDownloadView(ResultDownloadView):
    @extend_schema(
        tags=["Podcasts"],
        summary="팟캐스트 대본 다운로드",
        responses={
            (200, "text/plain"): OpenApiResponse(
                response=OpenApiTypes.STR,
                description="UTF-8 방송 대본 TXT 파일",
            ),
            404: OpenApiResponse(description="작업 또는 대본 파일을 찾을 수 없습니다."),
            409: OpenApiResponse(description=_DOWNLOAD_ERRORS[status.HTTP_409_CONFLICT]),
            410: OpenApiResponse(description="대본 파일의 다운로드 기간이 만료되었습니다."),
        },
    )
    def get(self, request, run_id):
        job = self.get_job(request, run_id)
        return self.access_error(job, "대본 파일의 다운로드 기간이 만료되었습니다.") or script_response(job)


class PodcastTranscriptView(ResultDownloadView):
    @extend_schema(
        tags=["Podcasts"],
        summary="재생 화면 대본 조회",
        description="완성 대본과 문장별 재생 시간을 반환합니다. 문장별 시간이 없으면 대본의 start_ms와 end_ms는 null입니다.",
        responses={
            200: PodcastTranscriptSerializer,
            404: OpenApiResponse(description="작업 또는 대본 파일을 찾을 수 없습니다."),
            409: OpenApiResponse(description="팟캐스트 생성이 진행 중이거나 실패했습니다."),
            410: OpenApiResponse(description="대본 조회 기간이 만료되었습니다."),
        },
    )
    def get(self, request, run_id):
        job = self.get_job(request, run_id)
        error = self.access_error(
            job, "대본 조회 기간이 만료되었습니다.", "팟캐스트 생성이 완료된 작업의 대본만 조회할 수 있습니다."
        )
        if error is not None:
            return error

        segments = read_playback_transcript(run_id, job.run.episode_id, job_store(job))
        if not segments:
            raise NotFound("조회할 대본 파일을 찾을 수 없습니다.")

        serializer = PodcastTranscriptSerializer({"segments": segments})
        return Response(serializer.data, headers={"Cache-Control": "no-store"})
