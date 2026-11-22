# Private uploads

All uploads live under `PRIVATE_MEDIA_ROOT`. Supporting requisition attachments
use Django's default storage, whose `MEDIA_ROOT` points to that same directory.
By default this is `private_media/` at the backend root, outside Python apps.
Set `PRIVATE_MEDIA_ROOT` to an absolute persistent directory in deployment;
the production Compose file already mounts it as a volume. Keep it private
and include it in backups. PostgreSQL stores file references, not file bytes.

Requisition tests use `TemporaryMediaMixin` to isolate default-storage uploads
per test class and remove their directories automatically. This also works
in spawned parallel test workers. Do not create test upload directories at
module import time or write test documents into the application tree.

Existing file names in the database remain unchanged. This setting does not
move older files. If a deployment previously stored real attachments beside
the source, move those files into the private directory preserving their
relative `requisitions/<id>/<filename>` paths before switching storage.
Do not delete any directory that still contains files.
