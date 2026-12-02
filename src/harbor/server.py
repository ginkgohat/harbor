"""HTTP server — routes, SSE streaming, and static file serving."""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import http.server
import json
import logging
import os
import queue
import re
import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from typing import Any, TypedDict
from urllib.parse import ParseResult, parse_qs, quote, unquote, urlparse

from . import config as config_mod
from . import git as git_ops
from . import scanner as scanner_mod
from .state import HarborApp

logger = logging.getLogger(__name__)


class _Job(TypedDict):
    """A running pull-all job: its SSE event queue and creation time."""

    queue: queue.Queue[dict[str, Any]]
    created: float


# The single application-state object, populated by __main__ at startup and
# reset per test.  Every mutable bit of state (config, auth, jobs, login
# throttling) lives on this one object — see :class:`HarborApp` in state.py.
app_state: HarborApp = HarborApp()

# Signed cookie that authenticates every fetch/SSE request (browsers send it
# same-origin automatically, so the token no longer needs to appear in URLs).
SESSION_COOKIE = "harbor_session"
SESSION_MAX_AGE_DAYS = 30
_SESSION_SEP = "|"  # separator inside the signed payload; never in host:port

# A job whose SSE consumer never read its "done" event (client disconnect)
# would otherwise sit in app_state.jobs forever.  Sweep entries older than
# this TTL lazily, whenever a new job is started.
JOB_TTL_SECONDS = 3600

MAX_WORKERS = 8

# Upper bound on the JSON body accepted from clients.  A malicious or runaway
# client that sends a huge "Content-Length" (or a streamed body) would otherwise
# be read into memory and could OOM the process.  Legitimate requests (a token
# form field, a roots list, a small action payload) are far below this.
MAX_BODY_BYTES = 1024 * 1024

# /login brute-force throttling.  The launch token is a single random secret,
# but a local process could still probe the login endpoint repeatedly; bound how
# many failed attempts a client may make within a rolling window before the
# endpoint refuses (429) and forces a pause.  A successful login resets it.
# Attempt history lives on app_state.login_failures (guarded by login_lock).
LOGIN_WINDOW_SECONDS = 60.0
LOGIN_MAX_FAILURES = 5

# Upper bound on the in-flight event buffer of a pull-all SSE job.  pull_one
# emits a small fixed number of events per repo, but a huge root tree with no
# SSE consumer reading the queue would otherwise pile events up in memory.  A
# bound adds backpressure.  Pull worker threads are daemonized, so a blocked
# producer cannot prevent process exit (it just no longer grows the buffer).
MAX_SSE_QUEUE_EVENTS = 1024

# The UI is a single self-contained page with inline <script>/<style>, so
# 'unsafe-inline' is unavoidable without a build step — but we still forbid
# external resources and cross-origin connections (EventSource/fetch are
# same-origin, which "connect-src 'self'" allows).
CSP_HEADER = (
    "default-src 'self'; "
    "script-src 'self' 'unsafe-inline'; "
    "style-src 'self' 'unsafe-inline'; "
    "connect-src 'self'"
)

# ---------------------------------------------------------------------------
# Routing table
# ---------------------------------------------------------------------------
# Each entry: (HTTP method, compiled regex, handler).
# Handler signature: handler(self, match, parsed_url, body=None)
#   - body is the already-parsed JSON dict for POST; None for GET/DELETE.
# The repo routes use a greedy `(?P<path>.+)` so URL-encoded paths with
# embedded slashes (e.g. /Users/x/work/api) match as a single segment.
# ---------------------------------------------------------------------------
_ROUTES: list[tuple[str, re.Pattern[str], Callable[..., Any]]] = []


def _route(
    method: str, pattern: str
) -> Callable[[Callable[..., Any]], Callable[..., Any]]:
    """Register a route handler.  Pattern is matched against the URL path."""
    compiled = re.compile(pattern)

    def decorator(fn: Callable[..., Any]) -> Callable[..., Any]:
        _ROUTES.append((method, compiled, fn))
        return fn

    return decorator


@_route("GET", r"^/$")
def _get_index(self: Handler, m: re.Match[str], parsed: ParseResult, body: Any) -> None:
    """Serve the app.  A request to ``/?token=<launch>`` performs the one-time
    launch-token exchange: issue a signed session cookie, then redirect to the
    clean ``/`` so the token leaves the address bar and browser history."""
    if app_state.auth_token is not None:
        qs = parse_qs(parsed.query)
        tokens = qs.get("token")
        launch = tokens[0] if tokens else None
        if (
            launch
            and app_state.session_secret is not None
            and launch == app_state.auth_token
        ):
            host = self.headers.get("Host", "")
            self.send_response(302)
            self._set_session_cookie(_normalize_hostport(host))
            self.send_header("Location", "/")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            return
    self._serve_html()


