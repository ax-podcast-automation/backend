from django.urls import path

from .views import PodcastCreateView, PodcastDownloadView, PodcastStatusView

app_name = "podcasts"

urlpatterns = [
    path("", PodcastCreateView.as_view(), name="create"),
    path("<uuid:run_id>/status/", PodcastStatusView.as_view(), name="status"),
    path("<uuid:run_id>/download/", PodcastDownloadView.as_view(), name="download"),
]
