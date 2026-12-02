"""Tests for harbor.server — routing, JSON body parsing, auth, and pull-all worker."""

import errno
import http.server
import io
import json
import os
import queue
import socket
import sys
import threading
import time
import urllib.request
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.parse import quote

import pytest
import pytest as _pytest

from harbor import config as config_mod
from harbor import server
from harbor.state import HarborApp

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


class _FakeServer:
    """Stand-in for ThreadingHTTPServer to satisfy Handler construction."""

    server_address = ("127.0.0.1", 0)


def _make_handler(method, path, body=b"", headers=None):
    """Construct a Handler with a fake socket so we can call do_* directly.

    We bypass BaseHTTPRequestHandler.__init__ because it requires a real
    socket; we only populate the attributes the route handlers actually read.
    """
    h = server.Handler.__new__(server.Handler)
    h.rfile = io.BytesIO(body)
    h.wfile = io.BytesIO()
    merged = dict(headers or {})
    if (
        body
        and "Content-Length" not in merged
        and "content-length" not in {k.lower() for k in merged}
    ):
        # _read_json_body() reads Content-Length to size the body read; without
        # it, every POST looks like an empty body.
        merged["Content-Length"] = str(len(body))
    h.headers = merged
    h.command = method
    h.path = path
    h.request_version = "HTTP/1.1"
    h.raw_requestline = f"{method} {path} HTTP/1.1\r\n".encode()
    # log_request (called by send_response) reads self.requestline in 3.14.
    h.requestline = f"{method} {path} HTTP/1.1"
    h.client_address = ("127.0.0.1", 12345)
    h.server = _FakeServer()
    return h


def _read_response(handler):
    """Parse the wfile buffer and return (status, body_dict_or_None)."""
    raw = handler.wfile.getvalue()
    if not raw:
        return None, None
    head, _, body = raw.partition(b"\r\n\r\n")
    status_line = head.split(b"\r\n", 1)[0].decode("latin1")
    parts = status_line.split(" ", 2)
    try:
        status = int(parts[1])
    except (IndexError, ValueError):
        # send_error(404) writes an HTML body that isn't JSON
        return 500, None
    if not body:
        return status, None
    try:
        return status, json.loads(body)
    except json.JSONDecodeError:
        return status, None


@pytest.fixture(autouse=True)
def _fresh_app_state():
    """Replace ``server.app_state`` with a clean :class:`HarborApp` per test.

    Every bit of mutable state (repos, roots, auth token, session secret, jobs,
    login throttling) lives on the single app object, so replacing it wholesale
    resets everything — no snapshot/restore dance.  Auth is disabled by default
    so individual tests don't have to supply tokens.
    """
    server.app_state = HarborApp()
    yield


# ---------------------------------------------------------------------------
# do_POST 400 on bad JSON  (Group A wiring check)
# ---------------------------------------------------------------------------


def test_post_bad_json_returns_400(tmp_path):
    server.app_state.config_path = str(tmp_path / "config.toml")
    h = _make_handler("POST", "/api/rescan", body=b"{not json")
    h.do_POST()
    status, body = _read_response(h)
    assert status == 400
    assert body["ok"] is False
    assert "invalid" in body["error"].lower()


def test_post_oversized_body_returns_413(tmp_path):
    """A body larger than MAX_BODY_BYTES is rejected before being read into memory."""
    server.app_state.config_path = str(tmp_path / "config.toml")
    server.app_state.repos = {}
    # Small bytes, but advertise an oversized Content-Length (as a malicious or
    # runaway client would) — do_POST must bail with 413 before reading body.
    h = _make_handler(
        "POST",
        "/api/rescan",
        body=b"{}",
        headers={"Content-Length": str(server.MAX_BODY_BYTES * 2)},
    )
    h.do_POST()
    status, body = _read_response(h)
    assert status == 413
    assert "large" in body["error"]


def test_is_loopback_host():
    from harbor.server import _is_loopback_host

    assert _is_loopback_host("127.0.0.1:8765")
    assert _is_loopback_host("localhost")
    assert _is_loopback_host("[::1]:8765")
    assert not _is_loopback_host("evil.example:8765")
    assert not _is_loopback_host("192.168.1.5:8765")


def test_mutating_request_rejects_non_loopback_host(tmp_path):
    """A DNS-rebinding style POST (attacker Host + matching Origin) is blocked."""
    server.app_state.config_path = str(tmp_path / "config.toml")
    server.app_state.repos = {}

    headers = {"Origin": "http://evil.example:8765", "Host": "evil.example:8765"}
    h = _make_handler(
        "POST", "/api/repo/x/action", body=b'{"action":"pull"}', headers=headers
    )
    h.do_POST()
    status, body = _read_response(h)
    assert status == 403
    assert "loopback" in body["error"].lower()


# ---------------------------------------------------------------------------
# do_POST /api/rescan kicks a background scan and returns immediately
# ---------------------------------------------------------------------------


def test_post_rescan_returns_shape(tmp_path):
    config_path = str(tmp_path / "config.toml")
    server.app_state.config_path = config_path
    server.app_state.repos = {}
    app = server.app_state

    h = _make_handler("POST", "/api/rescan", body=b"{}")
    h.do_POST()
    status, body = _read_response(h)
    assert status == 200
    assert body["ok"] is True
    # A fresh rescan starts immediately — nothing was queued behind a worker.
    assert body["pending"] is False
    # scan_seq is this request's position in the rescan sequence; the epoch
    # identifies the server process so a restarted server is detectable.
    assert isinstance(body["scan_seq"], int)
    assert body["scan_seq"] >= 1
    assert body["epoch"] == app.epoch


# ---------------------------------------------------------------------------
# do_POST /api/roots 409 on duplicate path
# ---------------------------------------------------------------------------


def test_post_roots_duplicate_returns_409(tmp_path):
    config_path = tmp_path / "config.toml"
    config_mod.save_config(
        str(config_path), {"roots": [{"path": str(tmp_path), "label": "X"}]}
    )
    server.app_state.config_path = str(config_path)
    # Memory is the source of truth — seed it so the duplicate check hits.
    server.app_state.roots = [(str(tmp_path), "X")]

    payload = json.dumps({"path": str(tmp_path), "label": "Y"}).encode()
    h = _make_handler("POST", "/api/roots", body=payload)
    h.do_POST()
    status, body = _read_response(h)
    assert status == 409
    assert body["ok"] is False
    assert "exists" in body["error"].lower()


def test_post_roots_adds_new_path(tmp_path):
    """A new path is added to config and in-memory state."""
    config_path = tmp_path / "config.toml"
    config_mod.save_config(str(config_path), {"roots": []})
    server.app_state.config_path = str(config_path)
    server.app_state.roots = []
    new_path = str(tmp_path / "newdir")
    os.makedirs(new_path)

    payload = json.dumps({"path": new_path, "label": "NewDir"}).encode()
    h = _make_handler("POST", "/api/roots", body=payload)
    h.do_POST()
    status, body = _read_response(h)
    assert status == 200
    assert body["ok"] is True
    assert body["path"] == new_path
    assert body["label"] == "NewDir"
    # Adding a root kicks a rescan; the response carries the sequence number to
    # wait for and the epoch of this server process.
    assert body["scan_seq"] >= 1
    assert body["epoch"] == server.app_state.epoch
    # Verify in-memory roots were updated
    assert any(p == new_path for p, _ in server.app_state.roots)
    # Verify config file was written
    cfg = config_mod.load_config(str(config_path))
    assert any(r["path"] == new_path for r in cfg["roots"])


# ---------------------------------------------------------------------------
# do_DELETE /api/roots/<path> removes by path  (B-3)
# ---------------------------------------------------------------------------


def test_delete_root_by_path(tmp_path):
    a = tmp_path / "a"
    b = tmp_path / "b"
    config_mod.save_config(
        str(tmp_path / "config.toml"),
        {
            "roots": [
                {"path": str(a), "label": "Alpha"},
                {"path": str(b), "label": "Beta"},
            ]
        },
    )
    server.app_state.config_path = str(tmp_path / "config.toml")
    server.app_state.roots = [(str(a), "Alpha"), (str(b), "Beta")]

    h = _make_handler("DELETE", f"/api/roots/{a}", body=b"")
    h.do_DELETE()
    status, body = _read_response(h)
    assert status == 200
    assert body["ok"] is True
    assert body["path"] == str(a)
    # Deleting a root also kicks a rescan; report its sequence/epoch.
    assert body["scan_seq"] >= 1
    assert body["epoch"] == server.app_state.epoch

    # Memory should now have only one root
    assert len(server.app_state.roots) == 1
    assert server.app_state.roots[0][0] == str(b)
    # Config should also have only one root
    config = config_mod.load_config(str(tmp_path / "config.toml"))
    assert len(config["roots"]) == 1
    assert config["roots"][0]["path"] == str(b)


def test_delete_root_by_path_handles_duplicate_labels(tmp_path):
    """Two roots with the same label must be distinguished by path."""
    a = tmp_path / "a"
    b = tmp_path / "b"
    config_mod.save_config(
        str(tmp_path / "config.toml"),
        {
            "roots": [
                {"path": str(a), "label": "SameLabel"},
                {"path": str(b), "label": "SameLabel"},
            ]
        },
    )
    server.app_state.config_path = str(tmp_path / "config.toml")
    server.app_state.roots = [(str(a), "SameLabel"), (str(b), "SameLabel")]

    # Delete only the first — second must remain even with the same label
    h = _make_handler("DELETE", f"/api/roots/{a}", body=b"")
    h.do_DELETE()
    assert len(server.app_state.roots) == 1
    assert server.app_state.roots[0][0] == str(b)
    config = config_mod.load_config(str(tmp_path / "config.toml"))
    assert len(config["roots"]) == 1
    assert config["roots"][0]["path"] == str(b)


def test_delete_root_missing_returns_404(tmp_path):
    config_path = tmp_path / "config.toml"
    config_mod.save_config(str(config_path), {"roots": []})
    server.app_state.config_path = str(config_path)
    server.app_state.roots = []

    h = _make_handler("DELETE", f"/api/roots/{tmp_path}/nope", body=b"")
    h.do_DELETE()
    status, body = _read_response(h)
    assert status == 404
    assert body["ok"] is False


# ---------------------------------------------------------------------------
# Origin/Referer cross-origin POST returns 403  (C-3)
# ---------------------------------------------------------------------------


