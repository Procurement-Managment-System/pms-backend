"""A small HTTPS stand-in for the Sage 300 Web API.

It answers the OData-style calls GreenHill makes (see core/sage_300.py):

    GET  /Sage300WebApi/v1.0/-/<COMPANY>/<resource>?$select=..&$top=..&$skip=..
    POST /Sage300WebApi/v1.0/-/<COMPANY>/PO/POReceipts   (GRN push, used by the mock GRN client)

Collections come from data.json (or --data). Pages are cut at --page-size rows and
continued with an absolute @odata.nextLink, as Sage does. Everything is kept in memory
and resets when the server stops. This is for development and tests only: the field
shapes follow GreenHill's assumptions about Sage, not a verified Sage contract.

Run it with:  python -m sage_mock   (from pms-backend)
"""

import argparse
import base64
import binascii
import copy
import json
import secrets
import shutil
import ssl
import subprocess
import tempfile
import threading
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlencode, urlsplit

PACKAGE_DIR = Path(__file__).resolve().parent
DEFAULT_DATA = PACKAGE_DIR / "data.json"
DEFAULT_CERT_DIR = PACKAGE_DIR / ".certs"
BASE_PATH = "/Sage300WebApi"
GRN_RESOURCE = "PO/POReceipts"
RECEIPTS_RESOURCE = "PO/POGetReceipts"


class MockSageState:
    """The mock's in-memory company data, shared by all request threads."""

    def __init__(self, *, company, username, password, data=None, page_size=50, failures=None):
        if page_size < 1:
            raise ValueError("page_size must be at least 1.")
        self.company = company
        self.username = username
        self.password = password
        self.page_size = page_size
        self.failures = dict(failures or {})
        self.collections = copy.deepcopy(data if data is not None else load_data(DEFAULT_DATA))
        self.collections.setdefault(GRN_RESOURCE, [])
        self.collections.setdefault(RECEIPTS_RESOURCE, [])
        self.receipts_by_key = {}
        self.lock = threading.Lock()

    def rows(self, resource):
        with self.lock:
            rows = self.collections.get(resource)
            return None if rows is None else copy.deepcopy(rows)

    def record_grn(self, body, idempotency_key):
        """Store a pushed GRN once per idempotency key. Returns (receipt, created)."""
        with self.lock:
            if idempotency_key in self.receipts_by_key:
                return copy.deepcopy(self.receipts_by_key[idempotency_key]), False
            number = f"RC{len(self.collections[RECEIPTS_RESOURCE]) + 1:07d}"
            receipt = {**body, "ReceiptNumber": number, "IdempotencyKey": idempotency_key}
            self.collections[GRN_RESOURCE].append(receipt)
            self.collections[RECEIPTS_RESOURCE].append({
                "ReceiptNumber": number,
                "PurchaseOrderNumber": body.get("PurchaseOrderNumber"),
                "Vendor": body.get("Vendor"),
            })
            self.receipts_by_key[idempotency_key] = receipt
            return copy.deepcopy(receipt), True


def load_data(path):
    data = json.loads(Path(path).read_text())
    if not isinstance(data, dict) or not all(
        isinstance(rows, list) and all(isinstance(row, dict) for row in rows) for rows in data.values()
    ):
        raise ValueError(f"{path} must map resource paths to lists of records.")
    return data


