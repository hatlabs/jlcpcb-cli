"""HTTP client for JLCPCB web API endpoints.

Uses cookies saved during interactive browser login to authenticate
direct HTTP requests to jlcpcb.com and cart.jlcpcb.com. Each cookie is sent
only to the hosts its domain matches (RFC 6265, section 5.1.3).
"""

import http.client
import json
import mimetypes
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from collections.abc import Callable
from pathlib import Path
from typing import IO

from jlcpcb_cli.core.cookies import JLCPCB_HOST, Cookie


class JlcpcbAPIError(Exception):
    """Error from JLCPCB API.

    ``code`` is the code of a JLCPCB answer that reported failure, if any.
    """

    def __init__(self, message: str, code: int | None = None) -> None:
        super().__init__(message)
        self.code = code


class JlcpcbRefusedError(JlcpcbAPIError):
    """JLCPCB refused a request: an HTTP 403 or a body that is not JSON.

    Never retried, not even by the stale-key retry. What the user does next
    is for the command that made the request to say.
    """

    def __init__(
        self,
        endpoint: str,
        status: int,
        content_type: str | None,
        body: str | None = None,
    ):
        self.endpoint = endpoint
        self.status = status
        self.content_type = content_type
        message = (
            f"JLCPCB refused the request to {endpoint} "
            f"(HTTP {status}, {content_type or 'no content type'}); "
            "it was not retried."
        )
        if body:
            message += f" Response: {body}"
        super().__init__(message)


class _StaleSecretKeyError(JlcpcbAPIError):
    """Raised when the secret key appears stale and should be refreshed."""

BASE_URL = f"https://{JLCPCB_HOST}"
CART_HOST = f"cart.{JLCPCB_HOST}"
_JSON = "application/json"
_SESSION_EXPIRED = 460
_REQUEST_TIMEOUT = 30
# urllib's timeout also bounds sending the body, and gerber zips run to
# several megabytes.
_UPLOAD_TIMEOUT = 300
_XSRF_COOKIE = "XSRF-TOKEN"
_USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)

_web_client_instance = None


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    """Turn every redirect into an HTTPError.

    urllib's own handler repeats the request at the Location, carrying the
    Cookie and API headers built for the first host along.
    """

    def redirect_request(
        self,
        req: urllib.request.Request,
        fp: IO[bytes],
        code: int,
        msg: str,
        headers: http.client.HTTPMessage,
        newurl: str,
    ) -> None:
        return None


_opener = urllib.request.build_opener(_NoRedirects)