def test_action_cross_origin_returns_403(tmp_path):
    """A POST with a foreign Origin is rejected before any git op runs."""
    server.app_state.config_path = str(tmp_path / "config.toml")
    server.app_state.repos = {}

    headers = {"Origin": "https://evil.example", "Host": "127.0.0.1:8765"}
    h = _make_handler(
        "POST", "/api/repo/some-path/action", body=b'{"action":"pull"}', headers=headers
    )
    h.do_POST()
    status, body = _read_response(h)
    assert status == 403
    assert body["ok"] is False
    assert "cross-origin" in body["error"].lower()


def test_action_no_origin_allows_through(tmp_path):
    """A POST without Origin or Referer is allowed (same-origin or curl)."""
    server.app_state.config_path = str(tmp_path / "config.toml")
    server.app_state.repos = {}  # unknown path → 404, not 403

    h = _make_handler("POST", "/api/repo/missing/action", body=b'{"action":"pull"}')
    h.do_POST()
    status, _ = _read_response(h)
    # We just want to confirm the origin check did NOT intercept.
    assert status == 404


def test_action_same_origin_allows_through(tmp_path):
    """A POST whose Origin matches Host is allowed."""
    server.app_state.config_path = str(tmp_path / "config.toml")
    server.app_state.repos = {}  # unknown path → 404, not 403

    headers = {"Origin": "http://127.0.0.1:8765", "Host": "127.0.0.1:8765"}
    h = _make_handler(
        "POST", "/api/repo/missing/action", body=b'{"action":"pull"}', headers=headers
    )
    h.do_POST()
    status, _ = _read_response(h)
    assert status == 404


# ---------------------------------------------------------------------------
# T-010 — origin check centralized in _dispatch: all mutating routes protected
# ---------------------------------------------------------------------------


@_pytest.mark.parametrize(
    "method,path,body",
    [
        ("POST", "/api/repo/x/action", b'{"action":"pull"}'),
        ("POST", "/api/pull-all", b"{}"),
        ("POST", "/api/rescan", b"{}"),
        ("POST", "/api/roots", b'{"path":"/tmp"}'),
        ("DELETE", "/api/roots/%2Ftmp", b""),
    ],
)
def test_mutating_routes_reject_cross_origin(tmp_path, method, path, body):
    """Every POST/DELETE route rejects cross-origin requests — not just one."""
    server.app_state.config_path = str(tmp_path / "config.toml")
    server.app_state.repos = {}

    headers = {"Origin": "https://evil.example", "Host": "127.0.0.1:8765"}
    h = _make_handler(method, path, body=body, headers=headers)
    if method == "POST":
        h.do_POST()
    else:
        h.do_DELETE()
    status, body = _read_response(h)
    assert status == 403
    assert "cross-origin" in body["error"].lower()


def test_get_requests_skip_origin_check(tmp_path):
    """GET requests are not subject to origin validation (read-only)."""
    server.app_state.config_path = str(tmp_path / "config.toml")
    server.app_state.repos = {}
    headers = {"Origin": "https://evil.example", "Host": "127.0.0.1:8765"}
    h = _make_handler("GET", "/api/repos", body=b"", headers=headers)
    h.do_GET()
    status, body = _read_response(h)
    # Should succeed (200), not be blocked by origin
    assert status == 200
    assert isinstance(body, list)


# ---------------------------------------------------------------------------
# T-011 — local session-cookie authentication
#
# The launch token AUTH_TOKEN is only exchanged for a signed session cookie on
# ``/`` (or ``/login``).  API/SSE requests must present that cookie; the launch
# token itself is never accepted.
# ---------------------------------------------------------------------------


def _enable_auth():
    """Turn on session auth and return a fresh valid cookie for 127.0.0.1:8765."""
    server.app_state.auth_token = "launch-123"
    server.app_state.session_secret = b"test-secret-16-bytes!!"
    return server._new_session_cookie("127.0.0.1:8765")


def _cookie_headers(cookie_value, host="127.0.0.1:8765"):
    return {"Cookie": f"{server.SESSION_COOKIE}={cookie_value}", "Host": host}


def test_api_without_cookie_returns_403_when_auth_enabled(tmp_path):
    """API calls without a valid session cookie get 403."""
    _enable_auth()
    server.app_state.config_path = str(tmp_path / "config.toml")
    server.app_state.repos = {}

    h = _make_handler("GET", "/api/repos", body=b"")
    h.do_GET()
    status, body = _read_response(h)
    assert status == 403
    assert body["ok"] is False
    assert "session" in body["error"].lower()


def test_api_with_valid_cookie_returns_200(tmp_path):
    """API calls with a valid signed session cookie proceed."""
    cookie = _enable_auth()
    server.app_state.config_path = str(tmp_path / "config.toml")
    server.app_state.repos = {}

    h = _make_handler("GET", "/api/repos", body=b"", headers=_cookie_headers(cookie))
    h.do_GET()
    status, body = _read_response(h)
    assert status == 200
    assert isinstance(body, list)


def test_api_with_tampered_cookie_returns_403(tmp_path):
    """A cookie whose signature no longer matches is rejected."""
    cookie = _enable_auth()
    server.app_state.config_path = str(tmp_path / "config.toml")
    server.app_state.repos = {}
    last = "0" if cookie[-1] != "0" else "1"
    tampered = cookie[:-1] + last

    h = _make_handler("GET", "/api/repos", body=b"", headers=_cookie_headers(tampered))
    h.do_GET()
    status, _ = _read_response(h)
    assert status == 403


def test_api_with_cookie_for_other_port_returns_403(tmp_path):
    """A cookie bound to a different port must not authenticate here."""
    _enable_auth()
    server.app_state.config_path = str(tmp_path / "config.toml")
    server.app_state.repos = {}
    other = server._new_session_cookie("127.0.0.1:9999")

    h = _make_handler("GET", "/api/repos", body=b"", headers=_cookie_headers(other))
    h.do_GET()
    status, _ = _read_response(h)
    assert status == 403


def test_launch_token_never_accepted_by_api(tmp_path):
    """The launch token in the URL is NOT a valid API credential."""
    _enable_auth()
    server.app_state.config_path = str(tmp_path / "config.toml")
    server.app_state.repos = {}

    h = _make_handler("GET", "/api/repos?token=launch-123", body=b"")
    h.do_GET()
    status, _ = _read_response(h)
    assert status == 403


def test_static_and_root_exempt_from_auth(tmp_path):
    """Static assets, the root page, and favicon don't require auth."""
    _enable_auth()
    # Root page
    h = _make_handler("GET", "/", body=b"")
    h.do_GET()
    status, _ = _read_response(h)
    # Should not be 403 (may be 200 or 500 depending on whether index.html exists)
    assert status != 403
    # Static file
    h2 = _make_handler("GET", "/static/foo.js", body=b"")
    h2.do_GET()
    status2, _ = _read_response(h2)
    assert status2 != 403
    # favicon
    h3 = _make_handler("GET", "/favicon.ico", body=b"")
    h3.do_GET()
    status3, _ = _read_response(h3)
    assert status3 != 403


def test_root_redeems_launch_token_for_cookie_and_redirects(tmp_path):
    """``/?token=<launch>`` issues a signed cookie and 302-redirects to clean ``/``."""
    _enable_auth()
    h = _make_handler(
        "GET", "/?token=launch-123", body=b"", headers={"Host": "127.0.0.1:8765"}
    )
    h.do_GET()
    status_line, set_cookie = _read_response_head(h)
    assert "302" in status_line
    lines = set_cookie.lower()
    assert "location: /" in lines
    assert "set-cookie: harbor_session=" in lines
    assert "httponly" in lines
    assert "samesite=strict" in lines
    assert "path=/" in lines


def test_root_with_launch_token_for_other_host_redirects_elsewhere(tmp_path):
    """A wrong launch token does NOT issue a cookie (serves the page instead)."""
    _enable_auth()
    h = _make_handler("GET", "/?token=wrong", body=b"")
    h.do_GET()
    status, _ = _read_response(h)
    raw = h.wfile.getvalue()
    head = raw.split(b"\r\n\r\n", 1)[0].decode("latin1").lower()
    assert "set-cookie: harbor_session=" not in head
    assert status != 403  # root still serves the page


def test_post_login_issues_cookie(tmp_path):
    """POST /login with a valid launch token issues a cookie and redirects to ``/``."""
    _enable_auth()
    h = _make_handler(
        "POST",
        "/login",
        body=json.dumps({"token": "launch-123"}).encode(),
        headers={"Host": "127.0.0.1:8765", "Content-Type": "application/json"},
    )
    h.do_POST()
    status, body = _read_response(h)
    assert status == 200
    assert body["ok"] is True
    assert body["redirect"] == "/"
    set_cookie = h.wfile.getvalue().split(b"\r\n\r\n", 1)[0].decode("latin1").lower()
    assert "set-cookie: harbor_session=" in set_cookie


def _post_login(token, host="127.0.0.1:8765"):
    """POST /login with the given token and return (status, body)."""
    h = _make_handler(
        "POST",
        "/login",
        body=json.dumps({"token": token}).encode(),
        headers={"Host": host, "Content-Type": "application/json"},
    )
    h.do_POST()
    return _read_response(h)


def test_login_rate_limits_repeated_failures(tmp_path):
    """Too many consecutive failed /login attempts are throttled with 429."""
    _enable_auth()
    try:
        server.app_state.login_failures.clear()
        for i in range(server.LOGIN_MAX_FAILURES):
            status, _ = _post_login("wrong")
            assert status == 401, f"attempt {i + 1} should be 401, got {status}"
        # Budget exhausted → the next attempt is refused outright.
        status, body = _post_login("wrong")
        assert status == 429
        assert "too many" in body["error"].lower()
    finally:
        server.app_state.login_failures.clear()


def test_login_success_resets_attempt_counter(tmp_path):
    """A successful login clears prior failure history (no stale throttle)."""
    _enable_auth()
    try:
        server.app_state.login_failures.clear()
        status, _ = _post_login("wrong")
        assert status == 401
        status, body = _post_login("launch-123")
        assert status == 200, f"login should succeed, got {status}: {body}"
        # Counter reset → a fresh run of failures starts from zero again.
        for _ in range(server.LOGIN_MAX_FAILURES):
            assert _post_login("wrong")[0] == 401
        assert _post_login("wrong")[0] == 429
    finally:
        server.app_state.login_failures.clear()


def _read_response_head(handler):
    """Return (status_line, full_header_block) from a handler's wfile."""
    raw = handler.wfile.getvalue()
    head, _, _ = raw.partition(b"\r\n\r\n")
    return head.split(b"\r\n", 1)[0].decode("latin1"), head.decode("latin1")


