from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [
        ("podcasts", "0002_podcast_invite"),
    ]

    operations = [
        migrations.AddField(
            model_name="episode",
            name="creation_session_id",
            field=models.UUIDField(null=True, editable=False),
        ),
    ]
