"""Regressions for attachments escaping into application source directories."""

import unittest
from pathlib import Path

from django.conf import settings
from django.core.files.base import ContentFile
from django.core.files.storage import default_storage
from django.test import SimpleTestCase

from requisitions.models import RequisitionAttachment

from .testing import TemporaryMediaMixin


class UploadStorageTests(SimpleTestCase):
    def test_default_storage_uses_private_document_directory(self):
        self.assertEqual(Path(default_storage.location), settings.PRIVATE_MEDIA_ROOT.resolve())
        self.assertNotEqual(Path(default_storage.location), settings.BASE_DIR)
        self.assertNotEqual(Path(default_storage.location), settings.BASE_DIR / "requisitions")

    def test_attachment_round_trip_and_class_cleanup(self):
        paths = []

        class AttachmentScenario(TemporaryMediaMixin, SimpleTestCase):
            def test_upload(self):
                directory = Path(settings.MEDIA_ROOT)
                paths.append(directory)
                attachment = RequisitionAttachment(requisition_id=42)
                attachment.file.save("specification.txt", ContentFile(b"Specifications"), save=False)
                self.assertEqual(Path(attachment.file.path), directory / "requisitions" / "42" / "specification.txt")
                with attachment.file.open("rb") as document:
                    self.assertEqual(document.read(), b"Specifications")

        result = unittest.TestResult()
        unittest.defaultTestLoader.loadTestsFromTestCase(AttachmentScenario).run(result)
        self.assertTrue(result.wasSuccessful(), result.errors + result.failures)
        self.assertEqual(len(paths), 1)
        self.assertFalse(paths[0].exists())
        self.assertEqual(Path(default_storage.location), settings.PRIVATE_MEDIA_ROOT.resolve())