def test_post_action_with_session_cookie(tmp_path):
    """POSTs authenticate via the session cookie (sent same-origin by browsers)."""
    server.app_state.auth_token = "launch-123"
    server.app_state.session_secret = b"test-secret-16-bytes!!"
    server.app_state.config_path = str(tmp_path / "config.toml")
    server.app_state.repos = {}
    cookie = server._new_session_cookie("127.0.0.1:8765")

    headers = {"Cookie": f"{server.SESSION_COOKIE}={cookie}", "Host": "127.0.0.1:8765"}
    h = _make_handler("POST", "/api/rescan", body=b"{}", headers=headers)
    h.do_POST()
    status, body = _read_response(h)
    assert status == 200
    assert body["ok"] is True


def test_no_auth_token_means_no_auth_required(tmp_path):
    """When auth is fully disabled (None), requests pass without any credential."""
    assert server.app_state.auth_token is None  # fixture default
    assert server.app_state.session_secret is None
    server.app_state.config_path = str(tmp_path / "config.toml")
    server.app_state.repos = {}

    h = _make_handler("GET", "/api/repos", body=b"")
    h.do_GET()
    status, body = _read_response(h)
    assert status == 200
    assert isinstance(body, list)


def test_sse_stream_requires_session(tmp_path):
    """SSE stream endpoint also requires a valid session cookie."""
    server.app_state.auth_token = "launch-123"
    server.app_state.session_secret = b"test-secret-16-bytes!!"
    server.app_state.jobs.clear()
    h = _make_handler("GET", "/api/stream?job=nonexistent", body=b"")
    h.do_GET()
    status, _ = _read_response(h)
    assert status == 403


# ---------------------------------------------------------------------------
# T-012 — CSP header on all response types
# ---------------------------------------------------------------------------


def _response_headers(handler):
    """Return the response status line + headers as a list of strings."""
    raw = handler.wfile.getvalue()
    head, _, _ = raw.partition(b"\r\n\r\n")
    return [line.decode("latin1") for line in head.split(b"\r\n")]


def test_index_serves_csp_header(tmp_path):
    """Root page serves HTML with a CSP header."""
    html_file = tmp_path / "index.html"
    html_file.write_text("<html></html>")
    server.app_state.html_path = str(html_file)
    h = _make_handler("GET", "/", body=b"")
    h.do_GET()
    headers = _response_headers(h)
    csp_lines = [h for h in headers if h.lower().startswith("content-security-policy:")]
    assert len(csp_lines) == 1
    assert "default-src 'self'" in csp_lines[0]


def test_static_file_serves_csp_header(tmp_path, monkeypatch):
    static_dir = tmp_path / "static"
    static_dir.mkdir()
    (static_dir / "test.js").write_text("console.log(1)")
    monkeypatch.setattr(server.app_state, "static_dir", str(static_dir))
    h = _make_handler("GET", "/static/test.js", body=b"")
    h.do_GET()
    headers = _response_headers(h)
    csp_lines = [h for h in headers if h.lower().startswith("content-security-policy:")]
    assert len(csp_lines) == 1
    assert "default-src 'self'" in csp_lines[0]


def test_json_response_serves_csp_header(tmp_path):
    server.app_state.config_path = str(tmp_path / "config.toml")
    server.app_state.repos = {}
    h = _make_handler("GET", "/api/repos", body=b"")
    h.do_GET()
    headers = _response_headers(h)
    csp_lines = [h for h in headers if h.lower().startswith("content-security-policy:")]
    assert len(csp_lines) == 1
    assert "default-src 'self'" in csp_lines[0]


# ---------------------------------------------------------------------------
# T-022 — action response includes fresh post-action status
# ---------------------------------------------------------------------------


def test_action_response_includes_fresh_status(tmp_path):
    """POST action returns the post-action status for per-card refresh."""
    # Import init_repo from test_harbor
    from tests.test_harbor import init_repo

    init_repo(tmp_path / "r")
    path = str(tmp_path / "r")
    server.app_state.repos = {path: {"name": "r", "path": path}}

    h = _make_handler("POST", f"/api/repo/{path}/action", body=b'{"action":"stash"}')
    h.do_POST()
    status, body = _read_response(h)
    assert status == 200
    assert "status" in body
    assert body["status"]["name"] == "r"
    assert body["status"]["path"] == path
    assert "dirty" in body["status"]
    assert "branch" in body["status"]


def test_action_unknown_repo_has_no_status(tmp_path):
    server.app_state.config_path = str(tmp_path / "config.toml")
    server.app_state.repos = {}
    h = _make_handler("POST", "/api/repo/nonexistent/action", body=b'{"action":"pull"}')
    h.do_POST()
    status, body = _read_response(h)
    assert status == 404
    assert "status" not in body


# ---------------------------------------------------------------------------
# start_pull_all_job worker always emits {"done": True}  (C-2)
# ---------------------------------------------------------------------------


def test_pull_all_job_emits_done_on_worker_failure():
    """A worker exception must not prevent the {"done": True} event."""
    repos = {"/r1": {"name": "r1", "path": "/r1"}}

    def boom(repo, q):
        q.put({"repo": repo["name"], "status": "running"})
        raise RuntimeError("synthetic failure")

    original = server.git_ops.pull_one
    server.git_ops.pull_one = boom
    try:
        job_id = server.start_pull_all_job(repos)
        seen = _drain_queue(job_id)
    finally:
        server.git_ops.pull_one = original

    assert any(item.get("error") for item in seen), f"no error event in {seen}"
    assert any(item.get("done") for item in seen), f"no done event in {seen}"


def test_pull_all_job_emits_done_on_clean_run():
    """A clean run also emits {"done": True}."""
    repos = {"/r1": {"name": "r1", "path": "/r1"}}

    def ok(repo, q):
        q.put({"repo": repo["name"], "status": "success", "message": "ok"})

    original = server.git_ops.pull_one
    server.git_ops.pull_one = ok
    try:
        job_id = server.start_pull_all_job(repos)
        seen = _drain_queue(job_id)
    finally:
        server.git_ops.pull_one = original

    assert any(item.get("done") for item in seen), f"no done event in {seen}"
    # The JOBS entry is owned by the SSE consumer — the worker emits the
    # "done" event, the consumer is the one that pops the entry.  We
    # verify the entry still exists; an SSE-driven test would also pop it.
    assert job_id in server.app_state.jobs


def test_pull_all_job_queue_is_bounded():
    """The pull-all SSE event queue has a finite maxsize (backpressure cap).

    A bounded queue bounds memory even with a huge root tree and no SSE
    consumer draining events; the bound is positive and finite."""
    job_id = server.start_pull_all_job({})
    try:
        q = server.app_state.jobs[job_id]["queue"]
        assert q.maxsize == server.MAX_SSE_QUEUE_EVENTS
        assert q.maxsize > 0
    finally:
        server.app_state.jobs.pop(job_id, None)


def _drain_queue(job_id, timeout=2.0):
    """Pull every event from a job's queue until done, with a timeout guard."""
    q = server.app_state.jobs[job_id]["queue"]
    seen = []
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            item = q.get(timeout=0.1)
        except queue.Empty:
            continue
        seen.append(item)
        if item.get("done"):
            break
    return seen


# ---------------------------------------------------------------------------
# Routing — greedy path regex handles URL-encoded paths with slashes  (B-2)
# ---------------------------------------------------------------------------


def test_repo_route_matches_url_encoded_path(tmp_path):
    """`/api/repo/<path with />/diff` decodes into a single path argument."""
    from urllib.parse import quote

    server.app_state.config_path = str(tmp_path / "config.toml")
    # Empty repos → get_diff returns None → handler sends 404
    server.app_state.repos = {}

    encoded = quote("/Users/x/work/api", safe="")
    h = _make_handler("GET", f"/api/repo/{encoded}/diff", body=b"")
    h.do_GET()
    status, _ = _read_response(h)
    # 404 because the repo isn't in our empty dict; but the route MUST match,
    # not fall through to the 404 from _dispatch.  The 404 we see here is
    # sent by the handler itself when get_diff returns None — the routing
    # table matched the request.
    assert status == 404


def test_delete_root_url_encoded_path(tmp_path):
    """`DELETE /api/roots/<encoded path>` decodes and matches correctly."""
    a = tmp_path / "space dir"  # contains a space
    os.makedirs(a, exist_ok=True)
    config_mod.save_config(
        str(tmp_path / "config.toml"),
        {"roots": [{"path": str(a), "label": "SpaceDir"}]},
    )
    server.app_state.config_path = str(tmp_path / "config.toml")
    server.app_state.roots = [(str(a), "SpaceDir")]

    from urllib.parse import quote

    h = _make_handler("DELETE", f"/api/roots/{quote(str(a))}", body=b"")
    h.do_DELETE()
    status, body = _read_response(h)
    assert status == 200
    assert body["ok"] is True


# ---------------------------------------------------------------------------
# CLI roots are NOT persisted to config on startup (intentional)
# ---------------------------------------------------------------------------


def test_cli_roots_not_persisted_to_config(tmp_path, monkeypatch):
    """CLI roots are temporary — they are not written to config automatically.

    Rationale: `harbor <path>` should behave like `ls <path>` — it scans
    what you give it once, and doesn't mutate persistent state.
    """
    from harbor import daemon as daemon_mod
    from harbor.__main__ import main

    work_dir = tmp_path / "work"
    work_dir.mkdir()
    config_path = tmp_path / "config.toml"

    # main()/_run_server writes PID/port/token files under the *platform*
    # state dir and registers an atexit handler that deletes them.  Without
    # redirecting those paths this test would overwrite (and, at interpreter
    # exit, delete) the developer's real ~/Library/.../harbor state — breaking
    # `harbor status`/`harbor stop` for a running instance.
    state_dir = tmp_path / "state"
    for attr, filename in (
        ("STATE_DIR", "state"),
        ("PID_FILE", "harbor.pid"),
        ("LOG_FILE", "harbor.log"),
        ("TOKEN_FILE", "harbor.token"),
        ("PORT_FILE", "harbor.port"),
        ("READY_FILE", "harbor.ready"),
        ("SESSION_SECRET_FILE", "harbor.credentials"),
    ):
        monkeypatch.setattr(daemon_mod, attr, state_dir / filename)

    # Prevent the HTTP server from blocking; main() calls serve_forever().
    class _NoopServer:
        def __init__(self, *a, **kw):
            pass

        def serve_forever(self):
            raise SystemExit(0)

        def shutdown(self):
            pass

    monkeypatch.setattr("http.server.ThreadingHTTPServer", _NoopServer)
    # Suppress browser-open side effect
    monkeypatch.setattr("harbor.__main__._try_open_browser", lambda url: None)

    # _run_server registers daemon._remove_pid via atexit.  monkeypatch undoes
    # the path redirection above when this test ends, so a real atexit handler
    # would run later against the *real* state paths and delete the developer's
    # token/port files at interpreter exit.  Stub out the registration too.
    class _NoAtexit:
        @staticmethod
        def register(fn):
            pass

    monkeypatch.setattr("harbor.__main__.atexit", _NoAtexit)

    monkeypatch.setattr(
        sys,
        "argv",
        ["harbor", "--no-browser", "--config", str(config_path), str(work_dir)],
    )

    with pytest.raises(SystemExit):
        main()

    # Config file should NOT have been created/modified just from CLI args.
    assert not config_path.is_file() or "roots" not in (
        config_mod.load_config(str(config_path)) or {}
    )


