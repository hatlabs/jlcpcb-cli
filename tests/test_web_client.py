"""Tests for WebClient auth error handling and cookie selection."""

import email
import email.message
import email.policy
import json
import urllib.error
import urllib.request
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from jlcpcb_cli.core import auth, web_client
from jlcpcb_cli.core.cookies import JLCPCB_HOST
from jlcpcb_cli.core.web_client import (
    CART_HOST,
    JlcpcbAPIError,
    JlcpcbRefusedError,
    WebClient,
    get_web_client,
    poll_until,
)

_CART_FIXTURES = Path(__file__).parent / "fixtures" / "cart"
_CORE = "/overseas-core-platform"


def _fixture(name: str) -> dict:
    return json.loads((_CART_FIXTURES / f"{name}.json").read_text())


@pytest.fixture(autouse=True)
def _no_network():
    """Fail any test that would reach a real server; tests patch over this."""
    refuse = AssertionError("test attempted a real HTTP request")
    with (
        patch.object(urllib.request.HTTPSHandler, "https_open", side_effect=refuse),
        patch.object(urllib.request.HTTPHandler, "http_open", side_effect=refuse),
    ):
        yield


def _make_client() -> WebClient:
    """Create a WebClient with fake cookies."""
    cookies = [
        {"name": "XSRF-TOKEN", "value": "fake-xsrf", "domain": "jlcpcb.com"},
        {"name": "JLCPCB_SESSION_ID", "value": "fake-session", "domain": "jlcpcb.com"},
    ]
    return WebClient(cookies)


def _mock_http(responses: list[dict]):
    """Patch _http_request to return responses in order."""
    it = iter(responses)
    return patch.object(
        WebClient,
        "_http_request",
        side_effect=lambda *a, **kw: next(it),
    )


class TestCheckSuccess:
    def test_success_true_passes(self):
        WebClient._check_success({"success": True, "data": {}})

    def test_no_success_field_passes(self):
        # Some endpoints may not include "success" at all
        WebClient._check_success({"data": {}})

    def test_success_false_raises(self):
        with pytest.raises(JlcpcbAPIError, match="API error.*code=500"):
            WebClient._check_success(
                {"success": False, "code": 500, "message": "Internal error"}
            )

    def test_success_false_keeps_jlcpcbs_code(self):
        with pytest.raises(JlcpcbAPIError) as raised:
            WebClient._check_success(
                {"success": False, "code": 605, "message": "parts missing"}
            )

        assert raised.value.code == 605

    def test_error_without_a_code_has_none(self):
        with pytest.raises(JlcpcbAPIError) as raised:
            WebClient._check_success({"success": False})

        assert raised.value.code is None

    def test_success_false_uses_msg_field(self):
        with pytest.raises(JlcpcbAPIError, match="something broke"):
            WebClient._check_success(
                {"success": False, "code": 999, "msg": "something broke"}
            )

    def test_success_false_unknown_error(self):
        with pytest.raises(JlcpcbAPIError, match="unknown error"):
            WebClient._check_success({"success": False})


class TestApiPostErrorHandling:
    def test_success_false_raises_after_fresh_key(self):
        """API returns success:false with non-auth code — should raise."""
        client = _make_client()
        secret_resp = {"data": {"keyId": "secret123"}}
        fail_resp = {"success": False, "code": 500, "message": "Server error"}

        with _mock_http([secret_resp, fail_resp]):
            with pytest.raises(JlcpcbAPIError, match="API error.*code=500"):
                client.api_post("/test", {})

    def test_stale_key_then_success_false_raises(self):
        """Stale key retry succeeds, but new response is still a failure."""
        client = _make_client()
        secret_resp = {"data": {"keyId": "secret123"}}
        stale_resp = {"success": False, "code": 401}
        new_secret_resp = {"data": {"keyId": "secret456"}}
        fail_resp = {"success": False, "code": 500, "message": "Server error"}

        with _mock_http([secret_resp, stale_resp, new_secret_resp, fail_resp]):
            with pytest.raises(JlcpcbAPIError, match="API error.*code=500"):
                client.api_post("/test", {})

    def test_stale_key_then_success_passes(self):
        """Stale key retry succeeds with valid data."""
        client = _make_client()
        secret_resp = {"data": {"keyId": "secret123"}}
        stale_resp = {"success": False, "code": 403}
        new_secret_resp = {"data": {"keyId": "secret456"}}
        ok_resp = {"success": True, "data": {"list": [{"id": 1}]}}

        with _mock_http([secret_resp, stale_resp, new_secret_resp, ok_resp]):
            result = client.api_post("/test", {})
            assert result["data"]["list"][0]["id"] == 1


