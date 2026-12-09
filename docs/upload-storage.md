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

## Separate archive disk

The request archive can offload supporting attachments and payment receipts.
It does not delete requests, approvals, audit records, catalogue uploads or budgets.
Files remain private and existing authenticated download links still work.

For production, mount a durable archive disk on the host at the path configured
by `ARCHIVE_STORAGE_HOST_PATH` (default `/mnt/pms-archive`) before starting the
Compose stack. The production Compose file exposes that disk in the backend as
`/app/archive_media` and sets `ARCHIVE_STORAGE_ROOT` accordingly. Compose refuses
to create a missing host path, so deployment cannot silently substitute an
ordinary directory. Keep the primary and archive disks backed up. A second
folder on the same disk does not free disk capacity; `/tmp` and ephemeral
deployment directories are not suitable archives. This adapter uses a mounted
filesystem, not a bucket URL.

With no archive disk configured, requests with files cannot be offloaded.
File-free requests can still be archived, and older requests whose files were
never offloaded can still be restored. The admin screen verifies that the
archive directory accepts a temporary write and reports whether it is on a
different filesystem from primary storage.

Transfers compare SHA-256 hashes before changing archive state. Primary copies
are removed only after the database transaction commits. A cleanup failure keeps
both copies; restore and archive again after resolving the storage problem.
Restore verifies the primary copy before removing its archived counterpart.
An interrupted transaction may leave a duplicate archive copy, never remove the
primary copy. Do not manually purge either directory based on file age alone.