# ---------------------------------------------------------------------------
# Startup must never clobber a running instance's PID/token/port state files
# ---------------------------------------------------------------------------


def _redirect_daemon_state(monkeypatch, tmp_path):
    """Point Harbor's daemon state files at a temp dir (never the real ones)."""
    from harbor import daemon as daemon_mod

    state_dir = tmp_path / "state"
    for attr, filename in (
        ("STATE_DIR", "state"),
        ("PID_FILE", "harbor.pid"),
        ("LOG_FILE", "harbor.log"),
        ("TOKEN_FILE", "harbor.token"),
        ("PORT_FILE", "harbor.port"),
        ("READY_FILE", "harbor.ready"),
        ("SESSION_SECRET_FILE", "harbor.credentials"),
    ):
        monkeypatch.setattr(daemon_mod, attr, state_dir / filename)
    return state_dir


def test_run_server_refuses_when_harbor_already_running(monkeypatch, tmp_path, caplog):
    """Starting a second instance gives a friendly error, not a state wipe.

    PID/port/token are process-wide singletons.  A second start used to scan,
    overwrite them, fail on the busy port and then delete them via atexit —
    breaking `harbor status`/`harbor stop` for the instance that was serving.
    """
    from harbor import daemon as daemon_mod
    from harbor.__main__ import _build_parser, _run_server

    state_dir = _redirect_daemon_state(monkeypatch, tmp_path)
    monkeypatch.setattr(daemon_mod, "_read_pid", lambda: 424242)
    monkeypatch.setattr(daemon_mod, "_is_process_alive", lambda pid: True)

    created = []
    monkeypatch.setattr(
        "harbor.__main__._create_server", lambda port: created.append(port)
    )

    args = _build_parser().parse_args(
        ["serve", str(tmp_path), "--config", str(tmp_path / "config.toml")]
    )
    assert _run_server(args) == 1
    # It bailed out before scanning/binding/writing state.
    assert created == []
    assert not (state_dir / "harbor.pid").exists()

    # The advice has to be actionable: a second instance would share (and
    # overwrite) the same PID/token/port files, so suggesting another port
    # would only produce the same error again.
    assert "already running (PID 424242)" in caplog.text
    assert "harbor status" in caplog.text
    assert "harbor stop && harbor start" in caplog.text
    assert "--port" not in caplog.text
    assert "Only one instance per user" in caplog.text


def test_failed_start_leaves_running_instance_state_files_untouched(
    monkeypatch, tmp_path
):
    """A busy port must not overwrite (or atexit-delete) the serving instance's files."""
    from harbor import daemon as daemon_mod
    from harbor.__main__ import _build_parser, _run_server

    state_dir = _redirect_daemon_state(monkeypatch, tmp_path)
    state_dir.mkdir(parents=True, exist_ok=True)
    pid_file = state_dir / "harbor.pid"
    token_file = state_dir / "harbor.token"
    port_file = state_dir / "harbor.port"
    pid_file.write_text("12345")
    token_file.write_text("running-token\n")
    port_file.write_text("8765")

    # No live pid in the state dir, so the double-start guard lets us through.
    monkeypatch.setattr(daemon_mod, "_read_pid", lambda: None)

    # Force the bind to fail deterministically instead of occupying a real
    # socket: on Windows the second bind reports WSAEACCES (10013) rather than
    # WSAEADDRINUSE, and with SO_REUSEADDR it can even succeed — either way the
    # test would be flaky or hang.  _create_server's errno mapping itself is
    # covered by the port-in-use unit tests.
    def _busy_port(*args, **kwargs):
        raise OSError(errno.EADDRINUSE, "Address already in use")

    monkeypatch.setattr("harbor.__main__.http.server.ThreadingHTTPServer", _busy_port)

    registered = []

    class _NoAtexit:
        @staticmethod
        def register(fn):
            registered.append(fn)

    monkeypatch.setattr("harbor.__main__.atexit", _NoAtexit)

    args = _build_parser().parse_args(
        [
            "serve",
            str(tmp_path),
            "--config",
            str(tmp_path / "config.toml"),
            "--port",
            "8765",
            "--no-browser",
        ]
    )
    with pytest.raises(SystemExit) as exc_info:
        _run_server(args)
    assert exc_info.value.code == 1

    # The failed startup neither registered the atexit cleanup...
    assert registered == []
    # ...nor touched the serving instance's state files.
    assert pid_file.read_text() == "12345"
    assert token_file.read_text() == "running-token\n"
    assert port_file.read_text() == "8765"


def test_run_server_binds_before_scanning(monkeypatch, tmp_path):
    """Bind first so `harbor start` readiness catches a busy port immediately.

    The initial scan can take seconds on a large tree; if the bind happened
    after it, the parent's short readiness wait would report "starting" for a
    child that is already doomed by a port conflict.
    """
    from harbor import daemon as daemon_mod
    from harbor.__main__ import _build_parser, _run_server

    state_dir = _redirect_daemon_state(monkeypatch, tmp_path)
    monkeypatch.setattr(daemon_mod, "_read_pid", lambda: None)
    order: list[str] = []

    class _Server:
        def serve_forever(self):
            # Readiness must only be claimed once the process is about to
            # serve — after the scan and the token write, not at bind time.
            order.append("serve")
            assert (state_dir / "harbor.ready").is_file()
            raise SystemExit(0)

        def shutdown(self):
            pass

    monkeypatch.setattr(
        "harbor.__main__._create_server",
        lambda port: order.append("bind") or _Server(),
    )
    monkeypatch.setattr(
        "harbor.__main__.scanner_mod.scan_roots",
        lambda *a, **k: order.append("scan") or {},
    )
    monkeypatch.setattr("harbor.__main__._try_open_browser", lambda url: None)
    monkeypatch.setattr("harbor.__main__.server_mod.start_status_refresher", lambda a: None)
    monkeypatch.setattr(
        "harbor.__main__.server_mod.start_periodic_rescan", lambda *a, **k: None
    )
    monkeypatch.setattr(
        "harbor.__main__.server_mod.start_fetch_for_current", lambda a: None
    )

    class _NoAtexit:
        @staticmethod
        def register(fn):
            pass

    monkeypatch.setattr("harbor.__main__.atexit", _NoAtexit)

    args = _build_parser().parse_args(
        [
            "serve",
            str(tmp_path),
            "--config",
            str(tmp_path / "config.toml"),
            "--no-browser",
        ]
    )
    with pytest.raises(SystemExit):
        _run_server(args)

    assert order == ["bind", "scan", "serve"]
    # The port file is published at bind time, which is what readiness checks
    # used before the ready marker existed; it still backs `harbor status`'s URL.
    assert (state_dir / "harbor.port").read_text() == "8765"


def test_run_server_does_not_scan_twice_at_startup(monkeypatch, tmp_path):
    """The startup scan replaces the periodic loop's immediate first pass.

    The loop used to run a full scan right after the startup scan, walking a
    large tree twice within the first second of startup.
    """
    from harbor import daemon as daemon_mod
    from harbor.__main__ import _build_parser, _run_server

    _redirect_daemon_state(monkeypatch, tmp_path)
    monkeypatch.setattr(daemon_mod, "_read_pid", lambda: None)
    scans: list[str] = []
    calls: dict[str, object] = {}

    class _Server:
        def serve_forever(self):
            raise SystemExit(0)

        def shutdown(self):
            pass

    monkeypatch.setattr("harbor.__main__._create_server", lambda port: _Server())
    monkeypatch.setattr(
        "harbor.__main__.scanner_mod.scan_roots",
        lambda *a, **k: scans.append("scan") or {},
    )
    monkeypatch.setattr("harbor.__main__._try_open_browser", lambda url: None)
    monkeypatch.setattr("harbor.__main__.server_mod.start_status_refresher", lambda a: None)
    monkeypatch.setattr(
        "harbor.__main__.server_mod.start_periodic_rescan",
        lambda app, rescan_now=True: calls.setdefault("rescan_now", rescan_now),
    )
    monkeypatch.setattr(
        "harbor.__main__.server_mod.start_fetch_for_current",
        lambda app: calls.setdefault("fetch", True),
    )

    class _NoAtexit:
        @staticmethod
        def register(fn):
            pass

    monkeypatch.setattr("harbor.__main__.atexit", _NoAtexit)

    args = _build_parser().parse_args(
        [
            "serve",
            str(tmp_path),
            "--config",
            str(tmp_path / "config.toml"),
            "--no-browser",
        ]
    )
    with pytest.raises(SystemExit):
        _run_server(args)

    assert scans == ["scan"]
    # The scan above is the first pass, so the periodic loop must wait an
    # interval; the fetch still happens now, in the background.
    assert calls == {"rescan_now": False, "fetch": True}


# ---------------------------------------------------------------------------
# T-002 — stale job TTL sweep
# ---------------------------------------------------------------------------


def test_stale_job_swept_when_new_job_starts(monkeypatch):
    """A job older than JOB_TTL_SECONDS is removed when a new job starts."""
    server.app_state.jobs.clear()
    server.app_state.jobs["old"] = {
        "queue": queue.Queue(),
        "created": time.monotonic() - server.JOB_TTL_SECONDS - 10,
    }

    def noop_pull(repo, q):
        q.put({"done": True})

    monkeypatch.setattr(server.git_ops, "pull_one", noop_pull)
    monkeypatch.setattr(server, "ThreadPoolExecutor", _MockExecutor)

    job_id = server.start_pull_all_job({"/fake": {"name": "fake", "path": "/fake"}})
    # Old job should have been swept
    assert "old" not in server.app_state.jobs
    # New job is present
    assert job_id in server.app_state.jobs
    # Clean up
    server.app_state.jobs.pop(job_id, None)


