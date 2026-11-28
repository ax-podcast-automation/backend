import re
from datetime import UTC, date

from rest_framework import serializers

from apps.pipeline.models import Job


class ISODateField(serializers.DateField):
    def to_internal_value(self, data):
        if not isinstance(data, str) or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", data):
            self.fail("invalid", format="YYYY-MM-DD")
        parsed = super().to_internal_value(data)
        if parsed < date(1000, 1, 1):
            raise serializers.ValidationError("날짜는 1000-01-01 이후여야 합니다.")
        return parsed


class TextField(serializers.CharField):
    def to_internal_value(self, data):
        if not isinstance(data, str):
            self.fail("invalid")
        return super().to_internal_value(data)


class OrderField(serializers.IntegerField):
    def to_internal_value(self, data):
        if type(data) is not int:
            self.fail("invalid")
        return super().to_internal_value(data)


class ArticleInputSerializer(serializers.Serializer):
    title = TextField(max_length=300)
    published_date = ISODateField()
    body_text = TextField(trim_whitespace=False, max_length=50000)
    source_order = OrderField(min_value=1, max_value=5)

    def validate_title(self, value):
        if len(value.splitlines()) != 1:
            raise serializers.ValidationError("기사 제목은 한 줄이어야 합니다.")
        return value

    def validate_body_text(self, value):
        if not value.strip():
            raise serializers.ValidationError("기사 본문을 입력해 주세요.")
        return value


class PodcastCreateSerializer(serializers.Serializer):
    broadcast_date = ISODateField()
    sources = serializers.ListField(
        child=ArticleInputSerializer(),
        min_length=1,
        max_length=5,
        help_text="기사 1~5개를 보내고 source_order에 1부터 기사 수까지 한 번씩 지정합니다.",
    )

    def validate_sources(self, value):
        orders = {source["source_order"] for source in value}
        if orders != set(range(1, len(value) + 1)):
            raise serializers.ValidationError("기사 순서는 1부터 기사 수까지 중복 없이 지정해 주세요.")
        try:
            size = sum(len(source["body_text"].encode("utf-8")) for source in value)
        except UnicodeError as error:
            raise serializers.ValidationError("기사 본문의 문자 인코딩이 올바르지 않습니다.") from error
        if size > 128 * 1024:
            raise serializers.ValidationError("기사 본문은 전체 128 KiB까지 입력할 수 있습니다.")
        return value


class PodcastAcceptedSerializer(serializers.Serializer):
    episode_id = serializers.UUIDField(source="run.episode_id")
    run_id = serializers.UUIDField()
    status = serializers.SerializerMethodField()
    created_at = serializers.DateTimeField(default_timezone=UTC)

    def get_status(self, job) -> str:
        return Job.Status.QUEUED


class PodcastStatusSerializer(serializers.Serializer):
    run_id = serializers.UUIDField()
    status = serializers.ChoiceField(choices=Job.Status.choices)
    current_step = serializers.ChoiceField(choices=Job.Step.choices, allow_null=True)
    started_at = serializers.DateTimeField(default_timezone=UTC, allow_null=True)
    finished_at = serializers.DateTimeField(default_timezone=UTC, allow_null=True)
    error_message = serializers.CharField(allow_null=True)
    download_url = serializers.CharField(
        allow_null=True,
        help_text="다운로드 가능한 음성 파일의 상대 경로입니다.",
    )
    script_download_url = serializers.CharField(
        allow_null=True,
        help_text="다운로드 가능한 방송 대본의 상대 경로입니다.",
    )
    transcript_url = serializers.CharField(
        allow_null=True,
        help_text="재생 화면에서 사용할 대본과 구간 정보를 제공합니다.",
    )
    expires_at = serializers.DateTimeField(default_timezone=UTC, allow_null=True)


class TranscriptSegmentSerializer(serializers.Serializer):
    speaker = serializers.CharField()
    text = serializers.CharField()
    start_ms = serializers.IntegerField(min_value=0, allow_null=True)
    end_ms = serializers.IntegerField(min_value=0, allow_null=True)


class PodcastTranscriptSerializer(serializers.Serializer):
    segments = TranscriptSegmentSerializer(many=True)