class TestApiGetErrorHandling:
    def test_success_false_raises(self):
        client = _make_client()
        secret_resp = {"data": {"keyId": "secret123"}}
        fail_resp = {"success": False, "code": 403, "message": "Forbidden"}

        # code 403 on first call triggers stale key retry;
        # if retry also returns non-auth failure, it should raise
        new_secret_resp = {"data": {"keyId": "secret456"}}
        fail_resp2 = {"success": False, "code": 500, "message": "Server error"}

        with _mock_http([secret_resp, fail_resp, new_secret_resp, fail_resp2]):
            with pytest.raises(JlcpcbAPIError, match="API error.*code=500"):
                client.api_get("/test")


# ---------------------------------------------------------------------------
# Cookie selection: each cookie goes only to hosts its domain matches
# ---------------------------------------------------------------------------


def _saved(name: str, value: str, domain: str | None = None) -> dict:
    cookie = {"name": name, "value": value}
    if domain is not None:
        cookie["domain"] = domain
    return cookie


class _FakeResponse:
    """A response as urllib's HTTPS handler returns it, without a connection."""

    def __init__(
        self,
        body: dict | bytes,
        status: int = 200,
        headers: dict[str, str] | None = None,
    ):
        if isinstance(body, dict):
            body = json.dumps(body).encode()
            headers = {"Content-Type": "application/json", **(headers or {})}
        self._body = body
        self.code = self.status = status
        self.msg = ""
        self.headers = email.message.Message()
        for name, value in (headers or {}).items():
            self.headers[name] = value

    def info(self) -> email.message.Message:
        return self.headers

    def read(self, *_args) -> bytes:
        return self._body

    def close(self) -> None:
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _capture_requests(responses: list[dict | _FakeResponse | Exception]):
    """Fake the HTTPS transport, so urllib builds, sends and records requests.

    An exception in ``responses`` is raised where its response would be.
    """
    return patch.object(
        urllib.request.HTTPSHandler,
        "https_open",
        side_effect=[
            r if isinstance(r, (_FakeResponse, Exception)) else _FakeResponse(r)
            for r in responses
        ],
    )


def _cookie_pairs(request) -> list[tuple[str, str]]:
    header = request.get_header("Cookie")
    if header is None:
        return []
    return [tuple(pair.split("=", 1)) for pair in header.split("; ")]


def _sent_cookies(client: WebClient, url: str) -> list[tuple[str, str]]:
    with _capture_requests([{}]) as transport:
        client._http_request(url)
    return _cookie_pairs(transport.call_args.args[0])


_SESSION = _saved("JLCPCB_SESSION_ID", "session", ".jlcpcb.com")
_XSRF = _saved("XSRF-TOKEN", "xsrf", "jlcpcb.com")
_GOOGLE = _saved("SID", "google", ".google.com")


