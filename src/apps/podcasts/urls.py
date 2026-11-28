from django.urls import path

from .access import PodcastSessionView
from .views import (
    PodcastCreateView,
    PodcastDownloadView,
    PodcastScriptDownloadView,
    PodcastStatusView,
    PodcastTranscriptView,
)

app_name = "podcasts"

urlpatterns = [
    path("", PodcastCreateView.as_view(), name="create"),
    path("session/", PodcastSessionView.as_view(), name="session"),
    path("<uuid:run_id>/status/", PodcastStatusView.as_view(), name="status"),
    path("<uuid:run_id>/download/", PodcastDownloadView.as_view(), name="download"),
    path("<uuid:run_id>/script/", PodcastScriptDownloadView.as_view(), name="download-script"),
    path("<uuid:run_id>/transcript/", PodcastTranscriptView.as_view(), name="transcript"),
]
