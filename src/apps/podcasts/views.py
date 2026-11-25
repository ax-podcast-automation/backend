from datetime import timedelta

from django.http import FileResponse
from django.shortcuts import get_object_or_404
from django.urls import reverse
from django.utils import timezone
from drf_spectacular.types import OpenApiTypes
from drf_spectacular.utils import OpenApiExample, OpenApiParameter, OpenApiResponse, extend_schema
from rest_framework import status
from rest_framework.exceptions import NotFound
from rest_framework.parsers import JSONParser
from rest_framework.renderers import JSONRenderer
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.pipeline.artifacts import find_download_audio
from apps.pipeline.models import Job
from apps.pipeline.progress import get_current_step

from .serializers import (
    PodcastAcceptedSerializer,
    PodcastCreateSerializer,
    PodcastStatusSerializer,
)
from .services import register_podcast

_RESULT_RETENTION = timedelta(hours=1)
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
    "expires_at": None,
}
_SUCCEEDED_EXAMPLE = {
    **_RUNNING_EXAMPLE,
    "status": "succeeded",
    "current_step": "audio",
    "finished_at": "2026-11-24T06:02:00Z",
    "download_url": "/api/podcasts/550e8400-e29b-41d4-a716-446655440002/download/",
    "expires_at": "2026-11-24T07:02:00Z",
}


def _get_expires_at(job):
    if job.finished_at and job.status in {Job.Status.SUCCEEDED, Job.Status.FAILED}:
        return job.finished_at + _RESULT_RETENTION
    return None


def _download_error_status(job, expires_at):
    if job.status != Job.Status.SUCCEEDED or expires_at is None:
        return status.HTTP_409_CONFLICT
    if timezone.now() >= expires_at:
        return status.HTTP_410_GONE
    return None


class PodcastCreateView(APIView):
    parser_classes = [JSONParser]

    @extend_schema(
        tags=["Podcasts"],
        summary="팟캐스트 생성 요청 등록",
        description="방송 배포 날짜와 기사 목록을 저장하고 팟캐스트 생성 작업을 대기열에 등록합니다.",
        request=PodcastCreateSerializer,
        responses={
            202: PodcastAcceptedSerializer,
            400: OpenApiResponse(
                response=OpenApiTypes.OBJECT,
                description="요청 필드 또는 기사 목록 검증 오류",
            ),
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
        job = register_podcast(**serializer.validated_data)
        return Response(PodcastAcceptedSerializer(job).data, status=status.HTTP_202_ACCEPTED)


class PodcastStatusView(APIView):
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
                },
                response_only=True,
                status_codes=["200"],
            ),
        ],
    )
    def get(self, request, run_id):
        job = get_object_or_404(Job, run_id=run_id)
        current_step = get_current_step(job)
        error_message = None
        if job.status == Job.Status.FAILED:
            error_message = _FAILED_MESSAGES.get(current_step, "팟캐스트 생성 중 오류가 발생했습니다.")

        expires_at = _get_expires_at(job)
        download_url = None
        if _download_error_status(job, expires_at) is None and find_download_audio(run_id):
            download_url = reverse("podcasts:download", kwargs={"run_id": run_id})

        serializer = PodcastStatusSerializer(
            {
                "run_id": job.run_id,
                "status": job.status,
                "current_step": current_step,
                "started_at": job.started_at,
                "finished_at": job.finished_at,
                "error_message": error_message,
                "download_url": download_url,
                "expires_at": expires_at,
            }
        )
        return Response(serializer.data)


class PodcastDownloadView(APIView):
    renderer_classes = [JSONRenderer]

    def perform_content_negotiation(self, request, force=False):
        # FileResponse sends the MP3 directly. DRF only renders error responses.
        return super().perform_content_negotiation(request, force=True)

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
        job = get_object_or_404(Job.objects.select_related("run__episode"), run_id=run_id)
        error_status = _download_error_status(job, _get_expires_at(job))
        if error_status is not None:
            return Response({"detail": _DOWNLOAD_ERRORS[error_status]}, status=error_status)

        audio_path = find_download_audio(run_id)
        if audio_path is None:
            raise NotFound("다운로드할 음성 파일을 찾을 수 없습니다.")
        try:
            audio = audio_path.open("rb")
        except (FileNotFoundError, NotADirectoryError, IsADirectoryError, PermissionError) as exc:
            raise NotFound("다운로드할 음성 파일을 찾을 수 없습니다.") from exc

        response = FileResponse(
            audio,
            as_attachment=True,
            filename=f"podcast_{job.run.episode.broadcast_date:%Y%m%d}.mp3",
            content_type="audio/mpeg",
        )
        response["Cache-Control"] = "no-store"
        return response
