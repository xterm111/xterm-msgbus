"""Small HTTP helper shared by outputs that POST JSON."""

import http.client
import json
import urllib.error
import urllib.request

from .base import DeliveryError

MAX_RESPONSE_BYTES = 1 << 20


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow redirects: the POST would turn into a GET elsewhere."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


_opener = urllib.request.build_opener(_NoRedirect)


def _timed_out() -> DeliveryError:
    return DeliveryError("timeout", "timed out", None)


def _read(response) -> str:
    return response.read(MAX_RESPONSE_BYTES).decode("utf-8", "replace")


def post_json(url: str, payload, timeout: float, headers: dict | None = None) -> tuple[int, str]:
    """POST payload as JSON and return (status, body) for any HTTP status.

    Raises DeliveryError("timeout" or "network") when no complete response
    arrived. Its exchange is None; the caller supplies it. Error messages never
    contain the URL, which may hold a secret.
    """
    request_headers = {"Content-Type": "application/json"}
    request_headers.update(headers or {})
    data = json.dumps(payload).encode("utf-8")
    try:
        request = urllib.request.Request(url, data=data, headers=request_headers, method="POST")
        try:
            with _opener.open(request, timeout=timeout) as response:
                return response.status, _read(response)
        except urllib.error.HTTPError as error:
            with error:
                try:
                    body = _read(error)
                except (OSError, http.client.HTTPException):
                    body = ""
                return error.code, body
    except TimeoutError:
        raise _timed_out() from None
    except urllib.error.URLError as error:
        if isinstance(error.reason, TimeoutError):
            raise _timed_out() from None
        # "unknown url type" style reasons can quote the URL.
        reason = str(error.reason) if isinstance(error.reason, OSError) else "request failed"
        raise DeliveryError("network", reason, None) from None
    except OSError as error:
        raise DeliveryError("network", error.strerror or type(error).__name__, None) from None
    except http.client.HTTPException as error:
        raise DeliveryError("network", type(error).__name__, None) from None


def classify_status(status: int) -> str | None:
    """Map an HTTP status to an error class, or None for success."""
    if 200 <= status < 300:
        return None
    if status == 429:
        return "rate_limited"
    if 400 <= status < 500:
        return "permanent"
    return "server"
