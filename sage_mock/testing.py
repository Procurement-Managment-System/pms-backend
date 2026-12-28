"""Start the Sage 300 mock inside a test process."""

import tempfile
import threading
from contextlib import contextmanager

from .server import MockSageState, ensure_certificates, make_server

_cert_dir = None


def shared_cert_dir():
    """One certificate set per test run; openssl key generation is slow."""
    global _cert_dir
    if _cert_dir is None:
        _cert_dir = tempfile.mkdtemp(prefix="sage-mock-certs-")
        ensure_certificates(_cert_dir)
    return _cert_dir


@contextmanager
def running_mock(*, company="GHMOCK", username="mock", password="mock-password", **state_options):
    """Yield (state, settings) for a mock on a free localhost port; pass settings to override_settings."""
    cert_dir = shared_cert_dir()
    state = MockSageState(company=company, username=username, password=password, **state_options)
    server = make_server(state, host="127.0.0.1", port=0, cert_dir=cert_dir, quiet=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield state, {
            "SAGE_300_API_URL": f"https://localhost:{server.server_address[1]}/Sage300WebApi",
            "SAGE_300_COMPANY": company,
            "SAGE_300_USERNAME": username,
            "SAGE_300_PASSWORD": password,
            "SAGE_300_CA_BUNDLE": f"{cert_dir}/ca.pem",
        }
    finally:
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)