class WebClient:
    """Makes authenticated API calls to JLCPCB hosts via direct HTTP."""

    def __init__(self, cookies: list[dict]):
        self._cookies = [Cookie.from_saved(c) for c in cookies]
        self._secret_key: str | None = None

    def _cookies_for(self, url: str) -> list[Cookie]:
        host = urllib.parse.urlsplit(url).hostname or ""
        return [c for c in self._cookies if c.is_sent_to(host)]

    def _cookie_header(self, url: str) -> str:
        return "; ".join(f"{c.name}={c.value}" for c in self._cookies_for(url))

    def _xsrf_token(self) -> str:
        # The token always comes from the cookies sent to jlcpcb.com, where the
        # server compares the header with the first XSRF-TOKEN cookie. The
        # cart host does not check it.
        token = next(
            (c for c in self._cookies_for(BASE_URL) if c.name == _XSRF_COOKIE),
            None,
        )
        if token is None or not token.value:
            raise JlcpcbAPIError(
                "No XSRF-TOKEN cookie. Run 'jlcpcb-cli login' to re-authenticate."
            )
        return urllib.parse.unquote(token.value)

    def _refresh_secret_key(self) -> str:
        key_id = uuid.uuid4().hex
        body = self._http_request(
            f"{BASE_URL}/api/overseas-core-platform/secret/update",
            data=json.dumps({"keyId": key_id}).encode(),
            headers={"x-xsrf-token": self._xsrf_token()},
        )
        secret = (body.get("data") or {}).get("keyId")
        if not secret:
            raise JlcpcbAPIError(
                f"Failed to obtain secret key: {json.dumps(body)[:200]}"
            )
        self._secret_key = secret
        return secret

    def _http_request(
        self,
        url: str,
        *,
        data: bytes | None = None,
        content_type: str = _JSON,
        headers: dict[str, str] | None = None,
        timeout: float = _REQUEST_TIMEOUT,
    ) -> dict:
        hdrs: dict[str, str] = {}
        cookie_header = self._cookie_header(url)
        if cookie_header:
            hdrs["Cookie"] = cookie_header
        hdrs["User-Agent"] = _USER_AGENT
        if data is not None:
            hdrs["Content-Type"] = content_type
        if headers:
            hdrs.update(headers)

        req = urllib.request.Request(url, data=data, headers=hdrs)

        try:
            with _opener.open(req, timeout=timeout) as resp:
                raw = resp.read()
                status = resp.status
                response_type = resp.headers.get("Content-Type")
        except urllib.error.HTTPError as e:
            if e.code == _SESSION_EXPIRED:
                raise _session_expired(f"HTTP {e.code}") from e
            if e.code == http.HTTPStatus.FORBIDDEN:
                is_json = e.headers.get_content_type() == _JSON
                raise JlcpcbRefusedError(
                    _endpoint(url),
                    e.code,
                    e.headers.get("Content-Type"),
                    e.read().decode()[:200] if is_json else None,
                ) from e
            if 300 <= e.code < 400:
                raise _redirect_error(url, e) from e
            raise JlcpcbAPIError(
                f"HTTP {e.code}: {e.read().decode()[:200]}"
            ) from e
        except urllib.error.URLError as e:
            raise JlcpcbAPIError(f"Connection error: {e.reason}") from e
        try:
            body = json.loads(raw)
        except ValueError:
            raise JlcpcbRefusedError(_endpoint(url), status, response_type) from None
        # Without a session the cart host answers HTTP 200 with the code in
        # the body.
        if not body.get("success") and body.get("code") == _SESSION_EXPIRED:
            raise _session_expired(f"code {_SESSION_EXPIRED}")
        return body

    def _auth_headers(self) -> dict[str, str]:
        return {
            "x-xsrf-token": self._xsrf_token(),
            "secretkey": self._secret_key,
        }

    def _ensure_secret_key(self) -> None:
        if self._secret_key is None:
            self._refresh_secret_key()

    def _check_stale_key(self, result: dict) -> None:
        # JLCPCB returns success=false with code 401/403 when the secret
        # key has expired (30-minute TTL).
        if not result.get("success") and result.get("code") in (401, 403):
            raise _StaleSecretKeyError(
                f"Secret key rejected (code={result.get('code')})"
            )

    @staticmethod
    def _check_success(result: dict) -> None:
        """Raise on any non-success API response that wasn't a stale key."""
        if "success" in result and not result["success"]:
            code = result.get("code")
            msg = result.get("message") or result.get("msg") or "unknown error"
            raise JlcpcbAPIError(
                f"API error (code={'?' if code is None else code}): {msg}",
                code if isinstance(code, int) and not isinstance(code, bool) else None,
            )

    def api_post(
        self, path: str, data: dict | list | None, *, host: str = JLCPCB_HOST
    ) -> dict:
        """Make an authenticated JSON POST of an object or array body, or of
        none, as the page posts to some endpoints."""
        body = b"" if data is None else json.dumps(data).encode()
        return self._api_request(_api_url(host, path), body, _JSON)

    def api_post_form(
        self, path: str, fields: dict[str, str], *, host: str = JLCPCB_HOST
    ) -> dict:
        """Make an authenticated form-encoded POST to a JLCPCB web API endpoint."""
        return self._api_request(
            _api_url(host, path),
            urllib.parse.urlencode(fields).encode(),
            "application/x-www-form-urlencoded",
        )

    def api_upload(
        self,
        path: str,
        *,
        file_field: str,
        file: Path,
        fields: dict[str, str],
        params: dict[str, str] | None = None,
        host: str = JLCPCB_HOST,
    ) -> dict:
        """Upload a file and form fields as an authenticated multipart POST."""
        body, content_type = _multipart_form(file_field, file, fields)
        return self._api_request(
            _api_url(host, path, params), body, content_type, _UPLOAD_TIMEOUT
        )

    def api_get(
        self,
        path: str,
        params: dict[str, str] | None = None,
        *,
        host: str = JLCPCB_HOST,
    ) -> dict:
        """Make an authenticated GET to a JLCPCB web API endpoint."""
        return self._api_request(_api_url(host, path, params))

    def _api_request(
        self,
        url: str,
        data: bytes | None = None,
        content_type: str = _JSON,
        timeout: float = _REQUEST_TIMEOUT,
    ) -> dict:
        self._ensure_secret_key()
        try:
            result = self._send_with_key(url, data, content_type, timeout)
        except _StaleSecretKeyError:
            self._refresh_secret_key()
            result = self._send_with_key(url, data, content_type, timeout)
        self._check_success(result)
        return result

    def _send_with_key(
        self, url: str, data: bytes | None, content_type: str, timeout: float
    ) -> dict:
        result = self._http_request(
            url,
            data=data,
            content_type=content_type,
            headers=self._auth_headers(),
            timeout=timeout,
        )
        self._check_stale_key(result)
        return result