@_route("POST", r"^/login$")
def _post_login(
    self: Handler, m: re.Match[str], parsed: ParseResult, body: Any
) -> None:
    """Token entry form submission.  On success, issue a session cookie and
    redirect to the clean ``/`` (no token in the URL).

    Failed attempts are rate-limited per client (see ``_login_throttled``) so a
    local process can't brute-force the launch token."""
    # Rate-limit bookkeeping happens before parsing the body so a flood of
    # attempts can't even reach the token comparison.
    if app_state.auth_token is not None and _login_throttled(self.client_address[0]):
        self._send_json(
            429, {"ok": False, "error": "too many attempts, try again later"}
        )
        return
    # Accept both form-encoded and JSON bodies.
    if isinstance(body, dict):
        token = (body.get("token") or "").strip()
    else:
        qs = parse_qs(body or "")
        token = (qs.get("token") or [""])[0].strip()

    if app_state.auth_token is None or token == app_state.auth_token:
        _login_success(self.client_address[0])
        self._send_json(
            200,
            {"ok": True, "redirect": "/"},
            set_cookie=(
                _normalize_hostport(self.headers.get("Host", ""))
                if app_state.session_secret is not None
                else None
            ),
        )
        return
    _login_failure(self.client_address[0])
    self._send_json(401, {"ok": False, "error": "invalid token"})


@_route("GET", r"^/static/(?P<name>[^/]+)$")
def _get_static(
    self: Handler, m: re.Match[str], parsed: ParseResult, body: Any
) -> None:
    self._serve_static_file(m.group("name"))


@_route("GET", r"^/favicon\.ico$")
def _get_favicon(
    self: Handler, m: re.Match[str], parsed: ParseResult, body: Any
) -> None:
    """Serve SVG favicon at the /favicon.ico path for broad browser support."""
    self._serve_static_file("favicon.svg")


@_route("GET", r"^/api/repos$")
def _get_repos(self: Handler, m: re.Match[str], parsed: ParseResult, body: Any) -> None:
    """Serve the cached status snapshot, recomputed in the background.

    If the snapshot is empty but repos exist — first request before the
    refresher's first tick, or a rescan just invalidated it — compute once on
    demand so the UI never shows an empty list.

    The body and the scan-protocol headers are read atomically under
    ``state_lock``, so a response can never pair an old body with a newer
    generation counter.  An on-demand compute happens outside the lock and its
    result is written back only if the repo set and generation are still the
    ones it was computed from; otherwise the fresh result is discarded and the
    current (possibly newer) snapshot is served instead.
    """
    with app_state.state_lock:
        gen = app_state.scan_generation
        done = app_state.scan_completed_seq
        epoch = app_state.epoch
        err = app_state.last_scan_error
        repos = app_state.repos
        snapshot = app_state.repo_status
        status_gen = app_state.status_generation
        fetch_pending = app_state.fetch_pending
    if not snapshot and repos:
        statuses = git_ops.get_repos_status(repos)
        if statuses is not None:
            live = {s["path"]: s for s in statuses}
            with app_state.state_lock:
                if (
                    app_state.repos is repos
                    and app_state.scan_generation == gen
                    and app_state.status_generation == status_gen
                ):
                    app_state.repo_status = live
                    app_state.status_generation += 1
                    snapshot = live
                else:
                    # A rescan/fetch published a newer snapshot while we were
                    # computing; never overwrite it with this stale result.
                    gen = app_state.scan_generation
                    done = app_state.scan_completed_seq
                    epoch = app_state.epoch
                    err = app_state.last_scan_error
                    snapshot = app_state.repo_status
                    fetch_pending = app_state.fetch_pending
    headers = {
        "X-Harbor-Scan-Gen": str(gen),
        "X-Harbor-Epoch": epoch,
        "X-Harbor-Scan-Done": str(done),
        "X-Harbor-Fetch-Pending": "1" if fetch_pending else "0",
    }
    if err:
        headers["X-Harbor-Scan-Error"] = quote(err, safe="")
    self._send_json(200, list(snapshot.values()), headers=headers)


@_route("GET", r"^/api/roots$")
def _get_roots(self: Handler, m: re.Match[str], parsed: ParseResult, body: Any) -> None:
    # Renamed `l` → `label` to clear the E741 lint.
    self._send_json(200, [{"path": p, "label": label} for p, label in app_state.roots])


@_route("GET", r"^/api/browse$")
def _get_browse(
    self: Handler, m: re.Match[str], parsed: ParseResult, body: Any
) -> None:
    qs = parse_qs(parsed.query)
    dir_path = os.path.expanduser((qs.get("path") or [os.path.expanduser("~")])[0])
    self._send_json(200, _browse_dir(dir_path))


@_route("GET", r"^/api/stream$")
def _get_stream(
    self: Handler, m: re.Match[str], parsed: ParseResult, body: Any
) -> None:
    self._stream(parse_qs(parsed.query))


@_route("GET", r"^/api/repo/(?P<path>.+)/diff$")
def _get_repo_diff(
    self: Handler, m: re.Match[str], parsed: ParseResult, body: Any
) -> None:
    path = unquote(m.group("path"))
    diff = git_ops.get_diff(path, app_state.repos)
    if diff is None:
        self.send_error(404)
    else:
        self._send_json(200, diff)


@_route("POST", r"^/api/pull-all$")
def _post_pull_all(
    self: Handler, m: re.Match[str], parsed: ParseResult, body: Any
) -> None:
    job_id = start_pull_all_job(app_state.repos)
    self._send_json(200, {"job_id": job_id})


