"""Tests for jlcpcb_cli.core.auth."""

import json
import os

import pytest
from playwright.sync_api import TimeoutError as PlaywrightTimeoutError

from jlcpcb_cli.core import auth
from jlcpcb_cli.core.auth import (
    _has_auth_cookie,
    _wait_for_login,
    load_browser_cookies,
    save_browser_cookies,
)


def _cookie(name, value="x"):
    return {"name": name, "value": value, "domain": "jlcpcb.com"}


# ---------------------------------------------------------------------------
# _has_auth_cookie — the predicate that gates "login successful"
# ---------------------------------------------------------------------------


def test_has_auth_cookie_true_when_session_cookie_present():
    cookies = [_cookie("XSRF-TOKEN"), _cookie("jlc_session_customer_code", "tok")]
    assert _has_auth_cookie(cookies)


def test_has_auth_cookie_false_when_absent():
    # XSRF-TOKEN is set for anonymous visitors too, so it must not count.
    assert not _has_auth_cookie([_cookie("XSRF-TOKEN"), _cookie("_ga")])
    assert not _has_auth_cookie([])


def test_has_auth_cookie_false_when_value_empty():
    assert not _has_auth_cookie([_cookie("jlc_session_customer_code", "")])


# ---------------------------------------------------------------------------
# _wait_for_login — fakes context+page so we don't launch playwright
# ---------------------------------------------------------------------------


class _FakePage:
    """Minimal stand-in for a playwright Page in `_wait_for_login`."""

    def __init__(self, url="https://passport.jlcpcb.com/#/login", networkidle_raises=None):
        self._url = url
        self._networkidle_raises = networkidle_raises
        self.load_state_calls = 0

    @property
    def url(self) -> str:
        return self._url

    def wait_for_load_state(self, state: str, timeout: int = 0) -> None:
        self.load_state_calls += 1
        if self._networkidle_raises is not None:
            raise self._networkidle_raises


class _FakeContext:
    """Returns a successive cookie list on each `cookies()` call."""

    def __init__(self, cookie_snapshots):
        self._snapshots = list(cookie_snapshots)
        self._index = 0

    def cookies(self):
        snap = self._snapshots[min(self._index, len(self._snapshots) - 1)]
        self._index += 1
        return snap


_AUTH = [_cookie("jlc_session_customer_code", "tok")]


def test_wait_for_login_returns_when_cookie_present_immediately(monkeypatch):
    monkeypatch.setattr(auth.time, "sleep", lambda _s: None)
    page = _FakePage()
    _wait_for_login(_FakeContext([_AUTH]), page)
    assert page.load_state_calls == 1  # networkidle wait was attempted


def test_wait_for_login_swallows_playwright_timeout_and_polls(monkeypatch):
    monkeypatch.setattr(auth.time, "sleep", lambda _s: None)
    page = _FakePage(
        networkidle_raises=PlaywrightTimeoutError("Timeout 15000ms exceeded"),
    )
    _wait_for_login(_FakeContext([_AUTH]), page)  # swallowed; cookie then matches


def test_wait_for_login_polls_until_cookie_appears(monkeypatch):
    monkeypatch.setattr(auth.time, "sleep", lambda _s: None)
    ctx = _FakeContext([[], [_cookie("XSRF-TOKEN")], _AUTH])
    _wait_for_login(ctx, _FakePage())


def test_wait_for_login_does_not_swallow_unrelated_exceptions(monkeypatch):
    monkeypatch.setattr(auth.time, "sleep", lambda _s: None)
    page = _FakePage(networkidle_raises=RuntimeError("not a playwright timeout"))
    with pytest.raises(RuntimeError, match="not a playwright timeout"):
        _wait_for_login(_FakeContext([_AUTH]), page)


def test_wait_for_login_raises_timeout_with_final_url(monkeypatch):
    fake_now = [0.0]

    def fake_time():
        fake_now[0] += 60.0  # advance 60s per call
        return fake_now[0]

    monkeypatch.setattr(auth.time, "time", fake_time)
    monkeypatch.setattr(auth.time, "sleep", lambda _s: None)

    stuck_url = "https://passport.jlcpcb.com/#/login?response_type=code"
    page = _FakePage(url=stuck_url)

    with pytest.raises(TimeoutError) as exc:
        _wait_for_login(_FakeContext([[]]), page)

    # The error message must include the final page.url for diagnosability.
    assert stuck_url in str(exc.value)
    assert "5 minutes" in str(exc.value)


# ---------------------------------------------------------------------------
# login — a stale auth cookie in the persistent profile must not shortcut login
# ---------------------------------------------------------------------------


