"""Verified, reversible movement of closed request attachments and receipts.

Copies are verified before committing archive metadata. Source deletion happens
only after the database transaction commits. A failed cleanup leaves both copies.
"""

import hashlib
import logging

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.core.files.storage import FileSystemStorage
from django.db import transaction
from rest_framework.exceptions import ValidationError

from core.private_storage import archive_storage

logger = logging.getLogger(__name__)


def request_document_names(requisition):
    names = set(requisition.attachments.exclude(file="").values_list("file", flat=True))
    names.update(requisition.payments.exclude(evidence="").values_list("evidence", flat=True))
    names.update(requisition.invoices.exclude(document="").values_list("document", flat=True))
    names.update(
        requisition.solicitations.values_list("invitations__quote__attachments__file", flat=True)
    )
    names.discard(None)
    names.discard("")
    return sorted(names)


def fingerprint(storage, name):
    digest = hashlib.sha256()
    size = 0
    with storage.open(name, "rb") as document:
        for chunk in document.chunks():
            digest.update(chunk)
            size += len(chunk)
    return size, digest.hexdigest()


def copy_verified(source, destination, name):
    expected = fingerprint(source, name)
    if not destination.exists(name):
        with source.open(name, "rb") as document:
            saved = destination.save(name, document)
        if saved != name:
            destination.delete(saved)
            raise OSError("Archive filename conflict.")
    if fingerprint(destination, name) != expected:
        raise OSError("Archive verification failed.")
    return expected


def _cleanup(source, destination, documents):
    for name, expected in documents:
        try:
            if source.exists(name) and fingerprint(source, name) == expected and fingerprint(destination, name) == expected:
                source.delete(name)
        except (OSError, ValueError):
            # The archive is committed and readable. Keep the primary copy on
            # any storage failure; never turn cleanup into data loss.
            logger.exception("Could not remove verified document copy: %s", name)


def move_request_documents(requisition, *, restore=False):
    names = request_document_names(requisition)
    if not names:
        return
    # Transfers must check physical copies. Application reads can fall back to the archive.
    primary = FileSystemStorage()
    if restore and all(primary.exists(name) for name in names) and not getattr(settings, "ARCHIVE_STORAGE_ROOT", ""):
        # Requests archived before document offloading can be restored normally.
        return
    try:
        archive = archive_storage()
        source, destination = (archive, primary) if restore else (primary, archive)
        documents = []
        for name in names:
            if source.exists(name):
                documents.append((name, copy_verified(source, destination, name)))
            elif not destination.exists(name):
                raise FileNotFoundError(name)
        transaction.on_commit(lambda: _cleanup(source, destination, documents))
    except ImproperlyConfigured:
        raise ValidationError({"detail": "Set up separate archive storage first."}) from None
    except (OSError, ValueError):
        logger.exception("Request document transfer failed for request %s", requisition.pk)
        raise ValidationError({"detail": "Documents could not be moved. Originals were kept. Try again."}) from None