def _api_url(host: str, path: str, params: dict[str, str] | None = None) -> str:
    url = f"https://{host}/api{path}"
    if params:
        url += "?" + urllib.parse.urlencode(params)
    return url


def _session_expired(signal: str) -> JlcpcbAPIError:
    return JlcpcbAPIError(
        f"Session expired ({signal}). Run 'jlcpcb-cli login' to re-authenticate."
    )


def _endpoint(url: str) -> str:
    parts = urllib.parse.urlsplit(url)
    return f"{parts.hostname}{parts.path}"


def _redirect_error(url: str, error: urllib.error.HTTPError) -> JlcpcbAPIError:
    location = error.headers.get("Location")
    if location is None:
        target = "without a Location"
    else:
        absolute = urllib.parse.urljoin(url, location)
        target = f"to {urllib.parse.urlsplit(absolute).hostname}"
    return JlcpcbAPIError(
        f"JLCPCB redirected {_endpoint(url)} (HTTP {error.code}) {target}; "
        "the client does not follow redirects."
    )


def _multipart_form(
    file_field: str, file: Path, fields: dict[str, str]
) -> tuple[bytes, str]:
    """Encode a file part, then the fields, as multipart/form-data."""
    boundary = uuid.uuid4().hex
    file_type = mimetypes.guess_type(file.name)[0] or "application/octet-stream"
    file_head = (
        f'Content-Disposition: form-data; name="{file_field}"; '
        f'filename="{file.name}"\r\n'
        f"Content-Type: {file_type}"
    )
    parts = [(file_head, file.read_bytes())] + [
        (f'Content-Disposition: form-data; name="{name}"', value.encode())
        for name, value in fields.items()
    ]
    body = b"".join(
        f"--{boundary}\r\n{head}\r\n\r\n".encode() + content + b"\r\n"
        for head, content in parts
    )
    body += f"--{boundary}--\r\n".encode()
    return body, f"multipart/form-data; boundary={boundary}"


def poll_until(
    fetch: Callable[[], dict],
    done: Callable[[dict], bool],
    *,
    job: str,
    interval: float,
    timeout: float,
) -> dict:
    """Call ``fetch`` every ``interval`` seconds until ``done`` accepts its result.

    Errors from ``fetch`` end the polling. Raises JlcpcbAPIError naming the
    job once ``timeout`` seconds have passed without a done result.
    """
    start = time.monotonic()
    while True:
        result = fetch()
        if done(result):
            return result
        waited = time.monotonic() - start
        if waited >= timeout:
            raise JlcpcbAPIError(
                f"Timed out waiting for {job} after {waited:.0f} s."
            )
        time.sleep(interval)


def get_web_client() -> WebClient:
    """Get or create the singleton web client."""
    global _web_client_instance
    if _web_client_instance is None:
        from jlcpcb_cli.core.auth import load_browser_cookies

        cookies = load_browser_cookies()
        if not cookies:
            raise JlcpcbAPIError(
                "No saved cookies. Run 'jlcpcb-cli login' first."
            )
        _web_client_instance = WebClient(cookies)
    return _web_client_instance