def test_fresh_job_survives_sweep(monkeypatch):
    """A recently-created job survives the lazy sweep."""
    server.app_state.jobs.clear()
    server.app_state.jobs["fresh"] = {
        "queue": queue.Queue(),
        "created": time.monotonic() - 10,
    }

    def noop_pull(repo, q):
        q.put({"done": True})

    monkeypatch.setattr(server.git_ops, "pull_one", noop_pull)
    monkeypatch.setattr(server, "ThreadPoolExecutor", _MockExecutor)

    job_id = server.start_pull_all_job({"/fake": {"name": "fake", "path": "/fake"}})
    assert "fresh" in server.app_state.jobs
    # Clean up
    server.app_state.jobs.pop(job_id, None)
    server.app_state.jobs.pop("fresh", None)


def test_job_records_created_timestamp(monkeypatch):
    """Every new job gets a 'created' monotonic timestamp."""
    server.app_state.jobs.clear()

    def noop_pull(repo, q):
        q.put({"done": True})

    monkeypatch.setattr(server.git_ops, "pull_one", noop_pull)
    monkeypatch.setattr(server, "ThreadPoolExecutor", _MockExecutor)

    before = time.monotonic()
    job_id = server.start_pull_all_job({"/fake": {"name": "fake", "path": "/fake"}})
    after = time.monotonic()

    job = server.app_state.jobs[job_id]
    assert "created" in job
    assert before <= job["created"] <= after
    # Clean up
    server.app_state.jobs.pop(job_id, None)


class _MockExecutor:
    """Minimal ThreadPoolExecutor stand-in that runs work synchronously."""

    def __init__(self, max_workers=1):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *a):
        pass

    def submit(self, fn, *args, **kwargs):
        class _MockFuture:
            def result(self_):
                return fn(*args, **kwargs)

        return _MockFuture()


# ---------------------------------------------------------------------------
# T-050 — SSE stream integration tests (real ThreadingHTTPServer)
# ---------------------------------------------------------------------------


def _start_real_server(monkeypatch, tmp_path):
    """Start a real ThreadingHTTPServer on a random free port.

    Returns (base_url, server).  Caller must call server.shutdown() when done.
    """
    config_path = tmp_path / "config.toml"
    config_path.write_text("min_depth = 1\nmax_depth = 3\n")
    server.app_state.config_path = str(config_path)
    server.app_state.html_path = str(tmp_path / "index.html")
    (tmp_path / "index.html").write_text("<html></html>")
    server.app_state.static_dir = str(tmp_path / "static")
    (tmp_path / "static").mkdir(exist_ok=True)
    server.app_state.repos = {}

    def noop_pull(repo, q):
        q.put({"done": True})

    monkeypatch.setattr(server.git_ops, "pull_one", noop_pull)
    monkeypatch.setattr(server, "ThreadPoolExecutor", _MockExecutor)

    srv = http.server.ThreadingHTTPServer(("127.0.0.1", 0), server.Handler)
    port = srv.server_address[1]

    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()

    return f"http://127.0.0.1:{port}", srv


def _read_sse_events(base_url, job_id, max_events=100, timeout=3):
    """Read SSE events from /api/stream?job=... until 'done' or timeout.

    Uses a raw socket instead of urllib because HTTP/1.0 SSE responses have
    no Content-Length and urllib waits for EOF before returning any data.
    """
    from urllib.parse import urlparse

    parsed = urlparse(base_url)
    host = parsed.hostname
    port = parsed.port
    path = f"/api/stream?job={job_id}"

    events = []
    sock = socket.socket()
    sock.settimeout(timeout)
    try:
        sock.connect((host, port))
        sock.sendall(
            f"GET {path} HTTP/1.1\r\nHost: {host}:{port}\r\nConnection: close\r\n\r\n".encode()
        )
        # Read until end of headers
        header_buf = b""
        while b"\r\n\r\n" not in header_buf:
            chunk = sock.recv(1024)
            if not chunk:
                return events
            header_buf += chunk
        header_end = header_buf.find(b"\r\n\r\n") + 4
        body = header_buf[header_end:]

        buf = body.decode("utf-8", errors="replace")
        while len(events) < max_events:
            while "\n\n" in buf:
                block, buf = buf.split("\n\n", 1)
                data_lines = [
                    ln[6:] for ln in block.split("\n") if ln.startswith("data: ")
                ]
                if data_lines:
                    payload = "\n".join(data_lines)
                    events.append(json.loads(payload))
                    if events[-1].get("done"):
                        return events
            try:
                chunk = sock.recv(1024)
            except TimeoutError:
                break
            if not chunk:
                break
            buf += chunk.decode("utf-8", errors="replace")
    except OSError:
        pass
    finally:
        sock.close()
    return events


def test_sse_stream_emits_done_and_job_is_cleaned_up(monkeypatch, tmp_path):
    """Normal path: 'done' event arrives, JOBS entry is removed."""
    server.app_state.jobs.clear()
    base_url, srv = _start_real_server(monkeypatch, tmp_path)
    try:
        req = urllib.request.Request(
            f"{base_url}/api/pull-all",
            data=b"{}",
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=3) as resp:
            body = json.loads(resp.read())
        job_id = body["job_id"]
        assert job_id in server.app_state.jobs

        events = _read_sse_events(base_url, job_id, timeout=3)
        assert len(events) >= 1
        assert events[-1].get("done") is True

        # Job cleanup happens in the handler thread after writing the done
        # event — wait briefly for it to be removed (avoids flaky races).
        deadline = time.time() + 2
        while job_id in server.app_state.jobs and time.time() < deadline:
            time.sleep(0.01)
        assert job_id not in server.app_state.jobs
    finally:
        srv.shutdown()


def test_sse_stream_404_for_unknown_job(monkeypatch, tmp_path):
    """Requesting a stream for a non-existent job returns 404."""
    base_url, srv = _start_real_server(monkeypatch, tmp_path)
    try:
        with pytest.raises(HTTPError) as exc_info:
            urllib.request.urlopen(f"{base_url}/api/stream?job=nonexistent", timeout=3)
        assert exc_info.value.code == 404
    finally:
        srv.shutdown()


def test_sse_client_disconnect_leaves_job_for_sweep(monkeypatch, tmp_path):
    """Client disconnects before 'done' — job stays until TTL sweep cleans it."""
    server.app_state.jobs.clear()
    base_url, srv = _start_real_server(monkeypatch, tmp_path)
    try:
        slow_q = queue.Queue()
        slow_job_id = "slow-test-job"
        with server.app_state.jobs_lock:
            server.app_state.jobs[slow_job_id] = {
                "queue": slow_q,
                "created": time.monotonic(),
            }

        slow_q.put({"repo": "test", "status": "running"})
        # Connect via raw socket, read one event, then close abruptly
        from urllib.parse import urlparse

        parsed = urlparse(base_url)
        sock = socket.socket()
        sock.settimeout(2)
        sock.connect((parsed.hostname, parsed.port))
        sock.sendall(
            f"GET /api/stream?job={slow_job_id} HTTP/1.1\r\n"
            f"Host: {parsed.hostname}:{parsed.port}\r\n\r\n".encode()
        )
        # Read until we get the first event
        data = b""
        while b"\n\n" not in data:
            chunk = sock.recv(1024)
            if not chunk:
                break
            data += chunk
        sock.close()

        # Give the server thread a moment to notice the disconnect
        time.sleep(0.2)
        assert slow_job_id in server.app_state.jobs

        # Simulate TTL expiry — sweep should clean it
        with server.app_state.jobs_lock:
            server.app_state.jobs[slow_job_id]["created"] = (
                time.monotonic() - server.JOB_TTL_SECONDS - 100
            )
        server._sweep_stale_jobs()
        assert slow_job_id not in server.app_state.jobs
    finally:
        srv.shutdown()


# ---------------------------------------------------------------------------
# Perf#1 — cached status snapshot (background refresh)
# ---------------------------------------------------------------------------


def test_get_repos_serves_cached_snapshot():
    """With a snapshot present, /api/repos serves it without recomputing."""
    server.app_state.repos = {"fake": {"name": "fake", "path": "fake"}}
    cached = [
        {
            "name": "fake",
            "path": "fake",
            "branch": "main",
            "dirty": False,
            "detached": False,
            "is_main": True,
            "ahead": None,
            "behind": None,
            "root_label": "",
        }
    ]
    server.app_state.repo_status = {"fake": cached[0]}

    with patch(
        "harbor.server.git_ops.get_repos_status",
        side_effect=AssertionError("must not recompute"),
    ) as recompute:
        h = _make_handler("GET", "/api/repos")
        h.do_GET()
        status, body = _read_response(h)
    assert status == 200
    assert body == cached
    recompute.assert_not_called()


def test_get_repos_emits_scan_protocol_headers():
    """GET /api/repos reports gen/done/epoch and is never cached."""
    app = server.app_state
    status_dict = {"name": "fake", "path": "fake", "dirty": False}
    app.repos = {"fake": {"name": "fake", "path": "fake"}}
    app.repo_status = {"fake": status_dict}
    app.scan_generation = 4
    app.scan_completed_seq = 9
    app.last_scan_error = None

    h = _make_handler("GET", "/api/repos")
    h.do_GET()
    status, body = _read_response(h)
    headers = _response_headers(h)

    assert status == 200
    assert body == [status_dict]
    assert "Cache-Control: no-store" in headers
    assert "X-Harbor-Scan-Gen: 4" in headers
    assert f"X-Harbor-Epoch: {app.epoch}" in headers
    assert "X-Harbor-Scan-Done: 9" in headers
    # A healthy scan never reports an error header.
    assert not [ln for ln in headers if ln.lower().startswith("x-harbor-scan-error:")]


def test_get_repos_falls_back_to_live_when_snapshot_empty():
    """Empty snapshot + non-empty repos → compute on demand and cache it."""
    server.app_state.repos = {"fake": {"name": "fake", "path": "fake"}}
    live = [
        {
            "name": "fake",
            "path": "fake",
            "branch": "main",
            "dirty": False,
            "detached": False,
            "is_main": True,
            "ahead": None,
            "behind": None,
            "root_label": "",
        }
    ]

    with patch("harbor.server.git_ops.get_repos_status", return_value=live) as m:
        h = _make_handler("GET", "/api/repos")
        h.do_GET()
        status, body = _read_response(h)
    assert status == 200
    assert body == live
    m.assert_called_once()
    assert server.app_state.repo_status == {"fake": live[0]}


