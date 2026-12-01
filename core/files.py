"""Shared responses for private uploaded files."""

import mimetypes
import re
import unicodedata
from pathlib import PurePath

from django.http import FileResponse
from rest_framework.exceptions import NotFound

# Only types the upload validators accept are named; anything else is served
# as an opaque download.
SAFE_DOWNLOAD_CONTENT_TYPES = {
    "application/pdf",
    "image/png",
    "image/jpeg",
    "image/webp",
    "application/msword",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.ms-excel",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "text/csv",
}


def safe_download_filename(name, fallback="download"):
    """Return a display name without paths, control characters or quotes."""
    base = PurePath(str(name or "").replace("\\", "/")).name
    base = unicodedata.normalize("NFC", base)
    base = "".join(ch for ch in base if unicodedata.category(ch)[0] != "C")
    base = re.sub(r'["\\/;:*?<>|]+', "_", base).strip(" .")
    return base[:200] or fallback


def private_file_response(field_file, filename):
    """Stream a stored private file as an attachment.

    A missing file on disk is reported as 404 rather than a server error.
    """
    if not field_file:
        raise NotFound("The stored document could not be found.")
    try:
        handle = field_file.open("rb")
    except (FileNotFoundError, OSError) as exc:
        raise NotFound("The stored document could not be found.") from exc
    safe_name = safe_download_filename(filename)
    guessed = mimetypes.guess_type(safe_name)[0]
    content_type = guessed if guessed in SAFE_DOWNLOAD_CONTENT_TYPES else "application/octet-stream"
    # FileResponse encodes non-ASCII names with RFC 5987 filename*.
    response = FileResponse(handle, as_attachment=True, filename=safe_name, content_type=content_type)
    response["X-Content-Type-Options"] = "nosniff"
    response["Cache-Control"] = "private, no-store"
    return response
