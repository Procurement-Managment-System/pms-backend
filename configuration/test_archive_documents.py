"""Archive transfers must preserve documents through failures and rollback."""

import tempfile
from datetime import timedelta
from pathlib import Path
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.contrib.contenttypes.models import ContentType
from django.core.files.base import ContentFile
from django.core.files.storage import FileSystemStorage
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from core.private_storage import PrivateDocumentStorage, archive_storage
from requisitions.models import Requisition, RequisitionAttachment
from .models import ArchivedDocument, RetentionPolicy


class ArchiveDocumentTests(APITestCase):
    def setUp(self):
        primary = self.enterContext(tempfile.TemporaryDirectory())
        archive = self.enterContext(tempfile.TemporaryDirectory())
        self.enterContext(override_settings(
            MEDIA_ROOT=primary, PRIVATE_MEDIA_ROOT=Path(primary), ARCHIVE_STORAGE_ROOT=archive,
        ))
        self.primary = FileSystemStorage(location=primary)
        self.archive = archive_storage()
        self.admin = get_user_model().objects.create_user(username="archive-files-admin", is_staff=True)
        self.client.force_authenticate(self.admin)
        RetentionPolicy.objects.create(retention_years="0.003")
        self.requisition = Requisition.objects.create(
            requester=self.admin, title="Closed request", status="REJECTED",
        )
        self.attachment = RequisitionAttachment.objects.create(
            requisition=self.requisition, file=ContentFile(b"Private supporting document", name="proof.txt"),
            original_name="proof.txt", uploaded_by=self.admin,
        )
        Requisition.objects.filter(pk=self.requisition.pk).update(updated_at=timezone.now() - timedelta(days=3))
        self.name = self.attachment.file.name

    def archive_request(self):
        with self.captureOnCommitCallbacks(execute=True):
            return self.client.post(f"/api/archive/requisitions/{self.requisition.pk}/archive/")

    def test_archive_moves_bytes_and_private_file_remains_readable_then_restores(self):
        response = self.archive_request()
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(self.primary.exists(self.name))
        self.assertTrue(self.archive.exists(self.name))
        self.attachment.refresh_from_db()
        self.assertEqual(self.attachment.file.name, self.name)
        with self.attachment.file.open("rb") as document:
            self.assertEqual(document.read(), b"Private supporting document")
        self.assertEqual(self.attachment.file.size, len(b"Private supporting document"))
        with self.captureOnCommitCallbacks(execute=True):
            restored = self.client.post(f"/api/archive/requisitions/{self.requisition.pk}/restore/")
        self.assertEqual(restored.status_code, 200, restored.data)
        self.assertTrue(self.primary.exists(self.name))
        self.assertFalse(self.archive.exists(self.name))

    def test_individual_restore_copies_bytes_before_deleting_archive(self):
        with self.primary.open(self.name, "rb") as document:
            self.assertEqual(self.archive.save(self.name, document), self.name)
        self.primary.delete(self.name)
        entry = ArchivedDocument.objects.create(
            content_type=ContentType.objects.get_for_model(self.attachment),
            object_id=self.attachment.pk,
            field_name="file",
            record_type=RetentionPolicy.RecordType.REQUISITION,
            storage_name=self.name,
            archived_at=timezone.now(),
        )

        with self.captureOnCommitCallbacks(execute=True):
            response = self.client.post(f"/api/archive/documents/{entry.pk}/restore/")

        self.assertEqual(response.status_code, 200, response.data)
        with self.primary.open(self.name, "rb") as document:
            self.assertEqual(document.read(), b"Private supporting document")
        self.assertFalse(self.archive.exists(self.name))

    def test_no_storage_blocks_transfer_without_changing_record_or_file(self):
        with override_settings(ARCHIVE_STORAGE_ROOT=""):
            response = self.archive_request()
        self.assertEqual(response.status_code, 400)
        self.requisition.refresh_from_db()
        self.assertIsNone(self.requisition.archived_at)
        self.assertTrue(self.primary.exists(self.name))

    def test_failed_copy_keeps_original_and_rolls_back_archive(self):
        with patch("configuration.archive_documents.copy_verified", side_effect=OSError("Disk unavailable")):
            with self.assertLogs("configuration.archive_documents", level="ERROR"):
                response = self.archive_request()
        self.assertEqual(response.status_code, 400)
        self.requisition.refresh_from_db()
        self.assertIsNone(self.requisition.archived_at)
        self.assertTrue(self.primary.exists(self.name))

    def test_conflicting_archive_copy_is_never_allowed_to_replace_original(self):
        self.archive.save(self.name, ContentFile(b"Different contents"))
        with self.assertLogs("configuration.archive_documents", level="ERROR"):
            response = self.archive_request()
        self.assertEqual(response.status_code, 400)
        with self.primary.open(self.name) as document:
            self.assertEqual(document.read(), b"Private supporting document")

    def test_database_rollback_never_removes_primary_document(self):
        with patch("audit.services.record_audit", side_effect=RuntimeError("Audit failed")):
            with self.assertLogs("django.request", level="ERROR"), self.assertRaises(RuntimeError):
                self.archive_request()
        self.requisition.refresh_from_db()
        self.assertIsNone(self.requisition.archived_at)
        self.assertTrue(self.primary.exists(self.name))

    def test_cleanup_failure_leaves_two_readable_copies(self):
        with patch.object(FileSystemStorage, "delete", side_effect=OSError("Disk busy")):
            with self.assertLogs("configuration.archive_documents", level="ERROR"):
                response = self.archive_request()
        self.assertEqual(response.status_code, 200)
        self.assertTrue(self.primary.exists(self.name))
        self.assertTrue(self.archive.exists(self.name))

    def test_archive_cannot_be_inside_primary_storage(self):
        with override_settings(ARCHIVE_STORAGE_ROOT=str(Path(self.primary.location) / "archive")):
            response = self.archive_request()
        self.assertEqual(response.status_code, 400)
        self.assertTrue(self.primary.exists(self.name))

    def test_storage_status_is_admin_only_and_hides_paths(self):
        response = self.client.get("/api/archive/storage/")
        self.assertEqual(response.status_code, 200)
        self.assertTrue(response.data["ready"])
        self.assertEqual(set(response.data), {"ready", "separate_disk"})
        clerk = get_user_model().objects.create_user(username="archive-files-clerk")
        self.client.force_authenticate(clerk)
        self.assertEqual(self.client.get("/api/archive/storage/").status_code, 403)

    def test_storage_status_reports_archive_as_unready_when_write_probe_fails(self):
        with patch("configuration.archive_views.tempfile.NamedTemporaryFile", side_effect=OSError("Read-only mount")):
            response = self.client.get("/api/archive/storage/")
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.data["ready"])

    def test_archived_files_are_not_overwritten_by_new_uploads(self):
        self.archive_request()
        storage = PrivateDocumentStorage(location=self.primary.location)
        saved = storage.save(self.name, ContentFile(b"New upload"))
        self.assertNotEqual(saved, self.name)

