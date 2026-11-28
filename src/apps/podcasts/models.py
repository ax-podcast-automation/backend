import uuid

from django.db import models


class PodcastInvite(models.Model):
    code_digest = models.CharField(max_length=64, unique=True)
    expires_at = models.DateTimeField()
    redeemed_at = models.DateTimeField(null=True, blank=True)


class Episode(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    broadcast_date = models.DateField()
    created_at = models.DateTimeField(auto_now_add=True)
    invite = models.ForeignKey(PodcastInvite, on_delete=models.SET_NULL, null=True, editable=False)
    creation_session_id = models.UUIDField(null=True, editable=False)

    class Meta:
        db_table = "episodes"


class EpisodeSource(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    episode = models.ForeignKey(
        Episode, on_delete=models.CASCADE, related_name="sources"
    )
    title = models.TextField()
    published_date = models.DateField()
    source_order = models.PositiveSmallIntegerField()
    storage_key = models.CharField(max_length=255)

    class Meta:
        db_table = "episode_sources"
        constraints = [
            models.UniqueConstraint(
                fields=["episode", "source_order"],
                name="unique_episode_source_order",
            ),
            models.CheckConstraint(
                condition=models.Q(source_order__range=(1, 5)),
                name="source_order_between_1_and_5",
            ),
        ]