class TestCookieSelection:
    def test_api_requests_to_jlcpcb_carry_only_jlcpcb_cookies(self):
        client = WebClient([_SESSION, _XSRF, _GOOGLE])
        responses = [{"data": {"keyId": "secret"}}, {"success": True}]

        with _capture_requests(responses) as transport:
            client.api_get("/orders")

        requests = [c.args[0] for c in transport.call_args_list]
        assert len(requests) == len(responses)
        for request in requests:
            assert _cookie_pairs(request) == [
                ("JLCPCB_SESSION_ID", "session"),
                ("XSRF-TOKEN", "xsrf"),
            ]

    def test_subdomain_gets_domain_cookie_but_not_host_only_cookie(self):
        client = WebClient([_SESSION, _XSRF, _GOOGLE])

        assert _sent_cookies(client, "https://cart.jlcpcb.com/api/x") == [
            ("JLCPCB_SESSION_ID", "session")
        ]

    @pytest.mark.parametrize(
        "domain",
        [
            "evil-jlcpcb.com",
            ".evil-jlcpcb.com",
            "jlcpcb.com.example.org",
            ".jlcpcb.com.example.org",
        ],
    )
    @pytest.mark.parametrize(
        "url", ["https://jlcpcb.com/api/x", "https://cart.jlcpcb.com/api/x"]
    )
    def test_lookalike_domains_never_reach_jlcpcb(self, domain, url):
        client = WebClient([_SESSION, _saved("lookalike", "v", domain)])

        assert ("lookalike", "v") not in _sent_cookies(client, url)

    def test_cookie_without_domain_is_sent_nowhere(self):
        client = WebClient([_saved("nodomain", "v")])

        assert _sent_cookies(client, "https://jlcpcb.com/api/x") == []
        assert _sent_cookies(client, "https://cart.jlcpcb.com/api/x") == []

    def test_same_name_on_different_hosts_go_to_their_own_host(self):
        client = WebClient(
            [
                _saved("XSRF-TOKEN", "main", "jlcpcb.com"),
                _saved("XSRF-TOKEN", "cart", "cart.jlcpcb.com"),
            ]
        )

        assert _sent_cookies(client, "https://jlcpcb.com/api/x") == [
            ("XSRF-TOKEN", "main")
        ]
        assert _sent_cookies(client, "https://cart.jlcpcb.com/api/x") == [
            ("XSRF-TOKEN", "cart")
        ]

    def test_client_from_saved_file_never_sends_other_sites_cookies(
        self, tmp_path, monkeypatch
    ):
        cookies_file = tmp_path / "browser-cookies.json"
        cookies_file.write_text(json.dumps([_SESSION, _XSRF, _GOOGLE]))
        monkeypatch.setattr(auth, "COOKIE_DIR", tmp_path)
        monkeypatch.setattr(auth, "COOKIES_FILE", cookies_file)
        monkeypatch.setattr(web_client, "_web_client_instance", None)
        responses = [{"data": {"keyId": "secret"}}, {"success": True}]

        with _capture_requests(responses) as transport:
            get_web_client().api_get("/orders")

        for call in transport.call_args_list:
            assert ("SID", "google") not in _cookie_pairs(call.args[0])
        assert _GOOGLE not in json.loads(cookies_file.read_text())

    def test_no_cookie_header_when_no_cookie_matches(self):
        client = WebClient([_SESSION, _XSRF])

        with _capture_requests([{}]) as transport:
            client._http_request("https://example.org/")

        assert transport.call_args.args[0].get_header("Cookie") is None


class TestXsrfToken:
    @staticmethod
    def _xsrf_header_sent(client: WebClient) -> str:
        responses = [{"data": {"keyId": "secret"}}, {"success": True}]
        with _capture_requests(responses) as transport:
            client.api_get("/orders")
        return transport.call_args.args[0].get_header("X-xsrf-token")

    def test_uses_jlcpcb_token_not_another_hosts(self):
        client = WebClient(
            [
                _saved("XSRF-TOKEN", "main", "jlcpcb.com"),
                _saved("XSRF-TOKEN", "cart", "cart.jlcpcb.com"),
            ]
        )

        assert self._xsrf_header_sent(client) == "main"

    @pytest.mark.parametrize("reverse", [False, True])
    def test_header_matches_first_token_cookie_sent(self, reverse):
        cookies = [
            _saved("XSRF-TOKEN", "parent", ".jlcpcb.com"),
            _saved("XSRF-TOKEN", "host", "jlcpcb.com"),
        ]
        client = WebClient(cookies[::-1] if reverse else cookies)
        responses = [{"data": {"keyId": "secret"}}, {"success": True}]

        with _capture_requests(responses) as transport:
            client.api_get("/orders")

        request = transport.call_args.args[0]
        first_token = next(v for n, v in _cookie_pairs(request) if n == "XSRF-TOKEN")
        assert request.get_header("X-xsrf-token") == first_token

    def test_raises_when_token_is_empty(self):
        client = WebClient([_saved("XSRF-TOKEN", "", "jlcpcb.com")])

        with pytest.raises(JlcpcbAPIError, match="No XSRF-TOKEN cookie"):
            client.api_get("/orders")

    def test_raises_when_only_another_host_has_a_token(self):
        client = WebClient([_saved("XSRF-TOKEN", "cart", "cart.jlcpcb.com")])

        with pytest.raises(JlcpcbAPIError, match="No XSRF-TOKEN cookie"):
            client.api_get("/orders")


