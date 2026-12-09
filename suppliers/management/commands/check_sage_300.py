import json
from pathlib import Path

from django.core.management.base import BaseCommand, CommandError

from core.sage_300 import Sage300Error, read_collection
from suppliers.sage_datasets import DATASETS
from suppliers.sage_sync import VENDOR_FIELDS


RESOURCES = {
    "suppliers": ("AP/APVendors", VENDOR_FIELDS),
    **{key: (resource, fields) for key, (_, resource, fields) in DATASETS.items()},
}
OUTBOUND_OPERATIONS = {
    "Purchase order creation": "PO/POPurchaseOrders",
    "Goods receipt creation": "PO/POReceipts",
    "Purchase Orders invoice creation": "PO/POInvoices",
    "Accounts Payable invoice batch creation": "AP/APInvoiceBatches",
    "Accounts Payable invoice posting": "AP/APPostInvoices('$process')",
}


class Command(BaseCommand):
    help = "Check Sage 300 read access or compare a saved Swagger JSON file offline."

    def add_arguments(self, parser):
        parser.add_argument("dataset", choices=RESOURCES, nargs="?")
        parser.add_argument("--spec", type=Path, help="Compare against this local Swagger JSON file.")
        parser.add_argument("--outbound", action="store_true", help="Report documented write operations from --spec.")

    def handle(self, *args, **options):
        dataset = options["dataset"]
        if options["outbound"] and (dataset or options["spec"] is None):
            raise CommandError("Use --outbound with --spec and omit the dataset.")
        if options["spec"] is not None:
            self.check_spec(options["spec"], (dataset,) if dataset else RESOURCES, outbound=options["outbound"])
            return
        if not dataset:
            raise CommandError("Choose a dataset for a live check, or pass --spec for an offline check.")
        resource, _ = RESOURCES[dataset]
        try:
            rows = list(read_collection(resource, limit=1))
        except Sage300Error as exc:
            raise CommandError(str(exc)) from exc
        if not rows:
            self.stdout.write(f"{dataset}: connection succeeded. Sage returned no records.")
            return
        self.stdout.write(f"{dataset}: read succeeded. Fields: {', '.join(sorted(rows[0]))}")

    def check_spec(self, path, datasets, *, outbound=False):
        try:
            spec = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError) as exc:
            raise CommandError("Could not read the Swagger JSON file.") from exc
        if not isinstance(spec, dict) or spec.get("swagger") != "2.0" or not isinstance(spec.get("paths"), dict):
            raise CommandError("Expected a Sage Swagger 2.0 JSON file containing API paths.")

        self.stdout.write(f"Swagger host: {spec.get('host', 'not listed')}")
        self.stdout.write(f"Swagger base path: {spec.get('basePath', 'not listed')}")
        if "https" in spec.get("schemes", []) and str(spec.get("host", "")).endswith(":80"):
            self.stdout.write("Swagger advertises HTTPS on port 80. Verify the HTTPS URL separately before using credentials.")

        if outbound:
            self.check_outbound(spec)
            return

        for dataset in datasets:
            resource, expected_fields = RESOURCES[dataset]
            collection_paths = [
                (url, methods) for url, methods in spec["paths"].items()
                if url.rstrip("/").endswith(f"/{resource}") and isinstance(methods, dict)
            ]
            get_operation = next(
                (methods["get"] for _, methods in collection_paths if isinstance(methods.get("get"), dict)),
                None,
            )
            if get_operation is None:
                self.stdout.write(f"{dataset}: collection GET not listed ({resource}).")
                continue

            select_fields = self.select_fields(get_operation)
            if not select_fields:
                self.stdout.write(f"{dataset}: collection GET listed. Swagger does not enumerate selectable fields.")
                continue
            listed = [field for field in expected_fields if field in select_fields]
            unlisted = [field for field in expected_fields if field not in select_fields]
            self.stdout.write(f"{dataset}: collection GET listed. Expected fields listed: {', '.join(listed) or 'none'}.")
            if unlisted:
                self.stdout.write(f"  Verify against a sample: {', '.join(unlisted)}.")

    def check_outbound(self, spec):
        self.stdout.write("Documentation check only. No Sage requests were made.")
        for label, resource in OUTBOUND_OPERATIONS.items():
            post = next((
                methods["post"] for url, methods in spec["paths"].items()
                if url.rstrip("/").endswith(f"/{resource}")
                and isinstance(methods, dict)
                and isinstance(methods.get("post"), dict)
            ), None)
            self.stdout.write(f"{label}: POST {'listed' if post is not None else 'not listed'} ({resource}).")
            if post is None:
                continue
            body = next((parameter.get("schema", {}) for parameter in post.get("parameters", [])
                         if parameter.get("in") == "body"), {})
            if reference := body.get("$ref"):
                body = spec.get("definitions", {}).get(reference.removeprefix("#/definitions/"), {})
            required = body.get("required", [])
            collections = [field for field, schema in body.get("properties", {}).items()
                           if schema.get("type") == "array"]
            self.stdout.write(f"  Required body fields documented: {', '.join(required) or 'none specified'}.")
            if collections:
                self.stdout.write(f"  Nested collections: {', '.join(collections)}.")

    @staticmethod
    def select_fields(operation):
        for parameter in operation.get("parameters", []):
            if parameter.get("name") == "$select" and parameter.get("in") == "query":
                return parameter.get("enum") or parameter.get("items", {}).get("enum", [])
        return []