def make_handler(state):
    class MockSageHandler(BaseHTTPRequestHandler):
        server_version = "SageMock/1.0"
        quiet = False

        def log_message(self, format, *args):
            if not self.quiet:
                super().log_message(format, *args)

        # ---- helpers ----
        def send_json(self, status, body, headers=None):
            payload = json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(payload)))
            for name, value in (headers or {}).items():
                self.send_header(name, value)
            self.end_headers()
            self.wfile.write(payload)

        def send_error_json(self, status, message, headers=None):
            self.send_json(status, {"error": {"code": str(int(status)), "message": {"lang": "en-US", "value": message}}}, headers)

        def authorized(self):
            header = self.headers.get("Authorization", "")
            if not header.startswith("Basic "):
                return False
            try:
                user, _, password = base64.b64decode(header[6:], validate=True).decode().partition(":")
            except (binascii.Error, UnicodeDecodeError):
                return False
            return user == state.username and password == state.password

        def resolve(self):
            """Check auth, company and injected failures. Returns (resource, query) or None if answered."""
            url = urlsplit(self.path)
            if not self.authorized():
                self.send_error_json(HTTPStatus.UNAUTHORIZED, "Invalid user name or password.",
                                     {"WWW-Authenticate": 'Basic realm="Sage300WebApi"'})
                return None
            prefix = f"{BASE_PATH}/v1.0/-/"
            if not url.path.startswith(prefix):
                self.send_error_json(HTTPStatus.NOT_FOUND, "Unknown path.")
                return None
            company, _, resource = url.path[len(prefix):].partition("/")
            if unquote(company) != state.company:
                self.send_error_json(HTTPStatus.NOT_FOUND, f"Company {unquote(company)!r} does not exist.")
                return None
            resource = unquote(resource).strip("/")
            if resource in state.failures:
                self.send_error_json(state.failures[resource], f"Injected failure for {resource}.")
                return None
            return resource, parse_qs(url.query)

        # ---- verbs ----
        def do_GET(self):
            resolved = self.resolve()
            if resolved is None:
                return
            resource, query = resolved
            rows = state.rows(resource)
            if rows is None:
                self.send_error_json(HTTPStatus.NOT_FOUND, f"Resource {resource} is not available in the mock.")
                return
            try:
                skip = int(query.get("$skip", ["0"])[0])
                top = int(query["$top"][0]) if "$top" in query else None
            except ValueError:
                self.send_error_json(HTTPStatus.BAD_REQUEST, "$skip and $top must be whole numbers.")
                return
            if skip < 0 or (top is not None and top < 0):
                self.send_error_json(HTTPStatus.BAD_REQUEST, "$skip and $top cannot be negative.")
                return
            select = [field for field in query.get("$select", [""])[0].split(",") if field]

            remaining = rows[skip:] if top is None else rows[skip:skip + top]
            page = remaining[:state.page_size]
            if select:
                page = [{field: row[field] for field in select if field in row} for row in page]
            body = {"@odata.context": f"{BASE_PATH}/v1.0/-/{state.company}/$metadata#{resource}", "value": page}
            if len(remaining) > state.page_size:
                next_query = {"$skip": skip + state.page_size}
                if top is not None:
                    next_query["$top"] = top - state.page_size
                if select:
                    next_query["$select"] = ",".join(select)
                path = urlsplit(self.path).path
                body["@odata.nextLink"] = f"https://{self.headers['Host']}{path}?{urlencode(next_query)}"
            self.send_json(HTTPStatus.OK, body)

        def do_POST(self):
            resolved = self.resolve()
            if resolved is None:
                return
            resource, _ = resolved
            if resource != GRN_RESOURCE:
                self.send_error_json(HTTPStatus.METHOD_NOT_ALLOWED, f"The mock only accepts POST on {GRN_RESOURCE}.")
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                body = json.loads(self.rfile.read(length) or b"null")
            except ValueError:
                self.send_error_json(HTTPStatus.BAD_REQUEST, "Send a JSON object.")
                return
            if not isinstance(body, dict) or not body.get("PurchaseOrderNumber"):
                self.send_error_json(HTTPStatus.BAD_REQUEST, "A receipt needs a PurchaseOrderNumber.")
                return
            key = self.headers.get("Idempotency-Key") or ""
            if not key.strip():
                self.send_error_json(HTTPStatus.BAD_REQUEST, "Send an Idempotency-Key header.")
                return
            receipt, created = state.record_grn(body, key.strip())
            self.send_json(HTTPStatus.CREATED if created else HTTPStatus.OK, receipt)

        def do_PUT(self):
            self.do_unsupported()

        def do_PATCH(self):
            self.do_unsupported()

        def do_DELETE(self):
            self.do_unsupported()

        def do_unsupported(self):
            if self.resolve() is not None:
                self.send_error_json(HTTPStatus.METHOD_NOT_ALLOWED, "The mock is read-only apart from GRN receipts.")

    return MockSageHandler