class TestJlcpcbRequestShape:
    """The URLs, bodies and headers jlcpcb.com calls send."""

    _COOKIE = "JLCPCB_SESSION_ID=session; XSRF-TOKEN=xsrf"

    @staticmethod
    def _requests(call) -> list:
        client = WebClient([_SESSION, _XSRF, _GOOGLE])
        responses = [{"data": {"keyId": "secret"}}, {"success": True}]
        with _capture_requests(responses) as transport:
            call(client)
        return [c.args[0] for c in transport.call_args_list]

    def test_key_exchange(self):
        key_exchange, _ = self._requests(lambda c: c.api_get("/orders"))

        assert key_exchange.full_url == (
            "https://jlcpcb.com/api/overseas-core-platform/secret/update"
        )
        assert key_exchange.get_method() == "POST"
        assert json.loads(key_exchange.data).keys() == {"keyId"}
        assert key_exchange.headers == {
            "Cookie": self._COOKIE,
            "User-agent": web_client._USER_AGENT,
            "Content-type": "application/json",
            "X-xsrf-token": "xsrf",
        }

    def test_get(self):
        _, call = self._requests(
            lambda c: c.api_get("/orders/list", {"page": "1", "q": "a b"})
        )

        assert call.full_url == "https://jlcpcb.com/api/orders/list?page=1&q=a+b"
        assert call.get_method() == "GET"
        assert call.data is None
        assert call.headers == {
            "Cookie": self._COOKIE,
            "User-agent": web_client._USER_AGENT,
            "X-xsrf-token": "xsrf",
            "Secretkey": "secret",
        }

    def test_post(self):
        _, call = self._requests(lambda c: c.api_post("/billing/list", {"page": 1}))

        assert call.full_url == "https://jlcpcb.com/api/billing/list"
        assert call.get_method() == "POST"
        assert call.data == b'{"page": 1}'
        assert call.headers == {
            "Cookie": self._COOKIE,
            "User-agent": web_client._USER_AGENT,
            "Content-type": "application/json",
            "X-xsrf-token": "xsrf",
            "Secretkey": "secret",
        }

    def test_post_with_a_json_array_body(self):
        _, call = self._requests(
            lambda c: c.api_post("/clientAuth/checkWhiteByCodeList", ["a_list"])
        )

        assert call.get_method() == "POST"
        assert json.loads(call.data) == ["a_list"]
        assert call.get_header("Content-type") == "application/json"

    def test_post_without_a_body(self):
        _, call = self._requests(
            lambda c: c.api_post("/shoppingCart/checkOrderPlateBrand", None)
        )

        assert call.get_method() == "POST"
        assert call.data == b""


class TestCartHost:
    def test_calls_go_to_cart_with_domain_cookies_and_the_one_key(self):
        client = WebClient([_SESSION, _XSRF, _GOOGLE])
        responses = [_fixture("secret_update"), {"success": True}, {"success": True}]

        with _capture_requests(responses) as transport:
            client.api_post(f"{_CORE}/temp/add", {"a": 1}, host=CART_HOST)
            client.api_get(
                f"{_CORE}/customer/customerInfo", {"_t": "1"}, host=CART_HOST
            )

        key_exchange, post, get = [c.args[0] for c in transport.call_args_list]
        assert key_exchange.full_url == (
            "https://jlcpcb.com/api/overseas-core-platform/secret/update"
        )
        assert post.full_url == (
            "https://cart.jlcpcb.com/api/overseas-core-platform/temp/add"
        )
        assert get.full_url == (
            "https://cart.jlcpcb.com/api/overseas-core-platform"
            "/customer/customerInfo?_t=1"
        )
        for request in (post, get):
            assert _cookie_pairs(request) == [("JLCPCB_SESSION_ID", "session")]
            assert request.get_header("Secretkey") == "keyId-2"
            assert request.get_header("X-xsrf-token") == "xsrf"