@_route("POST", r"^/api/roots$")
def _post_roots(
    self: Handler, m: re.Match[str], parsed: ParseResult, body: Any
) -> None:
    path = (body.get("path") or "").strip()
    label = (body.get("label") or "").strip() or os.path.basename(
        os.path.expanduser(path)
    )
    if not path:
        self._send_json(400, {"ok": False, "error": "path is required"})
        return
    # Add to in-memory roots (source of truth)
    if any(p == path for p, _ in app_state.roots):
        self._send_json(409, {"ok": False, "error": "path already exists"})
        return
    app_state.roots.append((path, label))
    # Also persist to config file so it survives restarts when the user
    # explicitly adds roots through the UI.
    config = config_mod.load_config(app_state.config_path) or {}
    roots_list = config.setdefault("roots", [])
    if not any(r.get("path") == path for r in roots_list):
        roots_list.append({"path": path, "label": label})
        config_mod.save_config(app_state.config_path, config)
    scan_seq, _ = self._rescan()
    self._send_json(
        200,
        {
            "ok": True,
            "path": path,
            "label": label,
            "scan_seq": scan_seq,
            "epoch": app_state.epoch,
        },
    )


@_route("POST", r"^/api/rescan$")
def _post_rescan(
    self: Handler, m: re.Match[str], parsed: ParseResult, body: Any
) -> None:
    """Trigger a background rescan and return immediately.

    The scan runs off the request thread.  Success bumps
    ``app_state.scan_generation`` and advances ``scan_completed_seq`` to the
    returned ``scan_seq``; failure only advances ``scan_completed_seq`` and
    records ``last_scan_error``.  Both are reported via headers on /api/repos,
    which the frontend polls before updating the UI.
    """
    scan_seq, pending = self._rescan()
    self._send_json(
        200,
        {
            "ok": True,
            "pending": pending,
            "scan_seq": scan_seq,
            "epoch": app_state.epoch,
        },
    )


@_route("POST", r"^/api/repo/(?P<path>.+)/action$")
def _post_repo_action(
    self: Handler, m: re.Match[str], parsed: ParseResult, body: Any
) -> None:
    path = unquote(m.group("path"))
    action = body.get("action")
    if action == "pull":
        # A per-card pull must not race the background fetch either; the gate
        # also makes it wait out a fetch that is already running.
        app_state.begin_pull()
        try:
            outcome = git_ops.do_action(path, action, app_state.repos)
        finally:
            app_state.end_pull()
    else:
        outcome = git_ops.do_action(path, action, app_state.repos)
    # T-022: attach the repo's post-action status so the frontend can update
    # just this card instead of re-fetching every repo.  The status must be
    # sampled AFTER the action — discard/stash change state drastically.
    http_code = _outcome_http_code(outcome)
    result = outcome.as_dict()
    if outcome.status == "ok":
        with app_state.state_lock:
            repo = app_state.repos.get(path)
            in_snapshot = path in app_state.repo_status
        if repo is not None:
            # The git probe runs outside the lock — it can take a while, and
            # blocking every /api/repos read on it would defeat the snapshot.
            fresh = git_ops.repo_status(repo)
            result["status"] = fresh
            # Keep the background snapshot consistent so the next poll doesn't
            # revert this card to its pre-action status.  Only patch when the
            # repo entry is still the one we sampled (a rescan may have rebound
            # app.repos meanwhile) and the snapshot still tracks it.
            with app_state.state_lock:
                if app_state.repos.get(path) is repo and in_snapshot:
                    snapshot = dict(app_state.repo_status)
                    snapshot[path] = fresh
                    app_state.repo_status = snapshot
    self._send_json(http_code, result)


