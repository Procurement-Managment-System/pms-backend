from rest_framework import serializers


class DetailSerializer(serializers.Serializer):
    detail = serializers.CharField()


class SessionUserSerializer(serializers.Serializer):
    id = serializers.CharField()
    email = serializers.EmailField()
    name = serializers.CharField()
    roles = serializers.ListField(child=serializers.CharField())
    permissions = serializers.ListField(child=serializers.CharField())


class SessionSerializer(serializers.Serializer):
    authenticated = serializers.BooleanField()
    csrfToken = serializers.CharField()
    user = SessionUserSerializer(allow_null=True)


class LogoutSerializer(serializers.Serializer):
    authenticated = serializers.BooleanField()
    logoutUrl = serializers.CharField(required=False)