class TestFormPost:
    def test_sends_a_form_encoded_body(self):
        client = WebClient([_SESSION, _XSRF])
        responses = [_fixture("secret_update"), _fixture("analysis_gerber_running")]

        with _capture_requests(responses) as transport:
            result = client.api_post_form(
                f"{_CORE}/order/analysisGerber",
                {"fileId": "fileId-2", "calculationCostsType": "1"},
                host=CART_HOST,
            )

        request = transport.call_args.args[0]
        assert request.full_url == (
            "https://cart.jlcpcb.com/api/overseas-core-platform/order/analysisGerber"
        )
        assert request.get_method() == "POST"
        assert request.get_header("Content-type") == (
            "application/x-www-form-urlencoded"
        )
        assert request.data == b"fileId=fileId-2&calculationCostsType=1"
        assert request.get_header("Secretkey") == "keyId-2"
        assert result["data"]["head"] == "timeout"


class TestStaleKeyRetry:
    """A body code 401 or 403 makes the client fetch a new key and resend."""

    _STALE = {"success": False, "code": 401}
    _NEW_KEY = {"success": True, "code": 200, "data": {"keyId": "keyId-3"}}

    def _attempts(self, call) -> list:
        client = WebClient([_SESSION, _XSRF])
        responses = [
            _fixture("secret_update"),
            self._STALE,
            self._NEW_KEY,
            {"success": True},
        ]
        with _capture_requests(responses) as transport:
            call(client)
        assert _hosts(transport) == [JLCPCB_HOST, CART_HOST] * 2
        requests = [c.args[0] for c in transport.call_args_list]
        return [r for r in requests if r.host == CART_HOST]

    @staticmethod
    def _assert_resent_with_new_key(first, retried, content_type: str) -> None:
        assert retried.full_url == first.full_url
        assert retried.data == first.data
        assert first.get_header("Content-type").startswith(content_type)
        assert retried.get_header("Content-type") == first.get_header("Content-type")
        assert first.get_header("Secretkey") == "keyId-2"
        assert retried.get_header("Secretkey") == "keyId-3"

    def test_form_post_is_resent(self):
        first, retried = self._attempts(
            lambda c: c.api_post_form(
                f"{_CORE}/order/analysisGerber",
                {"fileId": "fileId-2", "calculationCostsType": "1"},
                host=CART_HOST,
            )
        )

        assert first.data == b"fileId=fileId-2&calculationCostsType=1"
        self._assert_resent_with_new_key(
            first, retried, "application/x-www-form-urlencoded"
        )

    def test_upload_is_resent(self, tmp_path):
        file = tmp_path / "gerbers.zip"
        file.write_bytes(b"PK\x03\x04 gerbers")

        first, retried = self._attempts(
            lambda c: c.api_upload(
                f"{_CORE}/file/uploadGerber",
                file_field="gerberFile",
                file=file,
                fields={"calculationCostsType": "1"},
                host=CART_HOST,
            )
        )

        assert b"PK\x03\x04 gerbers" in first.data
        self._assert_resent_with_new_key(first, retried, "multipart/form-data")


def _form_parts(request) -> list[tuple[str, str | None, str, bytes]]:
    """Parse a multipart/form-data request into (name, filename, type, body)."""
    head = f"Content-Type: {request.get_header('Content-type')}\r\n\r\n"
    message = email.message_from_bytes(
        head.encode() + request.data, policy=email.policy.HTTP
    )
    assert message.get_content_type() == "multipart/form-data"
    return [
        (
            part.get_param("name", header="content-disposition"),
            part.get_filename(),
            part.get_content_type(),
            part.get_payload(decode=True),
        )
        for part in message.iter_parts()
    ]


