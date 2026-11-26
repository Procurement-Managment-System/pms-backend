"""Private files remain readable after being moved to the archive volume."""

from pathlib import Path

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.core.files.storage import FileSystemStorage


def archive_storage():
    root = getattr(settings, "ARCHIVE_STORAGE_ROOT", "")
    if not root:
        raise ImproperlyConfigured("Archive storage is not configured.")
    archive = Path(root).resolve()
    primary = Path(settings.PRIVATE_MEDIA_ROOT).resolve()
    if archive == primary or archive in primary.parents or primary in archive.parents:
        raise ImproperlyConfigured("Archive storage must be outside private media.")
    if not archive.is_dir():
        raise ImproperlyConfigured("Archive storage is not mounted.")
    return FileSystemStorage(location=archive)


class PrivateDocumentStorage(FileSystemStorage):
    """Write new files to primary storage; read archived files privately."""

    def _archive_for(self, name):
        if not getattr(settings, "ARCHIVE_STORAGE_ROOT", ""):
            return None
        storage = archive_storage()
        return storage if storage.exists(name) else None

    def _open(self, name, mode="rb"):
        if super().exists(name):
            return super()._open(name, mode)
        storage = self._archive_for(name)
        if storage is not None:
            if mode not in {"r", "rb"}:
                raise OSError("Archived documents are read-only.")
            return storage.open(name, mode)
        return super()._open(name, mode)

    def exists(self, name):
        return super().exists(name) or self._archive_for(name) is not None

    def size(self, name):
        if super().exists(name):
            return super().size(name)
        storage = self._archive_for(name)
        if storage is not None:
            return storage.size(name)
        return super().size(name)


def private_document_storage():
    return PrivateDocumentStorage(location=settings.PRIVATE_MEDIA_ROOT)