@_route("DELETE", r"^/api/roots/(?P<path>.+)$")
def _delete_root(
    self: Handler, m: re.Match[str], parsed: ParseResult, body: Any
) -> None:
    path = unquote(m.group("path"))
    # Remove from in-memory roots (source of truth)
    before = len(app_state.roots)
    app_state.roots = [(p, label) for p, label in app_state.roots if p != path]
    if len(app_state.roots) == before:
        self._send_json(404, {"ok": False, "error": f"root '{path}' not found"})
        return
    # Also remove from config file for persistence.
    config = config_mod.load_config(app_state.config_path) or {}
    if "roots" in config:
        config["roots"] = [r for r in config["roots"] if r.get("path", "") != path]
        config_mod.save_config(app_state.config_path, config)
    scan_seq, _ = self._rescan()
    self._send_json(
        200, {"ok": True, "path": path, "scan_seq": scan_seq, "epoch": app_state.epoch}
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _is_loopback_host(host: str) -> bool:
    """Return True if the ``Host`` header names a loopback endpoint.

    Handles ``host``, ``host:port``, and bracketed IPv6 like ``[::1]:8765``.
    """
    if host.startswith("["):
        hostname = host.split("]", 1)[0][1:]
    else:
        hostname = host.rsplit(":", 1)[0]
    hostname = hostname.strip().lower()
    return hostname in ("127.0.0.1", "localhost", "::1")


def _normalize_hostport(host: str) -> str:
    """Normalize the ``Host`` header for cookie binding (hostname[:port])."""
    return host.strip().lower()


def _new_session_cookie(hostport: str) -> str:
    """Return a signed ``value`` for a session cookie bound to *hostport*.

    Format ``<hmac_sha256>.<urlsafe_b64(payload)>`` where payload is
    ``<expiry_epoch>|<hostport>``.  The host:port is baked in so a cookie issued
    for one port is invalid on another (mirrors the anti-collision design).
    """
    exp = int(time.time()) + SESSION_MAX_AGE_DAYS * 86400
    payload = f"{exp}{_SESSION_SEP}{hostport}".encode()
    secret = app_state.session_secret
    if secret is None:
        raise RuntimeError("session signing secret not configured")
    sig = hmac.new(secret, payload, hashlib.sha256).hexdigest()
    enc = base64.urlsafe_b64encode(payload).decode("ascii").rstrip("=")
    return f"{sig}.{enc}"


def _valid_session_cookie(value: str, hostport: str) -> bool:
    """Validate a session cookie's signature, expiry, and host:port binding."""
    if not value:
        return False
    if app_state.session_secret is None:
        # Signing disabled — accept anything (tests / no-auth mode).
        return True
    try:
        sig, enc = value.split(".", 1)
        payload = base64.urlsafe_b64decode(enc + "=" * (-len(enc) % 4))
        exp_s, _, bound = payload.decode("utf-8").partition(_SESSION_SEP)
    except (ValueError, TypeError, binascii.Error, UnicodeDecodeError):
        return False
    good_sig = hmac.compare_digest(
        sig, hmac.new(app_state.session_secret, payload, hashlib.sha256).hexdigest()
    )
    if not good_sig:
        return False
    if bound != hostport:
        return False
    try:
        if int(exp_s) < time.time():
            return False
    except ValueError:
        return False
    return True


def _extract_cookie(header: str, name: str) -> str | None:
    """Pull the value of the named cookie out of a raw ``Cookie`` header."""
    prefix = name + "="
    for part in header.split(";"):
        part = part.strip()
        if part.startswith(prefix):
            return part[len(prefix) :]
    return None


def _login_throttled(addr: str) -> bool:
    """Return True if *addr* has exhausted its login attempt budget.

    Keeps ``app_state.login_failures`` trimmed to a rolling window so staleness never
    accumulates unboundedly."""
    with app_state.login_lock:
        now = time.monotonic()
        keep = [
            t
            for t in app_state.login_failures.get(addr, [])
            if now - t < LOGIN_WINDOW_SECONDS
        ]
        app_state.login_failures[addr] = keep
        return len(keep) >= LOGIN_MAX_FAILURES


def _login_failure(addr: str) -> None:
    """Record a failed login so the next attempt counts toward throttling."""
    with app_state.login_lock:
        app_state.login_failures.setdefault(addr, []).append(time.monotonic())


def _login_success(addr: str) -> None:
    """Clear attempt history on a successful login."""
    with app_state.login_lock:
        app_state.login_failures.pop(addr, None)


def _outcome_http_code(outcome: git_ops.ActionOutcome) -> int:
    """Translate an :class:`ActionOutcome` status into an HTTP status code."""
    mapping = {"ok": 200, "skipped": 200, "not_found": 404, "bad_request": 400}
    return mapping.get(outcome.status, 200)


def _browse_dir(path: str) -> dict[str, Any]:
    """Return a list of subdirectories for the given path."""
    path = os.path.expanduser(path)
    result: dict[str, Any] = {"path": path, "parent": os.path.dirname(path), "dirs": []}
    try:
        path = os.path.realpath(path)
        for name in sorted(os.listdir(path)):
            full = os.path.join(path, name)
            if os.path.isdir(full) and not name.startswith("."):
                result["dirs"].append({"name": name, "path": full})
    except (OSError, PermissionError):
        pass
    return result


def _sweep_stale_jobs() -> int:
    """Drop jobs older than JOB_TTL_SECONDS.  Returns how many were swept."""
    now = time.monotonic()
    with app_state.jobs_lock:
        stale = [
            jid
            for jid, job in app_state.jobs.items()
            if now - job.get("created", now) > JOB_TTL_SECONDS
        ]
        for jid in stale:
            app_state.jobs.pop(jid, None)
    if stale:
        logger.info("swept %d stale job(s) from the pull-all table", len(stale))
    return len(stale)


def start_pull_all_job(repos: dict[str, dict[str, Any]]) -> str:
    """Start a background pull-all job and return its job_id."""
    _sweep_stale_jobs()
    app = app_state
    job_id = uuid.uuid4().hex
    q: queue.Queue[dict[str, Any]] = queue.Queue(maxsize=MAX_SSE_QUEUE_EVENTS)
    with app.jobs_lock:
        app.jobs[job_id] = {"queue": q, "created": time.monotonic()}

    def worker() -> None:
        # Count the whole batch as a pull so no background fetch starts while
        # it runs (and wait out one that is already fetching).
        app.begin_pull()
        try:
            with ThreadPoolExecutor(max_workers=MAX_WORKERS) as ex:
                futures = [ex.submit(git_ops.pull_one, r, q) for r in repos.values()]
                for f in futures:
                    # Surface worker exceptions as SSE events so the UI can
                    # unblock the progress bar; otherwise a single failure
                    # would skip the "done" event and leak this job's queue.
                    try:
                        f.result()
                    except Exception as exc:
                        q.put({"error": str(exc), "repo": "<unknown>"})
        finally:
            app.end_pull()
            # Pulls changed local branches; recompute the cached status
            # snapshot before signalling completion.  The frontend calls
            # loadRepos() as soon as it sees "done" — without this it would
            # render the pre-pull ahead/behind counts until the next 30s tick.
            try:
                _refresh_once(app)
            except Exception:  # belt-and-braces: "done" must always be emitted
                logger.exception("pull-all: status refresh failed")
            # Always emit "done" so the SSE consumer can clean up the job
            # entry, even when something above raised before the loop
            # finished.
            q.put({"done": True})

    threading.Thread(target=worker, daemon=True).start()
    return job_id


# ---------------------------------------------------------------------------
# Background status refresh
# ---------------------------------------------------------------------------

# The frontend polls /api/repos every 30s while visible; the background
# refresher recomputes statuses on the same cadence so every poll is a cheap
# snapshot read instead of spawning one ``git status`` per repo per request.
REFRESH_INTERVAL = 30.0


class _StatusUnavailable(Exception):
    """The status executor is gone (interpreter shutdown)."""


def _refresh_once(app: HarborApp) -> None:
    """Compute one fresh status snapshot for ``app.repos`` and swap it in.

    The (repo set, generation, snapshot version) triple is captured under
    ``state_lock`` and the status computation runs outside it.  The snapshot is
    published only if none of them changed meanwhile: a rescan rebinds
    ``app.repos``, and a background fetch bumps ``status_generation`` when it
    republishes.  Either makes this pass stale; a stale pass is discarded and
    the previous snapshot is kept so a concurrent /api/repos never regresses to
    an empty list.
    """
    with app.state_lock:
        repos = app.repos
        gen = app.scan_generation
        status_gen = app.status_generation
    try:
        statuses = git_ops.get_repos_status(repos)
        if statuses is None:
            return
        snapshot = {s["path"]: s for s in statuses}
    except Exception:
        # One bad iteration (a pathological repo) must not kill the
        # refresher — log, keep the last good snapshot, and retry next cycle.
        logger.exception("status refresh failed; will retry")
        return
    with app.state_lock:
        if (
            app.repos is repos
            and app.scan_generation == gen
            and app.status_generation == status_gen
        ):
            app.repo_status = snapshot
            app.status_generation += 1


def _refresh_loop(app: HarborApp) -> None:
    """Background loop that keeps ``app.repo_status`` fresh.

    Runs until the process exits (daemon thread).  Statuses are computed once
    per interval for the whole repo set in the shared git executor, so every
    /api/repos poll is a cheap snapshot read.
    """
    while True:
        _refresh_once(app)
        time.sleep(REFRESH_INTERVAL)


def start_status_refresher(app: HarborApp) -> None:
    """Start the background status-refresh daemon thread (idempotent)."""
    if app.refresher is not None and app.refresher.is_alive():
        return
    app.refresher = threading.Thread(
        target=_refresh_loop, args=(app,), daemon=True, name="status-refresher"
    )
    app.refresher.start()


# Full rescans (walk roots + fetch remotes) are heavier than the cheap 30s
# status refresh, so they run on a slower cadence: one immediately at startup
# and then every RESCAN_INTERVAL.  This keeps the dashboard fresh without the
# user clicking Refresh: newly cloned repos appear and ahead/behind stays
# upstream-true.  Set ``fetch = false`` to keep the periodic pass offline.
RESCAN_INTERVAL = 3600.0


def _periodic_rescan_once(app: HarborApp) -> tuple[int, bool]:
    """Request one scan through the same single-flight path as the button."""
    return _request_rescan(app)


def _rescan_loop(app: HarborApp, rescan_now: bool = True) -> None:
    """Rescan immediately (unless *rescan_now* is false) and then hourly.

    Runs until the process exits (daemon thread).  A failure to enqueue a
    request is logged and retried on the next tick.  The daemon passes
    ``rescan_now=False`` after its own startup scan so a large tree is not
    walked twice in the first second.
    """
    while True:
        if rescan_now:
            try:
                _periodic_rescan_once(app)
            except Exception:
                logger.exception("periodic rescan failed; will retry")
        rescan_now = True
        time.sleep(RESCAN_INTERVAL)


def start_periodic_rescan(app: HarborApp, rescan_now: bool = True) -> None:
    """Start the startup/periodic rescan daemon thread (idempotent)."""
    if app.rescan_thread is not None and app.rescan_thread.is_alive():
        return
    app.rescan_thread = threading.Thread(
        target=_rescan_loop,
        args=(app, rescan_now),
        daemon=True,
        name="periodic-rescan",
    )
    app.rescan_thread.start()


def start_fetch_for_current(app: HarborApp) -> None:
    """Fetch the current repo set in the background (startup kick).

    Used after the daemon's own initial scan, which publishes local status but
    does not fetch.  Without it, startup ahead/behind would wait for the next
    periodic rescan.
    """
    if not app.fetch_on_scan:
        return
    with app.state_lock:
        repos = app.repos
        generation = app.scan_generation
    if repos:
        _start_fetch(app, repos, generation)


# ---------------------------------------------------------------------------
# Background rescan
# ---------------------------------------------------------------------------


def _request_rescan(app: HarborApp) -> tuple[int, bool]:
    """Kick off a background rescan and return ``(scan_seq, pending)``.

    ``scan_seq`` is this request's position in the rescan sequence; the
    frontend waits until ``/api/repos`` reports ``scan_completed_seq >=
    scan_seq``.  ``pending`` is True when a worker was already running and this
    request merely queued another pass.

    Single-flight: if a worker is already running, set ``rescan_requested`` so
    it loops once more after finishing instead of missing this mutation (a
    quick add-then-remove of roots while a scan is in flight would otherwise
    serve a stale repo list until the next explicit refresh).
    """
    with app.state_lock:
        app.scan_request_seq += 1
        scan_seq = app.scan_request_seq
    with app.rescan_lock:
        if app.rescanning:
            app.rescan_requested = True
            return scan_seq, True
        app.rescanning = True
    try:
        threading.Thread(
            target=_rescan_worker, args=(app,), daemon=True, name="rescan-worker"
        ).start()
    except Exception:
        # Never leave rescanning stuck True: that would silently swallow every
        # future rescan request.  Re-raise so the caller reports a failure.
        with app.rescan_lock:
            app.rescanning = False
        raise
    return scan_seq, False


def _rescan_worker(app: HarborApp) -> None:
    """Run background rescans until none are requested (single-flight loop).

    Each pass re-scans all roots and publishes the new repo set plus a locally
    computed status snapshot immediately, so the UI never waits on the network.
    When fetching is enabled, a concurrent ``git fetch`` phase runs afterwards
    and the snapshot is recomputed once more: ahead/behind becomes
    upstream-true, but a slow remote can no longer hold the refresh button
    hostage.  ``scan_completed_seq`` advances at the local publish (success) or
    on failure; ``fetch_pending`` reports that the upstream pass is still
    running.
    """
    while True:
        with app.state_lock:
            target = app.scan_request_seq
        try:
            config = config_mod.load_config(app.config_path) or {}
            # Reload depth settings from config (CLI args remain supreme)
            if app.cli_min_depth is None:
                app.min_depth = config.get("min_depth", app.min_depth)
            if app.cli_max_depth is None:
                app.max_depth = config.get("max_depth", app.max_depth)
            fetch_setting = config.get("fetch")
            if isinstance(fetch_setting, bool):
                app.fetch_on_scan = fetch_setting
            new_repos = scanner_mod.scan_roots(
                app.roots, min_depth=app.min_depth, max_depth=app.max_depth
            )
            # Local status is cheap and is what the dashboard renders; compute
            # and publish it before any network work.
            statuses = git_ops.get_repos_status(new_repos)
            if statuses is None:
                raise _StatusUnavailable
        except _StatusUnavailable:
            # The git executor is already shut down (interpreter exit): there
            # is no snapshot to publish and no point logging a failure.
            with app.state_lock:
                app.last_scan_error = "status unavailable (shutting down)"
                app.scan_completed_seq = max(app.scan_completed_seq, target)
            logger.debug("background rescan aborted: status executor is gone")
        except Exception as exc:
            # Do not bump the generation — the frontend sees scan_completed_seq
            # advance but gen unchanged, plus the error header, and reports a
            # failed refresh instead of a fake success.
            with app.state_lock:
                app.last_scan_error = f"{type(exc).__name__}: {exc}"[:300]
                app.scan_completed_seq = max(app.scan_completed_seq, target)
            logger.exception("background rescan failed")
        else:
            should_fetch = bool(app.fetch_on_scan and new_repos)
            with app.state_lock:
                app.repos = new_repos
                app.repo_status = {s["path"]: s for s in statuses}
                app.status_generation += 1
                app.scan_generation += 1
                app.scan_completed_seq = max(app.scan_completed_seq, target)
                app.last_scan_error = None
                app.fetch_pending = should_fetch
                generation = app.scan_generation
            # The frontend can now render local status.  The fetch runs in its
            # own thread (single-flighted separately) so a slow remote cannot
            # delay a later rescan's local publish.
            if should_fetch:
                _start_fetch(app, new_repos, generation)
        with app.rescan_lock:
            if app.rescan_requested:
                app.rescan_requested = False
                continue
            app.rescanning = False
            return


def _start_fetch(
    app: HarborApp, repos: dict[str, dict[str, Any]], generation: int
) -> None:
    """Start the background fetch pass unless one is already running.

    Keeping the fetch out of the rescan worker's single-flight lock means a
    refresh clicked while a startup/periodic fetch is stuck still publishes
    its own local snapshot immediately.

    If a fetch for an older repo set is still in flight, record
    ``fetch_requested`` instead of dropping the request: the running pass
    re-fetches the *current* repo set when it finishes, so a rescan that
    discovers new repos while the network is slow is still fetched now rather
    than at the next hourly pass.
    """
    # Publish "pending" and take ownership of the fetch in one critical
    # section (state_lock → fetch_lock, the same order _fetch_and_republish
    # uses).  Done separately, an older fetch's finally could clear the flag
    # in between, leaving a running fetch that /api/repos reports as finished.
    with app.state_lock, app.fetch_lock:
        app.fetch_pending = True
        if app.fetching:
            app.fetch_requested = True
            return
        app.fetching = True
    _spawn_fetch(app, repos, generation)


def _spawn_fetch(
    app: HarborApp, repos: dict[str, dict[str, Any]], generation: int
) -> None:
    """Start a fetch thread; the caller owns ``app.fetching``."""
    logger.info("rescan: local status published; fetching %d repo(s)", len(repos))
    try:
        threading.Thread(
            target=_fetch_and_republish,
            args=(app, repos, generation),
            daemon=True,
            name="rescan-fetch",
        ).start()
    except Exception:
        with app.state_lock, app.fetch_lock:
            app.fetching = False
            app.fetch_requested = False
            app.fetch_pending = False
        logger.exception("rescan: could not start fetch thread; using local refs")


def _fetch_and_republish(
    app: HarborApp, repos: dict[str, dict[str, Any]], generation: int
) -> None:
    """Fetch every remote, then republish status if *repos* is still current.

    Runs after the local snapshot is already live.  Failures are logged and
    swallowed: the refresh has already succeeded from the user's point of
    view, and one broken remote must not turn it into an error.  The publish
    and the ``fetch_pending`` clear happen together under ``state_lock`` so a
    reader never sees "fetch finished" paired with the pre-fetch snapshot.

    A rescan that landed mid-fetch set ``fetch_requested``; this pass then
    leaves ``fetching`` set, keeps ``fetch_pending`` on, and immediately starts
    another pass for the repo set that is current now.

    Yields (skips the fetch) while a user pull is running: see
    :meth:`HarborApp.try_begin_fetch`.
    """
    statuses: list[dict[str, Any]] | None = None
    catch_up = False
    next_repos = repos
    next_gen = generation
    # The fetch phase yields to a running pull: concurrent `git fetch` and
    # `git pull` in one repo make the pull fail on a ref lock, and the pull
    # fetches those remotes anyway.
    fetch_started = app.try_begin_fetch()
    try:
        if fetch_started:
            try:
                failures = git_ops.fetch_repos(repos)
            except Exception:
                # fetch_repos promises never to raise; keep the refresh
                # working even if that promise is ever broken.
                logger.exception("rescan: fetch phase failed; using local refs")
            else:
                if failures:
                    logger.info(
                        "rescan: fetched %d/%d repo(s); %d failed (using "
                        "local refs): %s",
                        len(repos) - len(failures),
                        len(repos),
                        len(failures),
                        "; ".join(failures[:3]),
                    )
            finally:
                app.end_fetch()
            statuses = git_ops.get_repos_status(repos)
        else:
            logger.info("rescan: a pull is running; skipping fetch")
    except Exception:
        logger.exception("rescan: post-fetch status refresh failed")
    finally:
        # state_lock → fetch_lock order; no other path takes them reversed.
        with app.state_lock, app.fetch_lock:
            if (
                statuses is not None
                and app.repos is repos
                and app.scan_generation == generation
            ):
                app.repo_status = {s["path"]: s for s in statuses}
                app.status_generation += 1
            catch_up = app.fetch_requested
            app.fetch_requested = False
            if catch_up:
                next_repos = app.repos
                next_gen = app.scan_generation
            else:
                app.fetching = False
                app.fetch_pending = False
    if catch_up:
        # ``fetching`` stays True across the hand-off, so a rescan arriving
        # now still queues behind this pass instead of racing a second fetch.
        _spawn_fetch(app, next_repos, next_gen)


class Handler(http.server.BaseHTTPRequestHandler):
    """HTTP request handler for the Harbor web UI.

    All mutable state lives in the module-level :data:`app_state`
    (:class:`HarborApp`) instead of class attributes, so tests can reset
    state cleanly and multiple instances share the same state naturally.
    """

    def handle(self) -> None:
        """Serve one connection, ignoring a client that simply went away.

        A browser tab closing or reloading resets its keep-alive connection;
        ``socketserver`` would print a full traceback to stderr for that.  It
        is not an error on our side, so swallow it.
        """
        try:
            super().handle()
        except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError):
            logger.debug("client disconnected: %s", self.client_address)

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _send_json(
        self,
        code: int,
        obj: Any,
        set_cookie: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        body = json.dumps(obj).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Security-Policy", CSP_HEADER)
        self.send_header("Cache-Control", "no-store")
        self.send_header("Content-Length", str(len(body)))
        for k, v in (headers or {}).items():
            self.send_header(k, v)
        if set_cookie:
            self._set_session_cookie(set_cookie)
        self.end_headers()
        self.wfile.write(body)

    def _set_session_cookie(self, hostport: str) -> None:
        """Set the signed, HttpOnly session cookie for *hostport*."""
        value = _new_session_cookie(hostport)
        self.send_header(
            "Set-Cookie",
            f"{SESSION_COOKIE}={value}; Path=/; HttpOnly; SameSite=Strict; "
            f"Max-Age={SESSION_MAX_AGE_DAYS * 86400}",
        )

    def _check_origin(self) -> bool:
        """Return True if the request may proceed; False if 403 was sent.

        Cross-origin mutation requests are rejected.  A missing Origin/Referer
        (e.g. curl from the same host) is allowed — same-origin policy is
        enforced by the browser, not by us.  This is a defense-in-depth check
        applied centrally to every POST/DELETE in ``_dispatch``.
        """
        origin = self.headers.get("Origin") or self.headers.get("Referer", "")
        host = self.headers.get("Host", "")
        if not origin:
            return True
        parsed = urlparse(origin)
        if parsed.scheme not in ("http", "https"):
            self._send_json(403, {"ok": False, "error": "bad origin"})
            return False
        if parsed.netloc and host and parsed.netloc != host:
            self._send_json(403, {"ok": False, "error": "cross-origin blocked"})
            return False
        if host and not _is_loopback_host(host):
            self._send_json(403, {"ok": False, "error": "non-loopback host"})
            return False
        return True

    def _serve_html(self) -> None:
        try:
            with open(app_state.html_path, "rb") as f:
                body = f.read()
        except OSError:
            self.send_error(500, "index.html not found")
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Security-Policy", CSP_HEADER)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _serve_static_file(self, name: str) -> None:
        """Serve a file from the static directory by filename.

        Only simple filenames are allowed (no subdirectories) to prevent
        directory traversal attacks.
        """
        if not name or "/" in name or ".." in name or name.startswith("."):
            self.send_error(400)
            return
        full = os.path.join(app_state.static_dir, name)
        try:
            with open(full, "rb") as f:
                body = f.read()
        except OSError:
            self.send_error(404)
            return
        ext = os.path.splitext(name)[1].lower()
        ctype = {
            ".svg": "image/svg+xml",
            ".png": "image/png",
            ".ico": "image/x-icon",
            ".css": "text/css",
            ".js": "application/javascript",
        }.get(ext, "application/octet-stream")
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Security-Policy", CSP_HEADER)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "public, max-age=86400")
        self.end_headers()
        self.wfile.write(body)

    def _stream(self, qs: dict[str, list[str]]) -> None:
        job_ids = qs.get("job")
        job_id = job_ids[0] if job_ids else None
        if job_id is None:
            self.send_error(404)
            return
        with app_state.jobs_lock:
            job = app_state.jobs.get(job_id)
        if not job:
            self.send_error(404)
            return
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "keep-alive")
        self.end_headers()
        q = job["queue"]
        while True:
            try:
                item = q.get(timeout=30)
            except queue.Empty:
                try:
                    self.wfile.write(b": keep-alive\n\n")
                    self.wfile.flush()
                except (BrokenPipeError, ConnectionResetError):
                    return
                continue
            try:
                self.wfile.write(f"data: {json.dumps(item)}\n\n".encode())
                self.wfile.flush()
            except (BrokenPipeError, ConnectionResetError):
                return
            if item.get("done"):
                with app_state.jobs_lock:
                    app_state.jobs.pop(job_id, None)
                return

    # ------------------------------------------------------------------
    # Re-scan
    # ------------------------------------------------------------------

    def _rescan(self) -> tuple[int, bool]:
        """Kick off a background rescan and return ``(scan_seq, pending)``.

        The actual scan runs on a daemon worker (see ``_rescan_worker``) so a
        huge root tree never blocks the request thread.  ``scan_seq`` is the
        request's sequence number; the frontend waits for /api/repos to report
        ``scan_completed_seq >= scan_seq``.  ``pending`` is True when the
        request was queued behind an already-running worker.
        """
        return _request_rescan(app_state)

    # ------------------------------------------------------------------
    # Dispatch
    # ------------------------------------------------------------------

    def _is_static_or_root(self, parsed: ParseResult) -> bool:
        """Return True if the request targets the root page or static assets.

        These paths are exempt from token auth so the browser can load the
        page normally (the token is in the URL query string read by JS).

        `/login` is also exempt — otherwise users who arrived without a
        token couldn't even submit the token-entry form.
        """
        path = parsed.path
        return (
            path == "/"
            or path == "/index.html"
            or path == "/login"
            or path.startswith("/static/")
            or path == "/favicon.ico"
        )

    def _check_token(self, parsed: ParseResult) -> bool:
        """Return True if the request carries a valid session cookie.

        Sends a 403 and returns False when auth is required but missing/wrong.
        The launch token is intentionally NOT accepted here — it is a one-time
        entry credential exchanged for the cookie on ``/`` and must never
        authenticate API/SSE routes directly.
        """
        if app_state.auth_token is None and app_state.session_secret is None:
            return True
        if self._is_static_or_root(parsed):
            return True
        host = self.headers.get("Host", "")
        header = self.headers.get("Cookie", "")
        value = _extract_cookie(header, SESSION_COOKIE)
        if value and _valid_session_cookie(value, _normalize_hostport(host)):
            return True
        self._send_json(
            403,
            {
                "ok": False,
                "error": "authentication required (missing or invalid session",
            },
        )
        return False

    def _dispatch(self, method: str, parsed: ParseResult, body: Any = None) -> None:
        # Token check is centralized here — every non-static route is protected.
        if not self._check_token(parsed):
            return
        # Origin check is centralized here so every mutating route (actions,
        # pull-all, rescan, roots) is protected, not just one of them.
        if method in ("POST", "DELETE") and not self._check_origin():
            return
        for m_method, pattern, handler in _ROUTES:
            if m_method != method:
                continue
            m = pattern.match(parsed.path)
            if m:
                handler(self, m, parsed, body)
                return
        self.send_error(404)

    def _read_json_body(self) -> dict[str, Any] | None:
        length = int(self.headers.get("Content-Length", 0) or 0)
        if length > MAX_BODY_BYTES:
            return None  # caller turns this into a 413
        raw = self.rfile.read(length) if length else b""
        try:
            return json.loads(raw) if raw else {}
        except (json.JSONDecodeError, ValueError):
            return None  # caller turns this into a 400

    def do_GET(self) -> None:
        self._dispatch("GET", urlparse(self.path))

    def do_POST(self) -> None:
        length = int(self.headers.get("Content-Length", 0) or 0)
        if length > MAX_BODY_BYTES:
            self._send_json(413, {"ok": False, "error": "request body too large"})
            return
        body = self._read_json_body()
        if body is None:
            self._send_json(400, {"ok": False, "error": "invalid JSON body"})
            return
        self._dispatch("POST", urlparse(self.path), body)

    def do_DELETE(self) -> None:
        self._dispatch("DELETE", urlparse(self.path))

    def log_message(self, fmt: str, *args: Any) -> None:
        # T-011: never log the full URL which may contain the auth token.
        # We log only the path portion (without query string).
        msg = fmt % args
        # BaseHTTPRequestHandler formats "GET /path?token=xxx HTTP/1.1" 200 -
        # Strip the query string to avoid leaking tokens to logs.
        import re as _re

        cleaned = _re.sub(r"( \S+?)\?\S+? ", r"\1 ", msg, count=1)
        logger.debug("%s - %s", self.address_string(), cleaned)