class TestUpload:
    _CONTENT = b"PK\x03\x04 binary \xff\x00\r\n--not-a-boundary\r\n"

    def _upload(self, tmp_path, filename: str, **kwargs):
        file = tmp_path / filename
        file.write_bytes(self._CONTENT)
        client = WebClient([_SESSION, _XSRF])
        responses = [_fixture("secret_update"), _fixture("upload_gerber")]
        with _capture_requests(responses) as transport:
            result = client.api_upload(file=file, host=CART_HOST, **kwargs)
        return result, transport.call_args.args[0]

    def test_gerber_zip(self, tmp_path):
        result, request = self._upload(
            tmp_path,
            "gerbers.zip",
            path=f"{_CORE}/file/uploadGerber",
            file_field="gerberFile",
            fields={"calculationCostsType": "1"},
        )

        assert request.full_url == (
            "https://cart.jlcpcb.com/api/overseas-core-platform/file/uploadGerber"
        )
        assert request.get_method() == "POST"
        assert _form_parts(request) == [
            ("gerberFile", "gerbers.zip", "application/zip", self._CONTENT),
            ("calculationCostsType", None, "text/plain", b"1"),
        ]
        assert request.get_header("Secretkey") == "keyId-2"
        assert _cookie_pairs(request) == [("JLCPCB_SESSION_ID", "session")]
        assert result["data"]["fileId"] == "fileId-2"

    def test_bom_with_query_parameter(self, tmp_path):
        _, request = self._upload(
            tmp_path,
            "bom.csv",
            path=f"{_CORE}/bomCpl/upload/file",
            params={"fileType": "bom"},
            file_field="bomCplFile",
            fields={"multiSheetCheckFlag": "true"},
        )

        assert request.full_url == (
            "https://cart.jlcpcb.com/api/overseas-core-platform"
            "/bomCpl/upload/file?fileType=bom"
        )
        assert _form_parts(request) == [
            ("bomCplFile", "bom.csv", "text/csv", self._CONTENT),
            ("multiSheetCheckFlag", None, "text/plain", b"true"),
        ]

    def test_upload_gets_a_longer_timeout_than_other_calls(self, tmp_path):
        file = tmp_path / "gerbers.zip"
        file.write_bytes(self._CONTENT)
        client = WebClient([_SESSION, _XSRF])
        responses = [
            _fixture("secret_update"),
            _fixture("upload_gerber"),
            {"success": True},
        ]

        with _capture_requests(responses) as transport:
            client.api_upload(
                f"{_CORE}/file/uploadGerber",
                file_field="gerberFile",
                file=file,
                fields={},
                host=CART_HOST,
            )
            client.api_get("/orders")

        timeouts = [c.args[0].timeout for c in transport.call_args_list]
        assert timeouts == [30, 300, 30]

    def test_unknown_file_type_is_sent_as_octet_stream(self, tmp_path):
        _, request = self._upload(
            tmp_path,
            "board.gerbers",
            path=f"{_CORE}/file/uploadGerber",
            file_field="gerberFile",
            fields={},
        )

        assert _form_parts(request) == [
            ("gerberFile", "board.gerbers", "application/octet-stream", self._CONTENT),
        ]


def _hosts(transport) -> list[str]:
    return [c.args[0].host for c in transport.call_args_list]


class TestRedirects:
    @pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
    @pytest.mark.parametrize(
        ("location", "named_host"),
        [
            ("https://login.example.org/sso", "login.example.org"),
            ("/user/login", "cart.jlcpcb.com"),
        ],
    )
    def test_redirect_is_not_followed(self, status, location, named_host):
        client = WebClient([_SESSION, _XSRF])
        redirect = _FakeResponse(b"", status=status, headers={"Location": location})
        followed = {"success": True}
        responses = [_fixture("secret_update"), redirect, followed]

        with _capture_requests(responses) as transport:
            with pytest.raises(JlcpcbAPIError, match=rf"{status}.*{named_host}"):
                client.api_post(f"{_CORE}/temp/add", {}, host=CART_HOST)

        assert _hosts(transport) == ["jlcpcb.com", "cart.jlcpcb.com"]

    def test_redirect_without_location(self):
        client = WebClient([_SESSION, _XSRF])
        redirect = _FakeResponse(b"", status=302)

        with _capture_requests([_fixture("secret_update"), redirect]):
            with pytest.raises(JlcpcbAPIError, match="302.*without a Location"):
                client.api_get("/orders")