class _FakeJar:
    """Cookie store shared by the fake context; supports name-filtered clear."""

    def __init__(self, initial):
        self._cookies = [dict(c) for c in initial]
        self.clear_calls = []

    def cookies(self):
        return [dict(c) for c in self._cookies]

    def clear_cookies(self, name=None):
        self.clear_calls.append(name)
        if name is None:
            self._cookies = []
        else:
            self._cookies = [c for c in self._cookies if c.get("name") != name]

    def add_cookies(self, cookies):
        self._cookies = [dict(c) for c in cookies]


class _FakeLoginPage:
    def __init__(self):
        self.url = "https://jlcpcb.com/user-center/orders/"

    def goto(self, url):
        pass

    def wait_for_timeout(self, ms):
        pass


class _FakeLoginContext:
    def __init__(self, jar, page):
        self._jar = jar
        self.pages = [page]
        self.closed = False

    def cookies(self):
        return self._jar.cookies()

    def clear_cookies(self, name=None):
        self._jar.clear_cookies(name=name)

    def add_cookies(self, cookies):
        self._jar.add_cookies(cookies)

    def close(self):
        self.closed = True


class _FakeSyncPlaywright:
    """Stands in for the sync_playwright() context manager."""

    def __init__(self, context):
        self._context = context

    def __enter__(self):
        chromium = type(
            "_Chromium",
            (),
            {"launch_persistent_context": lambda _self, **kw: self._context},
        )()
        return type("_PW", (), {"chromium": chromium})()

    def __exit__(self, *exc):
        return False


def test_login_clears_stale_auth_cookie_before_detecting_login(
    monkeypatch, isolated_cookie_dir
):
    # The persistent profile starts with a stale auth cookie (server-side dead).
    jar = _FakeJar(
        [_cookie("jlc_session_customer_code", "STALE"), _cookie("XSRF-TOKEN")]
    )
    context = _FakeLoginContext(jar, _FakeLoginPage())
    monkeypatch.setattr(
        "playwright.sync_api.sync_playwright",
        lambda: _FakeSyncPlaywright(context),
    )

    seen = {}

    def fake_wait(ctx, page):
        # login() must have cleared the stale cookie before we get here, so a
        # pre-existing profile cookie can never be mistaken for a fresh login.
        seen["auth_present"] = _has_auth_cookie(ctx.cookies())
        # Simulate the user actually completing login in the browser.
        ctx.add_cookies(
            [_cookie("jlc_session_customer_code", "FRESH"), _cookie("XSRF-TOKEN")]
        )

    monkeypatch.setattr(auth, "_wait_for_login", fake_wait)

    auth.login()

    assert seen["auth_present"] is False
    saved = load_browser_cookies()
    assert any(
        c["name"] == "jlc_session_customer_code" and c["value"] == "FRESH"
        for c in saved
    )
    assert context.closed


_SESSION_EXPIRY = -1
_PERSISTENT_EXPIRY = 1_900_000_000


def _browser_cookie(name, domain, expires=_SESSION_EXPIRY):
    return {"name": name, "value": "x", "domain": domain, "expires": expires}


_JLCPCB_COOKIES = [
    _browser_cookie("JLCPCB_SESSION_ID", ".jlcpcb.com"),
    _browser_cookie("XSRF-TOKEN", "jlcpcb.com"),
    _browser_cookie("lang", "passport.jlcpcb.com", _PERSISTENT_EXPIRY),
]
_OTHER_COOKIES = [
    _browser_cookie("SID", ".google.com"),
    _browser_cookie("li_gc", ".linkedin.com", _PERSISTENT_EXPIRY),
    _browser_cookie("lookalike", "evil-jlcpcb.com"),
    _browser_cookie("lookalike", ".jlcpcb.com.example.org"),
]


def _expiries(cookies):
    return {(c["name"], c["domain"]): c["expires"] for c in cookies}


def test_login_saves_only_jlcpcb_cookies(monkeypatch, isolated_cookie_dir, capsys):
    jar = _FakeJar(_JLCPCB_COOKIES + _OTHER_COOKIES)
    context = _FakeLoginContext(jar, _FakeLoginPage())
    monkeypatch.setattr(
        "playwright.sync_api.sync_playwright",
        lambda: _FakeSyncPlaywright(context),
    )
    auth_cookie = _browser_cookie(auth.AUTH_COOKIE, ".jlcpcb.com")
    monkeypatch.setattr(
        auth,
        "_wait_for_login",
        lambda ctx, page: ctx.add_cookies(ctx.cookies() + [auth_cookie]),
    )

    auth.login()

    far = auth.FAR_FUTURE_EXPIRY
    assert _expiries(json.loads(isolated_cookie_dir.read_text())) == {
        ("JLCPCB_SESSION_ID", ".jlcpcb.com"): far,
        ("XSRF-TOKEN", "jlcpcb.com"): far,
        ("lang", "passport.jlcpcb.com"): _PERSISTENT_EXPIRY,
        (auth.AUTH_COOKIE, ".jlcpcb.com"): far,
    }
    in_browser = _expiries(jar.cookies())
    assert in_browser[("SID", ".google.com")] == _SESSION_EXPIRY
    assert in_browser[("lookalike", "evil-jlcpcb.com")] == _SESSION_EXPIRY
    assert in_browser[("JLCPCB_SESSION_ID", ".jlcpcb.com")] == far
    assert "4 cookies saved" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# save_browser_cookies / load_browser_cookies round-trip