def test_get_repos_fallback_does_not_clobber_newer_snapshot():
    """An on-demand compute that raced a rescan must not overwrite the new snapshot.

    The live computation runs outside ``state_lock``; if a rescan publishes a
    newer repo set/snapshot while it is in flight, the stale result is dropped
    and the response serves the newer state (body, gen, and done stay coherent).
    """
    app = server.app_state
    app.repos = {"old": {"name": "old", "path": "old"}}
    old_live = [{"name": "old", "path": "old", "dirty": True}]
    new_status = {"name": "new", "path": "new", "dirty": False}

    def _rebind_then_return(repos):
        # Simulate a rescan publishing a new repo set + snapshot mid-compute.
        app.repos = {"new": {"name": "new", "path": "new"}}
        app.repo_status = {"new": new_status}
        app.scan_generation = 2
        app.scan_completed_seq = 1
        return old_live

    with patch(
        "harbor.server.git_ops.get_repos_status", side_effect=_rebind_then_return
    ) as m:
        h = _make_handler("GET", "/api/repos")
        h.do_GET()
        status, body = _read_response(h)
    headers = _response_headers(h)

    assert status == 200
    m.assert_called()  # leftover workers from earlier tests may also call it
    assert body == [new_status]
    assert app.repo_status == {"new": new_status}
    assert "X-Harbor-Scan-Gen: 2" in headers
    assert "X-Harbor-Scan-Done: 1" in headers


def test_rescan_runs_in_background_and_bumps_generation(tmp_path):
    """POST /api/rescan returns immediately; the scan runs in the background.

    The worker swaps repos, pre-computes a fresh status snapshot, bumps
    scan_generation (X-Harbor-Scan-Gen) and advances scan_completed_seq to the
    request's scan_seq (X-Harbor-Scan-Done) when done.
    """
    app = server.app_state
    app.config_path = str(tmp_path / "config.toml")
    app.roots = []  # empty tree → no repos
    before = app.scan_generation

    h = _make_handler("POST", "/api/rescan", body=b"{}")
    h.do_POST()
    status, req_body = _read_response(h)
    assert status == 200
    scan_seq = req_body["scan_seq"]

    deadline = time.time() + 5
    while app.scan_generation <= before and time.time() < deadline:
        time.sleep(0.05)
    assert app.scan_generation == before + 1
    assert app.scan_completed_seq >= scan_seq
    assert app.last_scan_error is None
    assert app.repos == {}
    assert app.repo_status == {}

    # /api/repos reports the completed-scan generation and sequence in headers.
    h = _make_handler("GET", "/api/repos")
    h.do_GET()
    raw = h.wfile.getvalue()
    head = raw.partition(b"\r\n\r\n")[0].decode("latin1")
    assert f"X-Harbor-Scan-Gen: {before + 1}" in head
    assert f"X-Harbor-Scan-Done: {app.scan_completed_seq}" in head


def test_rescan_failure_does_not_bump_generation_and_reports_error(
    tmp_path, monkeypatch
):
    """A failing rescan advances scan_completed_seq but not scan_generation.

    The frontend must be able to tell a failure apart from a pending scan: the
    error is surfaced via X-Harbor-Scan-Error, the previous repos/snapshot are
    left untouched, and a later successful scan clears the error.
    """
    app = server.app_state
    app.config_path = str(tmp_path / "config.toml")
    app.roots = []
    repo = {"name": "fake", "path": "fake"}
    status_dict = {"name": "fake", "path": "fake", "dirty": True}
    app.repos = {"fake": repo}
    app.repo_status = {"fake": status_dict}

    def _boom(*args, **kwargs):
        raise RuntimeError("scan exploded")

    monkeypatch.setattr(server.scanner_mod, "scan_roots", _boom)
    h = _make_handler("POST", "/api/rescan", body=b"{}")
    h.do_POST()
    status, body = _read_response(h)
    assert status == 200
    scan_seq = body["scan_seq"]

    deadline = time.time() + 5
    while app.scan_completed_seq < scan_seq and time.time() < deadline:
        time.sleep(0.01)
    assert app.scan_completed_seq >= scan_seq
    assert app.scan_generation == 0
    assert app.last_scan_error is not None
    assert "RuntimeError" in app.last_scan_error
    # A failed scan leaves the previous repos and snapshot untouched.
    assert app.repos == {"fake": repo}
    assert app.repo_status == {"fake": status_dict}

    h = _make_handler("GET", "/api/repos")
    h.do_GET()
    status, _ = _read_response(h)
    headers = _response_headers(h)
    error_lines = [
        ln for ln in headers if ln.lower().startswith("x-harbor-scan-error:")
    ]
    assert status == 200
    assert len(error_lines) == 1
    assert quote(app.last_scan_error, safe="") in error_lines[0]
    # The completion sequence advanced, so a waiting client stops polling.
    assert f"X-Harbor-Scan-Done: {app.scan_completed_seq}" in headers

    # A later successful scan clears the error and bumps the generation.
    monkeypatch.setattr(server.scanner_mod, "scan_roots", lambda *a, **k: {})
    h = _make_handler("POST", "/api/rescan", body=b"{}")
    h.do_POST()
    status, second = _read_response(h)
    assert status == 200
    deadline = time.time() + 5
    while app.scan_generation < 1 and time.time() < deadline:
        time.sleep(0.01)
    assert app.scan_generation == 1
    assert app.scan_completed_seq >= second["scan_seq"]
    assert app.last_scan_error is None

    h = _make_handler("GET", "/api/repos")
    h.do_GET()
    headers = _response_headers(h)
    assert not [ln for ln in headers if ln.lower().startswith("x-harbor-scan-error:")]


def test_request_rescan_reports_pending_when_worker_running(monkeypatch):
    """A rescan request that arrives while a worker runs is queued (pending)."""
    app = HarborApp()
    started = threading.Event()
    release = threading.Event()

    def _blocking_worker(app_: HarborApp) -> None:
        started.set()
        release.wait(5)

    monkeypatch.setattr(server, "_rescan_worker", _blocking_worker)
    try:
        seq1, pending1 = server._request_rescan(app)
        assert pending1 is False
        assert started.wait(5)
        seq2, pending2 = server._request_rescan(app)
        assert pending2 is True
        assert seq2 == seq1 + 1
    finally:
        release.set()


def test_request_rescan_rolls_back_on_thread_start_failure(monkeypatch):
    """If the worker thread cannot start, rescanning must not stay stuck True."""

    class _BoomThread:
        def __init__(self, *args, **kwargs):
            pass

        def start(self):
            raise RuntimeError("cannot start worker")

    app = HarborApp()
    monkeypatch.setattr(server.threading, "Thread", _BoomThread)
    with pytest.raises(RuntimeError):
        server._request_rescan(app)
    assert app.rescanning is False


def test_epoch_is_unique_per_app_instance():
    """Each HarborApp gets its own epoch, and its own state lock."""
    a, b = HarborApp(), HarborApp()
    assert a.epoch != b.epoch
    assert len(a.epoch) == 32
    int(a.epoch, 16)  # hex-encoded uuid4
    assert a.state_lock is not b.state_lock


def test_repo_action_updates_cached_snapshot(tmp_path):
    """After a successful action, the snapshot entry is refreshed, not stale."""
    server.app_state.config_path = str(tmp_path / "config.toml")
    server.app_state.repos = {"fake": {"name": "fake", "path": "fake"}}
    server.app_state.repo_status = {
        "fake": {"name": "fake", "path": "fake", "dirty": True}
    }
    fresh = {"name": "fake", "path": "fake", "dirty": False}
    outcome = server.git_ops.ActionOutcome(ok=True, output="ok")

    with (
        patch("harbor.server.git_ops.do_action", return_value=outcome),
        patch("harbor.server.git_ops.repo_status", return_value=fresh),
    ):
        h = _make_handler("POST", "/api/repo/fake/action", body=b'{"action":"pull"}')
        h.do_POST()
        status, body = _read_response(h)
    assert status == 200
    assert body["status"] == fresh
    assert server.app_state.repo_status["fake"] == fresh


def test_refresh_once_populates_snapshot():
    """_refresh_once computes and caches statuses for the current repo set."""
    app = HarborApp()
    app.repos = {"fake": {"name": "fake", "path": "fake"}}
    live = [{"name": "fake", "path": "fake", "dirty": False}]
    with patch("harbor.server.git_ops.get_repos_status", return_value=live):
        server._refresh_once(app)
    assert app.repo_status == {"fake": live[0]}


def test_refresh_once_preserves_snapshot_when_repos_rebound():
    """A pass that raced a rescan keeps the previous snapshot (never wipes it)."""
    app = HarborApp()
    app.repos = {"old": {"name": "old", "path": "old"}}
    old_snapshot = {"old": {"name": "old", "path": "old", "dirty": True}}
    app.repo_status = dict(old_snapshot)

    def _rebind(repos):
        app.repos = {"new": {"name": "new", "path": "new"}}
        return [{"name": "old", "path": "old", "dirty": False}]

    with patch("harbor.server.git_ops.get_repos_status", side_effect=_rebind):
        server._refresh_once(app)
    # The stale result is discarded, but the last good snapshot survives — an
    # interrupting rescan publishes its own snapshot right after.
    assert app.repo_status == old_snapshot


def test_get_repos_reports_fetch_pending_header():
    """The frontend needs to know when the background fetch is still running."""
    app = server.app_state
    app.repos = {"fake": {"name": "fake", "path": "fake"}}
    app.repo_status = {"fake": {"name": "fake", "path": "fake"}}
    for pending, expected in ((True, "1"), (False, "0")):
        app.fetch_pending = pending
        h = _make_handler("GET", "/api/repos")
        h.do_GET()
        headers = _response_headers(h)
        assert f"X-Harbor-Fetch-Pending: {expected}" in headers


def test_refresh_once_keeps_post_fetch_snapshot(monkeypatch):
    """A 30s status pass must not overwrite a snapshot published by a fetch."""
    app = HarborApp()
    app.repos = {"r1": {"name": "r1", "path": "/r1"}}
    before = {"name": "r1", "path": "/r1", "behind": 0}
    after = {"name": "r1", "path": "/r1", "behind": 3}
    app.repo_status = {"r1": dict(before)}
    app.status_generation = 0

    def _fetch_published_during_pass(repos):
        # Simulate the fetch thread publishing while this pass computes.
        app.repo_status = {"r1": dict(after)}
        app.status_generation += 1
        return [dict(before)]

    with patch(
        "harbor.server.git_ops.get_repos_status",
        side_effect=_fetch_published_during_pass,
    ):
        server._refresh_once(app)
    assert app.repo_status == {"r1": after}


def test_refresh_once_keeps_snapshot_when_status_unavailable():
    """A dead executor must not replace the last good snapshot with nothing."""
    app = HarborApp()
    app.repos = {"r1": {"name": "r1", "path": "/r1"}}
    before = {"r1": {"name": "r1", "path": "/r1", "dirty": True}}
    app.repo_status = dict(before)
    with patch("harbor.server.git_ops.get_repos_status", return_value=None):
        server._refresh_once(app)
    assert app.repo_status == before