class TestSessionExpired:
    _CUSTOMER_INFO = f"{_CORE}/customer/customerInfo"

    @pytest.mark.parametrize("host", [JLCPCB_HOST, CART_HOST])
    @pytest.mark.parametrize(
        "logged_out",
        [
            _FakeResponse(_fixture("customer_info_logged_out")),
            _FakeResponse(b"", status=460),
        ],
        ids=["body code 460", "HTTP 460"],
    )
    def test_raises_login_hint_without_retry(self, host, logged_out):
        client = WebClient([_SESSION, _XSRF])

        with _capture_requests([_fixture("secret_update"), logged_out]) as transport:
            with pytest.raises(JlcpcbAPIError, match="Run 'jlcpcb-cli login'"):
                client.api_get(self._CUSTOMER_INFO, {"_t": "1"}, host=host)

        assert _hosts(transport) == [JLCPCB_HOST, host]

    def test_logged_out_key_exchange_raises_login_hint(self):
        client = WebClient([_SESSION, _XSRF])

        with _capture_requests([_fixture("customer_info_logged_out")]) as transport:
            with pytest.raises(JlcpcbAPIError, match="Run 'jlcpcb-cli login'"):
                client.api_get(self._CUSTOMER_INFO, host=CART_HOST)

        assert _hosts(transport) == [JLCPCB_HOST]

    def test_logged_in_session_check_passes(self):
        client = WebClient([_SESSION, _XSRF])
        responses = [_fixture("secret_update"), _fixture("customer_info_ok")]

        with _capture_requests(responses):
            result = client.api_get(self._CUSTOMER_INFO, {"_t": "1"}, host=CART_HOST)

        assert result == _fixture("customer_info_ok")


_HTML = b"<!DOCTYPE html><html><body>Access Denied</body></html>"


class TestRefusals:
    @pytest.mark.parametrize(
        ("refusal", "named"),
        [
            (
                _FakeResponse(_HTML, headers={"Content-Type": "text/html"}),
                "HTTP 200, text/html",
            ),
            (
                _FakeResponse(_HTML, status=403, headers={"Content-Type": "text/html"}),
                "HTTP 403, text/html",
            ),
            (_FakeResponse(b""), "HTTP 200, no content type"),
        ],
        ids=["HTML with HTTP 200", "HTTP 403", "empty body"],
    )
    def test_raises_after_one_request(self, refusal, named):
        client = WebClient([_SESSION, _XSRF])
        retry = [_fixture("secret_update"), {"success": True}]
        responses = [_fixture("secret_update"), refusal, *retry]

        with _capture_requests(responses) as transport:
            with pytest.raises(JlcpcbRefusedError) as raised:
                client.api_post(f"{_CORE}/temp/add", {}, host=CART_HOST)

        assert _hosts(transport) == [JLCPCB_HOST, CART_HOST]
        message = str(raised.value)
        assert "refused" in message
        assert "cart.jlcpcb.com/api/overseas-core-platform/temp/add" in message
        assert named in message
        assert "not retried" in message
        assert "Access Denied" not in message
        assert "browser" not in message
        assert isinstance(raised.value, JlcpcbAPIError)

    def test_403_with_json_body_names_its_start(self):
        client = WebClient([_SESSION, _XSRF])
        body = json.dumps({"success": False, "message": "denied " + "x" * 300})
        refusal = _FakeResponse(
            body.encode(),
            status=403,
            headers={"Content-Type": "application/json;charset=UTF-8"},
        )
        retry = [_fixture("secret_update"), {"success": True}]
        responses = [_fixture("secret_update"), refusal, *retry]

        with _capture_requests(responses) as transport:
            with pytest.raises(JlcpcbRefusedError) as raised:
                client.api_post(f"{_CORE}/temp/add", {}, host=CART_HOST)

        assert _hosts(transport) == [JLCPCB_HOST, CART_HOST]
        message = str(raised.value)
        assert "HTTP 403, application/json;charset=UTF-8" in message
        assert "not retried" in message
        assert message.endswith(body[:200])
        assert body[:201] not in message

    def test_refused_key_exchange_raises(self):
        client = WebClient([_SESSION, _XSRF])
        refusal = _FakeResponse(
            _HTML, status=403, headers={"Content-Type": "text/html"}
        )

        with _capture_requests([refusal]) as transport:
            with pytest.raises(JlcpcbRefusedError, match="secret/update"):
                client.api_get("/orders")

        assert _hosts(transport) == [JLCPCB_HOST]

    def test_other_http_errors_keep_their_message(self):
        client = WebClient([_SESSION, _XSRF])
        error = _FakeResponse(b"Bad Gateway", status=502)

        with _capture_requests([_fixture("secret_update"), error]):
            with pytest.raises(JlcpcbAPIError, match="HTTP 502: Bad Gateway") as raised:
                client.api_get("/orders")

        assert not isinstance(raised.value, JlcpcbRefusedError)