def ensure_certificates(cert_dir=DEFAULT_CERT_DIR):
    """Create a local CA and a localhost certificate signed by it, once.

    Returns (ca_path, cert_path, key_path). Point SAGE_300_CA_BUNDLE at ca_path.
    """
    cert_dir = Path(cert_dir)
    ca, cert, key = cert_dir / "ca.pem", cert_dir / "server.pem", cert_dir / "server.key"
    if ca.exists() and cert.exists() and key.exists():
        return ca, cert, key
    if not shutil.which("openssl"):
        raise RuntimeError("openssl is needed to create the mock's certificates.")
    cert_dir.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as work:
        work = Path(work)
        ca_key = work / "ca.key"
        extensions = work / "server.ext"
        extensions.write_text(
            "basicConstraints=critical,CA:FALSE\n"
            "keyUsage=critical,digitalSignature,keyEncipherment\n"
            "extendedKeyUsage=serverAuth\n"
            "subjectAltName=DNS:localhost,IP:127.0.0.1,IP:::1\n"
            "subjectKeyIdentifier=hash\n"
            "authorityKeyIdentifier=keyid\n"
        )
        run = lambda *args: subprocess.run(["openssl", *args], check=True, capture_output=True)  # noqa: E731
        run("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-sha256", "-days", "825",
            "-keyout", str(ca_key), "-out", str(ca), "-subj", "/CN=GreenHill Sage Mock CA",
            "-addext", "basicConstraints=critical,CA:TRUE",
            "-addext", "keyUsage=critical,keyCertSign,cRLSign",
            "-addext", "subjectKeyIdentifier=hash")
        run("req", "-newkey", "rsa:2048", "-nodes", "-sha256", "-keyout", str(key),
            "-out", str(work / "server.csr"), "-subj", "/CN=localhost")
        run("x509", "-req", "-sha256", "-days", "825", "-in", str(work / "server.csr"),
            "-CA", str(ca), "-CAkey", str(ca_key), "-set_serial", str(secrets.randbits(63)),
            "-extfile", str(extensions), "-out", str(cert))
    key.chmod(0o600)
    return ca, cert, key


def make_server(state, *, host="127.0.0.1", port=8443, cert_dir=DEFAULT_CERT_DIR, quiet=False):
    """Build (but do not start) the HTTPS server. Port 0 picks a free port."""
    _, cert, key = ensure_certificates(cert_dir)
    handler = make_handler(state)
    handler.quiet = quiet
    server = ThreadingHTTPServer((host, port), handler)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(cert, key)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    return server


def parse_failure(value):
    resource, _, status = value.rpartition("=")
    try:
        status = int(status)
    except ValueError:
        status = 0
    if not resource or not 400 <= status <= 599:
        raise argparse.ArgumentTypeError("Use RESOURCE=STATUS, e.g. AP/APVendors=503.")
    return resource.strip("/"), status


def main(argv=None):
    parser = argparse.ArgumentParser(prog="python -m sage_mock", description=__doc__.split("\n\n")[0])
    parser.add_argument("--host", default="127.0.0.1")
    parser.add_argument("--port", type=int, default=8443)
    parser.add_argument("--company", default="GHMOCK")
    parser.add_argument("--username", default="mock")
    parser.add_argument("--password", default="mock-password")
    parser.add_argument("--data", type=Path, default=DEFAULT_DATA, help="JSON file of resource -> records.")
    parser.add_argument("--page-size", type=int, default=50, help="Rows per page before @odata.nextLink.")
    parser.add_argument("--fail", type=parse_failure, action="append", default=[], metavar="RESOURCE=STATUS",
                        help="Answer every call to RESOURCE with STATUS. Repeatable.")
    parser.add_argument("--cert-dir", type=Path, default=DEFAULT_CERT_DIR)
    args = parser.parse_args(argv)

    state = MockSageState(company=args.company, username=args.username, password=args.password,
                          data=load_data(args.data), page_size=args.page_size, failures=dict(args.fail))
    server = make_server(state, host=args.host, port=args.port, cert_dir=args.cert_dir)
    ca = (Path(args.cert_dir) / "ca.pem").resolve()
    host = "localhost" if args.host in ("127.0.0.1", "0.0.0.0", "::1", "::") else args.host
    print(f"Sage 300 mock listening on https://{host}:{server.server_address[1]}{BASE_PATH}")
    print("Point pms-backend/.env at it:")
    print(f"  SAGE_300_API_URL=https://{host}:{server.server_address[1]}{BASE_PATH}")
    print(f"  SAGE_300_COMPANY={args.company}")
    print(f"  SAGE_300_USERNAME={args.username}")
    print(f"  SAGE_300_PASSWORD={args.password}")
    print(f"  SAGE_300_CA_BUNDLE={ca}")
    print("  # optional, to push verified GRNs to the mock:")
    print("  SAGE_ENABLED=True")
    print("  SAGE_CLIENT_CLASS=stores.sage_mock_client.MockSage300GrnClient")
    print("Collections:", ", ".join(sorted(state.collections)), flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