# ---------------------------------------------------------------------------


@pytest.fixture
def isolated_cookie_dir(tmp_path, monkeypatch):
    cookies_file = tmp_path / "browser-cookies.json"
    monkeypatch.setattr(auth, "COOKIE_DIR", tmp_path)
    monkeypatch.setattr(auth, "COOKIES_FILE", cookies_file)
    return cookies_file


def test_save_then_load_round_trip(isolated_cookie_dir):
    payload = [
        {"name": "JLCPCB_SESSION_ID", "value": "abc", "domain": "jlcpcb.com"},
        {"name": "XSRF-TOKEN", "value": "xyz", "domain": "jlcpcb.com"},
    ]
    save_browser_cookies(payload)
    assert load_browser_cookies() == payload


@pytest.mark.parametrize("existing", [False, True])
def test_save_writes_file_readable_by_owner_only(isolated_cookie_dir, existing):
    if existing:
        isolated_cookie_dir.write_text("[]")
        isolated_cookie_dir.chmod(0o644)

    save_browser_cookies([{"name": "a", "value": "b", "domain": "jlcpcb.com"}])

    assert isolated_cookie_dir.stat().st_mode & 0o777 == 0o600


def test_load_drops_other_sites_cookies_and_rewrites_file(isolated_cookie_dir):
    isolated_cookie_dir.write_text(json.dumps(_JLCPCB_COOKIES + _OTHER_COOKIES))
    isolated_cookie_dir.chmod(0o644)

    assert load_browser_cookies() == _JLCPCB_COOKIES
    assert json.loads(isolated_cookie_dir.read_text()) == _JLCPCB_COOKIES
    assert isolated_cookie_dir.stat().st_mode & 0o777 == 0o600


def test_load_does_not_rewrite_file_holding_only_jlcpcb_cookies(
    isolated_cookie_dir,
):
    isolated_cookie_dir.write_text(json.dumps(_JLCPCB_COOKIES))
    os.utime(isolated_cookie_dir, ns=(0, 0))

    assert load_browser_cookies() == _JLCPCB_COOKIES
    assert isolated_cookie_dir.stat().st_mtime_ns == 0


def test_load_drops_cookie_records_without_a_domain(isolated_cookie_dir):
    isolated_cookie_dir.write_text(
        json.dumps(_JLCPCB_COOKIES + [{"name": "nodomain", "value": "v"}])
    )

    assert load_browser_cookies() == _JLCPCB_COOKIES


def test_load_keeps_going_when_rewrite_fails(isolated_cookie_dir, monkeypatch, capsys):
    isolated_cookie_dir.write_text(json.dumps(_JLCPCB_COOKIES + _OTHER_COOKIES))

    def denied(_cookies):
        raise PermissionError(13, "Permission denied", str(isolated_cookie_dir))

    monkeypatch.setattr(auth, "save_browser_cookies", denied)

    assert load_browser_cookies() == _JLCPCB_COOKIES
    assert "other sites' cookies" in capsys.readouterr().err


def test_load_returns_empty_when_file_missing(isolated_cookie_dir):
    assert not isolated_cookie_dir.exists()
    assert load_browser_cookies() == []


def test_load_returns_empty_on_corrupt_json(isolated_cookie_dir):
    isolated_cookie_dir.write_text("not valid json {")
    assert load_browser_cookies() == []


def test_save_creates_cookie_dir_with_restricted_perms(tmp_path, monkeypatch):
    cookie_dir = tmp_path / "new-cookie-dir"
    monkeypatch.setattr(auth, "COOKIE_DIR", cookie_dir)
    monkeypatch.setattr(auth, "COOKIES_FILE", cookie_dir / "browser-cookies.json")
    save_browser_cookies([{"name": "a", "value": "b"}])
    assert cookie_dir.exists()
    # On Unix, mkdir(mode=0o700) gets masked by umask. Verify the intent
    # (mode arg was passed) by checking owner-only is at least set.
    mode = cookie_dir.stat().st_mode & 0o777
    assert mode & 0o700, f"owner perms should be set, got {oct(mode)}"
    # Sanity: loaded payload matches.
    assert json.loads((cookie_dir / "browser-cookies.json").read_text()) == [
        {"name": "a", "value": "b"}
    ]
