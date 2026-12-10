from rest_framework import serializers


class QuestSerializer(serializers.Serializer):
    code = serializers.CharField()
    title = serializers.CharField()
    why = serializers.CharField()
    xp = serializers.IntegerField()
    badge = serializers.CharField()
    href = serializers.CharField(allow_blank=True)
    status = serializers.ChoiceField(choices=["done", "active", "locked"])


class BadgeSerializer(serializers.Serializer):
    code = serializers.CharField()
    title = serializers.CharField()
    earned_at = serializers.DateTimeField()


class JourneySerializer(serializers.Serializer):
    """The candidate's journey: XP, level, quests and the badges they've earned."""

    xp = serializers.IntegerField()
    level = serializers.IntegerField()
    level_name = serializers.CharField()
    next_level_xp = serializers.IntegerField(allow_null=True)
    quests = QuestSerializer(many=True)
    badges = BadgeSerializer(many=True)
    new_badges = serializers.ListField(
        child=serializers.CharField(), help_text="Quest codes unlocked on this read (celebrate once)."
    )