def test_fetch_republish_keeps_snapshot_when_status_unavailable():
    """An unavailable post-fetch status must not wipe the dashboard."""
    app = HarborApp()
    repos = {"r1": {"name": "r1", "path": "/r1"}}
    before = {"r1": {"name": "r1", "path": "/r1", "dirty": True}}
    app.repos = repos
    app.scan_generation = 2
    app.repo_status = dict(before)
    app.fetch_pending = True
    app.fetching = True
    with (
        patch("harbor.server.git_ops.fetch_repos", return_value=[]),
        patch("harbor.server.git_ops.get_repos_status", return_value=None),
    ):
        server._fetch_and_republish(app, repos, 2)
    assert app.repo_status == before
    assert app.fetch_pending is False
    assert app.fetching is False


# ---------------------------------------------------------------------------
# Background fetch vs. user pull
# ---------------------------------------------------------------------------
# `git fetch` and `git pull` updating the same remote-tracking ref makes the
# pull fail with "cannot lock ref ... is at X but expected Y" (measured 40/40
# in a tight loop).  The two must never overlap.


def test_fetch_skipped_while_a_pull_is_running(monkeypatch):
    """The background fetch yields instead of racing a user's pull."""
    app = HarborApp()
    repos = {"r1": {"name": "r1", "path": "/r1"}}
    app.repos = repos
    app.scan_generation = 1
    app.repo_status = {"r1": {"name": "r1", "path": "/r1"}}
    app.fetching = True
    app.fetch_pending = True
    fetched: list[dict[str, object]] = []
    monkeypatch.setattr(
        server.git_ops, "fetch_repos", lambda r: fetched.append(dict(r)) or []
    )

    app.begin_pull()
    try:
        server._fetch_and_republish(app, repos, 1)
    finally:
        app.end_pull()

    assert fetched == []
    # The pass still releases the fetch flags, or nothing would ever fetch again.
    assert app.fetch_pending is False
    assert app.fetching is False


def test_start_fetch_marks_pending_while_holding_the_state_lock(monkeypatch):
    """Regression: "fetch pending" must be published atomically with starting.

    Otherwise an older fetch's ``finally`` can slip between the two steps,
    clear ``fetch_pending``, and leave a running fetch that /api/repos reports
    as finished — exactly the stale-until-the-next-poll behaviour this design
    removes.
    """
    app = HarborApp()
    spawned: list[object] = []
    monkeypatch.setattr(server, "_spawn_fetch", lambda a, r, g: spawned.append(a))

    depth = {"state": 0, "fetch_seen_at": []}
    real_state = app.state_lock
    real_fetch = app.fetch_lock

    class _Tracked:
        """Wraps a lock and records whether state_lock was held."""

        def __init__(self, real, name):
            self._real = real
            self._name = name

        def acquire(self, *args, **kwargs):
            if self._name == "fetch":
                depth["fetch_seen_at"].append(depth["state"] > 0)
            self._real.acquire(*args, **kwargs)
            if self._name == "state":
                depth["state"] += 1
            return True

        def release(self):
            if self._name == "state":
                depth["state"] -= 1
            self._real.release()

        def __enter__(self):
            self.acquire()
            return self

        def __exit__(self, *exc):
            self.release()

    app.state_lock = _Tracked(real_state, "state")  # type: ignore[assignment]
    app.fetch_lock = _Tracked(real_fetch, "fetch")  # type: ignore[assignment]
    try:
        server._start_fetch(app, {"r1": {"name": "r1", "path": "/r1"}}, 1)
    finally:
        app.state_lock = real_state
        app.fetch_lock = real_fetch

    assert spawned == [app]
    assert app.fetching is True
    assert app.fetch_pending is True
    assert depth["fetch_seen_at"] == [True]


def test_pull_waits_for_an_inflight_fetch():
    """A pull must not start while a fetch is updating the same refs."""
    app = HarborApp()
    assert app.try_begin_fetch() is True
    pulling = threading.Event()

    def _pull() -> None:
        app.begin_pull(timeout=5)
        pulling.set()
        app.end_pull()

    t = threading.Thread(target=_pull, daemon=True)
    t.start()
    try:
        assert pulling.wait(0.2) is False  # blocked behind the fetch
    finally:
        app.end_fetch()
    assert pulling.wait(5) is True
    t.join(5)


def test_begin_pull_does_not_block_forever_on_a_stuck_fetch():
    """A fetch overrunning its own budget must not wedge user pulls."""
    app = HarborApp()
    assert app.try_begin_fetch() is True
    started = time.monotonic()
    app.begin_pull(timeout=0.05)
    try:
        assert time.monotonic() - started < 1.0
    finally:
        app.end_pull()
        app.end_fetch()


def test_fetch_refused_while_a_pull_is_active():
    app = HarborApp()
    app.begin_pull()
    assert app.try_begin_fetch() is False
    app.end_pull()
    assert app.try_begin_fetch() is True
    app.end_fetch()


def test_pull_all_job_marks_the_pull_active(monkeypatch):
    """The pull-all worker must count as a pull for the whole batch."""
    app = server.app_state
    app.jobs.clear()
    assert app.try_begin_fetch() is True
    app.end_fetch()
    started = threading.Event()
    release = threading.Event()

    def _pull(repo, q):
        started.set()
        release.wait(5)

    monkeypatch.setattr(server.git_ops, "pull_one", _pull)
    monkeypatch.setattr(server, "_refresh_once", lambda a: None)
    server.start_pull_all_job({"fake": {"name": "fake", "path": "fake"}})
    try:
        assert started.wait(5)
        assert app.try_begin_fetch() is False
    finally:
        release.set()
    deadline = time.time() + 5
    while time.time() < deadline:
        if app.try_begin_fetch():
            app.end_fetch()
            return
        time.sleep(0.01)
    pytest.fail("pull-all job never released the pull gate")


def test_single_repo_pull_marks_the_pull_active(monkeypatch):
    """A per-card pull is a pull too: no fetch may start while it runs."""
    app = server.app_state
    app.repos = {}
    seen: dict[str, bool] = {}

    def _do_action(path, action, repos):
        seen["fetch_allowed"] = app.try_begin_fetch()
        if seen["fetch_allowed"]:
            app.end_fetch()
        return server.git_ops.ActionOutcome(ok=True, output="ok", status="ok")

    monkeypatch.setattr(server.git_ops, "do_action", _do_action)
    h = _make_handler("POST", "/api/repo/fake/action", body=b'{"action": "pull"}')
    h.do_POST()
    assert seen == {"fetch_allowed": False}


# ---------------------------------------------------------------------------
# Rescan fetches remotes so refresh sees upstream commits
# ---------------------------------------------------------------------------


def test_rescan_publishes_local_status_before_fetch(monkeypatch, tmp_path):
    """Refresh renders local status immediately; the fetch runs afterwards.

    A hanging remote used to hold the whole refresh for the fetch budget
    (20s), so the button looked stuck.  The local snapshot is now published
    first (advancing the scan protocol), then fetch + a second status pass
    update it in the background.
    """
    app = server.app_state
    app.config_path = str(tmp_path / "config.toml")
    app.roots = []
    new_repos = {"r1": {"name": "r1", "path": "/r1"}}
    local = {"name": "r1", "path": "/r1", "dirty": False, "behind": 0}
    upstream = {"name": "r1", "path": "/r1", "dirty": False, "behind": 3}
    fetch_started = threading.Event()
    release_fetch = threading.Event()

    monkeypatch.setattr(
        server.scanner_mod, "scan_roots", lambda *a, **k: dict(new_repos)
    )
    monkeypatch.setattr(
        server.git_ops,
        "get_repos_status",
        lambda repos: [upstream if fetch_started.is_set() else local],
    )

    def _blocking_fetch(repos):
        fetch_started.set()
        release_fetch.wait(5)
        return []

    monkeypatch.setattr(server.git_ops, "fetch_repos", _blocking_fetch)

    h = _make_handler("POST", "/api/rescan", body=b"{}")
    h.do_POST()
    code, body = _read_response(h)
    assert code == 200
    scan_seq = body["scan_seq"]

    # While the fetch is still blocked, the local snapshot is already served.
    deadline = time.time() + 5
    while app.scan_completed_seq < scan_seq and time.time() < deadline:
        time.sleep(0.01)
    assert app.scan_completed_seq >= scan_seq
    assert app.repo_status["/r1"] == local
    assert app.fetch_pending is True

    # After the fetch, the snapshot reflects upstream-true status.
    release_fetch.set()
    deadline = time.time() + 5
    while app.fetch_pending and time.time() < deadline:
        time.sleep(0.01)
    assert app.fetch_pending is False
    assert app.repo_status["/r1"] == upstream


def test_fetch_skipped_during_inflight_pass_catches_up_for_new_repos(
    monkeypatch, tmp_path
):
    """A rescan during a fetch publishes at once, then fetches the new set.

    Skipping the second fetch must not leave the new repo set unfetched until
    the next hourly rescan: when the in-flight pass finishes, a follow-up
    fetch runs for whatever repo set is current then.
    """
    app = server.app_state
    app.config_path = str(tmp_path / "config.toml")
    app.roots = []
    scans = iter(
        [
            {"/r1": {"name": "r1", "path": "/r1"}},
            {"/r2": {"name": "r2", "path": "/r2"}},
        ]
    )
    local = {
        "/r1": {"name": "r1", "path": "/r1", "dirty": False, "behind": 0},
        "/r2": {"name": "r2", "path": "/r2", "dirty": False, "behind": 0},
    }
    upstream = {
        "/r1": {"name": "r1", "path": "/r1", "dirty": False, "behind": 1},
        "/r2": {"name": "r2", "path": "/r2", "dirty": False, "behind": 2},
    }
    fetch_started = threading.Event()
    release_first = threading.Event()
    fetch_calls: list[list[str]] = []
    fetched: set[str] = set()

    monkeypatch.setattr(server.scanner_mod, "scan_roots", lambda *a, **k: next(scans))
    monkeypatch.setattr(
        server.git_ops,
        "get_repos_status",
        lambda repos: [(upstream if path in fetched else local)[path] for path in repos],
    )

    def _fetch(repos):
        paths = list(repos)
        fetch_calls.append(paths)
        fetched.update(paths)
        if paths == ["/r1"]:
            fetch_started.set()
            release_first.wait(5)
        return []

    monkeypatch.setattr(server.git_ops, "fetch_repos", _fetch)

    h = _make_handler("POST", "/api/rescan", body=b"{}")
    h.do_POST()
    _, first = _read_response(h)
    assert fetch_started.wait(5)
    assert app.fetch_pending is True

    # The first fetch is still blocked, but the second rescan publishes /r2.
    h = _make_handler("POST", "/api/rescan", body=b"{}")
    h.do_POST()
    _, second = _read_response(h)
    deadline = time.time() + 5
    while app.scan_completed_seq < second["scan_seq"] and time.time() < deadline:
        time.sleep(0.01)
    assert app.scan_completed_seq >= second["scan_seq"]
    assert app.scan_completed_seq >= first["scan_seq"]
    assert app.repo_status["/r2"] == local["/r2"]
    # No duplicate fetch while the first is still running.
    assert fetch_calls == [["/r1"]]
    assert app.fetch_pending is True

    # Finishing the stale pass must trigger a catch-up fetch for /r2.
    release_first.set()
    deadline = time.time() + 5
    while app.fetch_pending and time.time() < deadline:
        time.sleep(0.01)
    assert app.fetch_pending is False
    assert fetch_calls == [["/r1"], ["/r2"]]
    assert app.repo_status["/r2"] == upstream["/r2"]
    assert "/r1" not in app.repo_status


