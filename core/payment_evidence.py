"""Shared content checks for private Finance evidence uploads."""

from pathlib import Path

from rest_framework.exceptions import ValidationError


MAX_EVIDENCE_BYTES = 10 * 1024 * 1024
EVIDENCE_FORMATS = {
    ".pdf": ("application/pdf", b"%PDF-"),
    ".jpg": ("image/jpeg", b"\xff\xd8\xff"),
    ".jpeg": ("image/jpeg", b"\xff\xd8\xff"),
    ".png": ("image/png", b"\x89PNG\r\n\x1a\n"),
}


def validate_evidence_file(upload, *, label="Payment evidence"):
    if upload.size > MAX_EVIDENCE_BYTES:
        raise ValidationError(f"{label} must be 10 MB or smaller.")
    expected = EVIDENCE_FORMATS.get(Path(upload.name).suffix.lower())
    header = upload.read(8)
    upload.seek(0)
    if expected is None or upload.content_type != expected[0] or not header.startswith(expected[1]):
        raise ValidationError("Upload a PDF, JPG or PNG file with matching content and file type.")
    return upload
