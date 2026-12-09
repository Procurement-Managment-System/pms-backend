"""Archive storage readiness, without exposing server paths."""

import os
import tempfile

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from drf_spectacular.utils import extend_schema, inline_serializer
from rest_framework import serializers
from rest_framework.authentication import SessionAuthentication
from rest_framework.response import Response
from rest_framework.views import APIView

from core.private_storage import archive_storage
from core.permissions import IsStrictSystemAdmin


class ArchiveStorageStatusView(APIView):
    authentication_classes = [SessionAuthentication]
    permission_classes = [IsStrictSystemAdmin]

    @extend_schema(responses=inline_serializer(name="ArchiveStorageStatus", fields={
        "ready": serializers.BooleanField(),
        "separate_disk": serializers.BooleanField(),
    }), tags=["ARCHIVING"])
    def get(self, request):
        try:
            archive = archive_storage()
            ready = self._can_write(archive.location)
            separate_disk = os.stat(archive.location).st_dev != os.stat(settings.PRIVATE_MEDIA_ROOT).st_dev
        except (ImproperlyConfigured, OSError):
            ready, separate_disk = False, False
        return Response({"ready": ready, "separate_disk": separate_disk})

    @staticmethod
    def _can_write(location):
        try:
            with tempfile.NamedTemporaryFile(prefix=".pms-archive-check-", dir=location):
                pass
        except OSError:
            return False
        return True