def test_periodic_rescan_once_requests_a_scan(monkeypatch):
    """The periodic tick goes through the same single-flight request path."""
    app = HarborApp()
    calls = []
    monkeypatch.setattr(
        server, "_request_rescan", lambda a: calls.append(a) or (7, False)
    )
    assert server._periodic_rescan_once(app) == (7, False)
    assert calls == [app]


def test_rescan_loop_runs_immediately_then_sleeps_interval(monkeypatch):
    """The loop kicks a scan at startup (no initial delay) and repeats."""
    app = HarborApp()
    calls = []
    sleeps = []

    class _Stop(Exception):
        pass

    def _fake_once(app_):
        calls.append(app_)
        return (1, False)

    def _fake_sleep(seconds):
        sleeps.append(seconds)
        raise _Stop(seconds)

    monkeypatch.setattr(server, "_periodic_rescan_once", _fake_once)
    monkeypatch.setattr(server.time, "sleep", _fake_sleep)
    with pytest.raises(_Stop):
        server._rescan_loop(app)
    # One immediate kick, then the configured interval (no leading sleep).
    assert calls == [app]
    assert sleeps == [server.RESCAN_INTERVAL]


def test_rescan_loop_can_skip_the_immediate_pass(monkeypatch):
    """After a startup scan the loop waits a full interval before scanning."""
    app = HarborApp()
    calls = []
    sleeps = []

    class _Wake(Exception):
        pass

    def _fake_once(app_):
        calls.append(app_)
        return (1, False)

    def _fake_sleep(seconds):
        sleeps.append(seconds)
        raise _Wake(seconds)

    monkeypatch.setattr(server, "_periodic_rescan_once", _fake_once)
    monkeypatch.setattr(server.time, "sleep", _fake_sleep)
    with pytest.raises(_Wake):
        server._rescan_loop(app, rescan_now=False)
    # It slept first, without scanning: the daemon already walked the roots.
    assert calls == []
    assert sleeps == [server.RESCAN_INTERVAL]


def test_start_fetch_for_current_fetches_the_current_snapshot(monkeypatch):
    app = HarborApp()
    app.repos = {"r1": {"name": "r1", "path": "/r1"}}
    app.scan_generation = 3
    calls = []
    monkeypatch.setattr(
        server, "_start_fetch", lambda a, r, g: calls.append((a, r, g))
    )
    server.start_fetch_for_current(app)
    assert calls == [(app, app.repos, 3)]


def test_start_fetch_for_current_skips_when_disabled_or_empty(monkeypatch):
    app = HarborApp()
    calls = []
    monkeypatch.setattr(server, "_start_fetch", lambda a, r, g: calls.append(r))
    server.start_fetch_for_current(app)  # no repos yet
    app.repos = {"r1": {"name": "r1", "path": "/r1"}}
    app.fetch_on_scan = False
    server.start_fetch_for_current(app)  # fetch = false in the config
    assert calls == []


def test_start_periodic_rescan_is_idempotent(monkeypatch):
    """Calling start twice must not spawn two periodic scanners."""
    app = HarborApp()
    started = threading.Event()
    release = threading.Event()

    def _blocking_loop(app_, rescan_now=True):
        started.set()
        release.wait(5)

    monkeypatch.setattr(server, "_rescan_loop", _blocking_loop)
    try:
        server.start_periodic_rescan(app)
        assert started.wait(5)
        first = app.rescan_thread
        assert first is not None and first.is_alive()
        server.start_periodic_rescan(app)
        assert app.rescan_thread is first
    finally:
        release.set()


def test_rescan_tolerates_fetch_failure(monkeypatch, tmp_path):
    """One unreachable remote must not fail the whole refresh."""
    app = server.app_state
    app.config_path = str(tmp_path / "config.toml")
    app.roots = []
    status = {"name": "r1", "path": "/r1", "dirty": False, "behind": 0}

    monkeypatch.setattr(
        server.scanner_mod,
        "scan_roots",
        lambda *a, **k: {"r1": {"name": "r1", "path": "/r1"}},
    )
    monkeypatch.setattr(
        server.git_ops,
        "fetch_repos",
        lambda repos: ["/r1: fatal: could not read from remote repository"],
    )
    monkeypatch.setattr(server.git_ops, "get_repos_status", lambda repos: [status])

    h = _make_handler("POST", "/api/rescan", body=b"{}")
    h.do_POST()
    code, _ = _read_response(h)
    assert code == 200

    deadline = time.time() + 5
    while (app.scan_generation < 1 or app.fetch_pending) and time.time() < deadline:
        time.sleep(0.01)
    assert app.scan_generation == 1
    assert app.fetch_pending is False
    assert app.last_scan_error is None  # a failed fetch is not a failed scan
    assert app.repo_status["/r1"] == status


def test_rescan_survives_unexpected_fetch_phase_error(monkeypatch, tmp_path):
    """Even if fetch_repos itself raises, the refresh still publishes.

    fetch_repos promises never to raise; this is the belt-and-braces guard in
    _rescan_worker that keeps that promise from becoming a refresh outage.
    """
    app = server.app_state
    app.config_path = str(tmp_path / "config.toml")
    app.roots = []
    status = {"name": "r1", "path": "/r1", "dirty": False, "behind": 0}

    monkeypatch.setattr(
        server.scanner_mod,
        "scan_roots",
        lambda *a, **k: {"r1": {"name": "r1", "path": "/r1"}},
    )

    def _boom(repos):
        raise RuntimeError("can't start new thread")

    monkeypatch.setattr(server.git_ops, "fetch_repos", _boom)
    monkeypatch.setattr(server.git_ops, "get_repos_status", lambda repos: [status])

    h = _make_handler("POST", "/api/rescan", body=b"{}")
    h.do_POST()
    code, _ = _read_response(h)
    assert code == 200

    deadline = time.time() + 5
    while (app.scan_generation < 1 or app.fetch_pending) and time.time() < deadline:
        time.sleep(0.01)
    assert app.scan_generation == 1
    assert app.fetch_pending is False
    assert app.last_scan_error is None
    assert app.repo_status["/r1"] == status


def test_rescan_fetch_can_be_disabled_via_config(monkeypatch, tmp_path):
    """`fetch = false` in the config file disables the rescan fetch phase."""
    config_path = tmp_path / "config.toml"
    config_mod.save_config(str(config_path), {"fetch": False})
    # save_config must round-trip the new key, otherwise the toggle silently
    # disappears the next time the UI saves roots.
    assert config_mod.load_config(config_path)["fetch"] is False

    app = server.app_state
    app.config_path = str(config_path)
    app.roots = []
    app.fetch_on_scan = True

    def _must_not_fetch(repos):
        raise AssertionError("fetch_repos called despite fetch = false")

    status = {"name": "r1", "path": "/r1", "dirty": False, "behind": 0}
    monkeypatch.setattr(
        server.scanner_mod,
        "scan_roots",
        lambda *a, **k: {"r1": {"name": "r1", "path": "/r1"}},
    )
    monkeypatch.setattr(server.git_ops, "fetch_repos", _must_not_fetch)
    monkeypatch.setattr(server.git_ops, "get_repos_status", lambda repos: [status])

    h = _make_handler("POST", "/api/rescan", body=b"{}")
    h.do_POST()
    code, _ = _read_response(h)
    assert code == 200

    deadline = time.time() + 5
    while app.scan_generation < 1 and time.time() < deadline:
        time.sleep(0.01)
    assert app.scan_generation == 1
    # The toggle was applied *and* the fetch phase was actually skipped even
    # though a repo was found (the guard above would have fired otherwise).
    assert app.fetch_on_scan is False
    assert app.fetch_pending is False
    assert app.repo_status["/r1"] == status


def test_pull_all_refreshes_status_snapshot(monkeypatch):
    """After a pull-all job, the cached snapshot reflects the new branch state.

    The frontend calls loadRepos() as soon as it sees the job's "done" event;
    without a snapshot refresh it would render pre-pull ahead/behind counts
    until the next 30s status tick.
    """
    app = server.app_state
    repos = {"/r1": {"name": "r1", "path": "/r1"}}
    app.repos = repos
    stale = {"name": "r1", "path": "/r1", "dirty": False, "behind": 1}
    app.repo_status = {"/r1": stale}
    pulled = {"name": "r1", "path": "/r1", "dirty": False, "behind": 0}

    def fake_pull(repo, q):
        q.put({"repo": repo["name"], "status": "success", "message": "up to date"})

    monkeypatch.setattr(server.git_ops, "pull_one", fake_pull)
    monkeypatch.setattr(server.git_ops, "get_repos_status", lambda r: [pulled])

    job_id = server.start_pull_all_job(repos)
    seen = _drain_queue(job_id)
    assert any(item.get("done") for item in seen)
    assert app.repo_status == {"/r1": pulled}


@pytest.mark.parametrize("exc", [ConnectionResetError, BrokenPipeError])
def test_handler_swallows_client_disconnect(exc):
    """A browser resetting its keep-alive connection is not a server error."""
    h = server.Handler.__new__(server.Handler)
    h.client_address = ("127.0.0.1", 1)
    with patch.object(http.server.BaseHTTPRequestHandler, "handle", side_effect=exc):
        h.handle()  # must not raise


def test_handler_handle_still_raises_real_errors():
    h = server.Handler.__new__(server.Handler)
    h.client_address = ("127.0.0.1", 1)
    with (
        patch.object(
            http.server.BaseHTTPRequestHandler, "handle", side_effect=ValueError("x")
        ),
        pytest.raises(ValueError),
    ):
        h.handle()