class _FakeClock:
    """Stands in for the time module: sleeping advances the clock."""

    def __init__(self):
        self.now = 1000.0
        self.sleeps: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


@pytest.fixture
def clock(monkeypatch) -> _FakeClock:
    fake = _FakeClock()
    monkeypatch.setattr(web_client, "time", fake)
    return fake


_RUNNING = _fixture("analysis_gerber_running")
_DETECTED = _fixture("analysis_gerber_done")


def _gerber_detected(response: dict) -> bool:
    return response["data"]["head"] != "timeout"


class TestPollUntil:
    def test_returns_the_done_response_after_two_running(self, clock):
        responses = iter([_RUNNING, _RUNNING, _DETECTED])

        result = poll_until(
            lambda: next(responses),
            _gerber_detected,
            job="gerber detection",
            interval=2,
            timeout=300,
        )

        assert result == _DETECTED
        assert clock.sleeps == [2, 2]

    def test_done_at_once_does_not_sleep(self, clock):
        result = poll_until(
            lambda: _DETECTED,
            _gerber_detected,
            job="gerber detection",
            interval=2,
            timeout=300,
        )

        assert result == _DETECTED
        assert clock.sleeps == []

    def test_timeout_names_the_job_and_time_waited(self, clock):
        fetched_at: list[float] = []

        def fetch() -> dict:
            fetched_at.append(clock.now)
            return _RUNNING

        with pytest.raises(JlcpcbAPIError, match=r"gerber detection.* 10 s"):
            poll_until(
                fetch,
                _gerber_detected,
                job="gerber detection",
                interval=2,
                timeout=10,
            )

        assert fetched_at == [1000, 1002, 1004, 1006, 1008, 1010]

    def test_an_error_while_polling_ends_it(self, clock):
        refusal = JlcpcbRefusedError("cart.jlcpcb.com/api/x", 403, "text/html")
        fetch = Mock(side_effect=[_RUNNING, refusal, _DETECTED])

        with pytest.raises(JlcpcbRefusedError):
            poll_until(
                fetch,
                _gerber_detected,
                job="gerber detection",
                interval=2,
                timeout=300,
            )

        assert fetch.call_count == 2
        assert clock.sleeps == [2]

    def test_polls_gerber_detection_through_the_client(self, clock):
        client = WebClient([_SESSION, _XSRF])
        responses = [_fixture("secret_update"), _RUNNING, _RUNNING, _DETECTED]

        with _capture_requests(responses) as transport:
            result = poll_until(
                lambda: client.api_post_form(
                    f"{_CORE}/order/analysisGerber",
                    {"fileId": "fileId-2", "calculationCostsType": "1"},
                    host=CART_HOST,
                ),
                _gerber_detected,
                job="gerber detection",
                interval=2,
                timeout=300,
            )

        assert result["data"]["stencilLayer"] == "4"
        assert _hosts(transport) == [JLCPCB_HOST] + [CART_HOST] * 3


class TestConnectionErrors:
    def test_failure_to_send_raises_connection_error(self):
        client = WebClient([_SESSION, _XSRF])
        failure = urllib.error.URLError(OSError("Network is unreachable"))

        with _capture_requests([_fixture("secret_update"), failure]):
            with pytest.raises(
                JlcpcbAPIError, match="Connection error: Network is unreachable"
            ):
                client.api_get("/orders")
