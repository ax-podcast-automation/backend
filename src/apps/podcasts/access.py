from datetime import timedelta
from uuid import uuid4

from django.conf import settings
from django.middleware.csrf import get_token
from django.utils import timezone
from drf_spectacular.utils import OpenApiParameter, extend_schema
from rest_framework import serializers
from rest_framework.permissions import BasePermission
from rest_framework.response import Response
from rest_framework.views import APIView

CREATION_SESSION_KEY = "podcast_creation_session_id"
SESSION_DURATION = timedelta(days=1)
CSRF_HEADER = OpenApiParameter("X-CSRFToken", str, OpenApiParameter.HEADER, required=True)


def get_or_create_podcast_session(request):
    session_id = request.session.get(CREATION_SESSION_KEY)
    if session_id is None:
        session_id = str(uuid4())
        request.session[CREATION_SESSION_KEY] = session_id
        request.session.set_expiry(timezone.now() + SESSION_DURATION)
        request.session.save()
    return session_id


class HasPodcastSession(BasePermission):
    message = "이 브라우저의 제작 세션에서 작업을 열 수 없습니다."

    def has_permission(self, request, view):
        return bool(request.session.get(CREATION_SESSION_KEY))


class PodcastSessionSerializer(serializers.Serializer):
    csrf_token = serializers.CharField()


class PodcastSessionView(APIView):
    authentication_classes = []

    @extend_schema(responses=PodcastSessionSerializer)
    def get(self, request):
        if settings.PODCAST_SESSION_JOBS_PER_HOUR:
            get_or_create_podcast_session(request)
        return Response({"csrf_token": get_token(request)}, headers={"Cache-Control": "no-store"})
