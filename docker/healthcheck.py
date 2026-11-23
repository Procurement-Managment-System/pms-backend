"""Container healthcheck: GET /healthz with a Host header Django accepts."""

import os
import sys
import urllib.request


def health_host(environ):
    host = (environ.get("APP_DOMAIN") or environ.get("ALLOWED_HOSTS", "").split(",")[0]).strip().lstrip(".")
    return "localhost" if host in ("", "*") else host


def main(environ=os.environ):
    url = f"http://127.0.0.1:{environ.get('PORT', '8000')}/healthz"
    request = urllib.request.Request(url, headers={"Host": health_host(environ)})
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            return 0 if response.status == 200 else 1
    except Exception:
        return 1


if __name__ == "__main__":
    sys.exit(main())
