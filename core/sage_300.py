from urllib.parse import quote, urljoin, urlsplit

import requests
from django.conf import settings


class Sage300Error(Exception):
    """A configuration, transport, or response error safe to show in GreenHill."""


def resource_endpoint(resource):
    """Return the configured Sage 300 URL for a resource, or raise if Sage is not configured."""
    base_url = settings.SAGE_300_API_URL.rstrip("/")
    base = urlsplit(base_url)
    if base.scheme != "https" or not base.hostname or base.username or base.query or base.fragment:
        raise Sage300Error("Configure the Sage 300 HTTPS API URL.")
    company = quote(settings.SAGE_300_COMPANY, safe="")
    if not all((company, settings.SAGE_300_USERNAME, settings.SAGE_300_PASSWORD)):
        raise Sage300Error("Configure the Sage 300 company and API credentials.")
    return f"{base_url}/v1.0/-/{company}/{resource}"


def configure_session(session):
    """Apply the Sage credentials and certificate trust to a requests session."""
    session.auth = (settings.SAGE_300_USERNAME, settings.SAGE_300_PASSWORD)
    # An on-premises Sage server (or the local mock) may use a private CA.
    session.verify = settings.SAGE_300_CA_BUNDLE or True
    return session


def read_collection(resource, *, fields=(), limit=None):
    """Yield Sage rows. Resource paths are defined by the calling workflow."""
    endpoint = resource_endpoint(resource)
    expected_url = urlsplit(endpoint)
    next_url = endpoint
    params = {}
    if fields:
        params["$select"] = ",".join(fields)
    if limit is not None:
        params["$top"] = limit
    rows_read = 0
    visited = set()

    try:
        with requests.Session() as session:
            configure_session(session)
            while next_url:
                url = urlsplit(next_url)
                if url._replace(query="") != expected_url or next_url in visited:
                    raise Sage300Error("Sage returned an invalid pagination link.")
                visited.add(next_url)
                response = session.get(next_url, params=params, timeout=(4, 15), allow_redirects=False)
                if response.status_code != 200:
                    raise Sage300Error(f"Sage returned HTTP {response.status_code} for {resource}.")
                page = response.json()
                if not isinstance(page, dict) or not isinstance(page.get("value"), list):
                    raise Sage300Error("Sage returned an unexpected collection response.")
                for row in page["value"]:
                    if not isinstance(row, dict):
                        raise Sage300Error("Sage returned an invalid collection record.")
                    yield row
                    rows_read += 1
                    if limit is not None and rows_read >= limit:
                        return

                next_link = page.get("@odata.nextLink")
                if next_link and not isinstance(next_link, str):
                    raise Sage300Error("Sage returned an invalid pagination link.")
                next_url = urljoin(next_url, next_link) if next_link else None
                params = None
    except (requests.RequestException, ValueError) as exc:
        raise Sage300Error("Could not read from Sage. Check the server connection and response.") from exc
