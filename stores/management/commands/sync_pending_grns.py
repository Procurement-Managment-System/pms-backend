from django.core.management.base import BaseCommand, CommandError

from stores.models import SageSyncRecord
from stores.sage import (
    NOT_CONFIGURED,
    RETRYABLE_STATUSES,
    NullSageClient,
    SageStatusConflict,
    attempt_grn_sync,
    get_sage_client,
)


class Command(BaseCommand):
    help = "Retry pending and failed SAGE GRN sync records."

    def handle(self, *args, **options):
        try:
            client = get_sage_client()
        except Exception as exc:
            raise CommandError(f"Could not initialize the SAGE client: {exc}") from exc
        if isinstance(client, NullSageClient):
            self.stdout.write(NOT_CONFIGURED)
            self.stdout.write("Processed: 0, synced: 0, failed: 0, skipped: 0")
            return

        record_ids = SageSyncRecord.objects.filter(
            status__in=RETRYABLE_STATUSES,
        ).order_by("pk").values_list("pk", flat=True)
        synced = failed = skipped = 0
        for record_id in record_ids.iterator():
            try:
                record = attempt_grn_sync(record_id, client=client)
            except SageStatusConflict:
                skipped += 1
                continue
            if record.status == SageSyncRecord.Status.SYNCED:
                synced += 1
            else:
                failed += 1
        self.stdout.write(f"Processed: {synced + failed}, synced: {synced}, failed: {failed}, skipped: {skipped}")
