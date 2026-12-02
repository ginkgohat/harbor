"""Basic tests for Harbor."""

import os
import signal
import subprocess
import tempfile
import time
from pathlib import Path
from unittest.mock import patch

import pytest

from harbor.__main__ import _create_server
from harbor.config import load_config, resolve_roots, save_config
from harbor.git import (
    ActionOutcome,
    do_action,
    fetch_remote,
    fetch_repos,
    parse_porcelain_v2,
    repo_status,
    run_git,
)
from harbor.scanner import find_repos, scan_roots
from harbor.server import Handler

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def init_repo(path, branch="main"):
    """Create a git repo at *path* and return it."""
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "-C", str(path), "init", "-b", branch], check=True, capture_output=True
    )
    subprocess.run(
        ["git", "-C", str(path), "config", "user.email", "test@harbor.local"],
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "-C", str(path), "config", "user.name", "Harbor Test"],
        check=True,
        capture_output=True,
    )
    # Create an initial commit so we have a real branch
    (path / "README.md").write_text("# test")
    subprocess.run(
        ["git", "-C", str(path), "add", "README.md"], check=True, capture_output=True
    )
    subprocess.run(
        ["git", "-C", str(path), "commit", "-m", "initial"],
        check=True,
        capture_output=True,
    )


# ---------------------------------------------------------------------------
# Scanner
# ---------------------------------------------------------------------------


def test_find_repos_empty(tmp_path):
    assert find_repos(str(tmp_path), min_depth=0, max_depth=3) == []


def test_find_repos_single(tmp_path):
    init_repo(tmp_path / "foo")
    repos = find_repos(str(tmp_path), min_depth=0, max_depth=3)
    assert len(repos) == 1
    assert repos[0]["name"] == "foo"


def test_find_repos_root_itself_is_repo(tmp_path):
    """If the root directory itself is a git repo, it is found regardless of min_depth."""
    init_repo(tmp_path)  # root itself is a repo (depth 0)
    repos = find_repos(str(tmp_path), min_depth=2, max_depth=3)
    assert len(repos) == 1
    assert repos[0]["name"] == os.path.basename(str(tmp_path))
    assert repos[0]["path"] == str(tmp_path.resolve())


def test_find_repos_respects_depth(tmp_path):
    init_repo(tmp_path / "a" / "b")  # depth 2 — should be found
    init_repo(tmp_path / "x" / "y" / "z")  # depth 3 — should be excluded
    repos = find_repos(str(tmp_path), min_depth=1, max_depth=2)
    names = [r["name"] for r in repos]
    assert "a/b" in names
    assert "x/y/z" not in names


def test_find_repos_sorted(tmp_path):
    init_repo(tmp_path / "z")
    init_repo(tmp_path / "a")
    init_repo(tmp_path / "m")
    repos = find_repos(str(tmp_path), min_depth=0, max_depth=3)
    names = [r["name"] for r in repos]
    assert names == ["a", "m", "z"]


def test_find_repos_with_label(tmp_path):
    init_repo(tmp_path / "foo")
    repos = find_repos(str(tmp_path), min_depth=0, max_depth=3, label="MyLabel")
    assert repos[0]["root_label"] == "MyLabel"


def test_find_repos_default_label(tmp_path):
    init_repo(tmp_path / "foo")
    repos = find_repos(str(tmp_path), min_depth=0, max_depth=3)
    assert repos[0]["root_label"] == os.path.basename(str(tmp_path))


def test_find_repos_parent_directory(tmp_path):
    """Pointing at a repo's parent directory (depth 1) should find it."""
    init_repo(tmp_path / "myproject")
    repos = find_repos(str(tmp_path))  # uses default min_depth=1
    assert len(repos) == 1
    assert repos[0]["name"] == "myproject"


def test_find_repos_grandparent_directory(tmp_path):
    """Pointing at a repo's grandparent directory (depth 2) should find it."""
    init_repo(tmp_path / "work" / "myproject")
    repos = find_repos(str(tmp_path))  # uses default min_depth=1, max_depth=5
    names = [r["name"] for r in repos]
    assert "work/myproject" in names


def test_find_repos_direct_repo_path(tmp_path):
    """Pointing directly at a repo directory (depth 0) should find it."""
    init_repo(tmp_path / "myproject")
    repos = find_repos(str(tmp_path / "myproject"))
    assert len(repos) == 1
    assert repos[0]["name"] == "myproject"
    assert repos[0]["path"] == str((tmp_path / "myproject").resolve())


def test_find_repos_stops_at_repo(tmp_path):
    """Once a .git dir is found, we should not descend further into that repo."""
    init_repo(tmp_path / "outer")
    # Create a fake repo inside outer (should be ignored because outer is already a repo)
    (tmp_path / "outer" / "subdir" / ".git").mkdir(parents=True)
    repos = find_repos(str(tmp_path), min_depth=1, max_depth=5)
    names = [r["name"] for r in repos]
    assert "outer" in names
    # The nested .git should not be discovered because we stop at outer
    assert "outer/subdir" not in names


def test_find_repos_nested_repos_at_different_levels(tmp_path):
    """Repos at various depths under the root should all be found."""
    init_repo(tmp_path / "a")  # depth 1
    init_repo(tmp_path / "b" / "c")  # depth 2
    init_repo(tmp_path / "d" / "e" / "f")  # depth 3
    repos = find_repos(str(tmp_path))
    names = [r["name"] for r in repos]
    assert "a" in names
    assert "b/c" in names
    assert "d/e/f" in names
    assert len(repos) == 3


# ---------------------------------------------------------------------------
# T-001 / T-080 — worktree .git file detection + broken pointer skipping
# ---------------------------------------------------------------------------


def test_find_repos_worktree(tmp_path):
    """A repo where .git is a file (worktree / submodule) is discovered."""
    main = tmp_path / "main"
    init_repo(main)
    # Simulate a worktree: .git is a file pointing to a real gitdir
    wt = tmp_path / "worktree-repo"
    wt.mkdir()
    (wt / ".git").write_text(f"gitdir: {main / '.git'}\n")
    repos = find_repos(str(tmp_path), min_depth=1, max_depth=2)
    names = [r["name"] for r in repos]
    assert "worktree-repo" in names


def test_find_repos_git_file_absolute_target(tmp_path):
    """A .git file with an absolute gitdir: path resolves correctly."""
    main = tmp_path / "main"
    init_repo(main)
    # Absolute target
    wt = tmp_path / "abs-wt"
    wt.mkdir()
    (wt / ".git").write_text(f"gitdir: {main.resolve() / '.git'}\n")
    repos = find_repos(str(tmp_path), min_depth=1, max_depth=2)
    names = [r["name"] for r in repos]
    assert "abs-wt" in names


def test_find_repos_git_file_relative_target(tmp_path):
    """A .git file with a relative gitdir: path resolves relative to the file."""
    main = tmp_path / "main"
    init_repo(main)
    wt = tmp_path / "rel-wt"
    wt.mkdir()
    # Relative target from the .git file's directory
    (wt / ".git").write_text("gitdir: ../main/.git\n")
    repos = find_repos(str(tmp_path), min_depth=1, max_depth=2)
    names = [r["name"] for r in repos]
    assert "rel-wt" in names


def test_find_repos_broken_git_file_skipped(tmp_path):
    """A .git file whose gitdir target does not exist is NOT collected (T-080)."""
    d = tmp_path / "broken"
    d.mkdir()
    (d / ".git").write_text("gitdir: /nonexistent/path/.git\n")
    repos = find_repos(str(tmp_path), min_depth=1, max_depth=2)
    names = [r["name"] for r in repos]
    assert "broken" not in names


def test_find_repos_malformed_git_file_skipped(tmp_path):
    """A .git file with no valid gitdir: line is skipped gracefully."""
    d = tmp_path / "malformed"
    d.mkdir()
    (d / ".git").write_text("not a gitdir pointer at all\n")
    repos = find_repos(str(tmp_path), min_depth=1, max_depth=2)
    names = [r["name"] for r in repos]
    assert "malformed" not in names


def test_scan_roots_multiple(tmp_path):
    d1 = tmp_path / "work"
    d2 = tmp_path / "personal"
    init_repo(d1 / "project-a")
    init_repo(d2 / "project-b")
    repos = scan_roots(
        [(str(d1), "Work"), (str(d2), "Personal")], min_depth=1, max_depth=2
    )
    assert len(repos) == 2
    # scan_roots now keys by repo path, not name — so two roots with
    # same-named children both appear.
    p1 = str(d1 / "project-a")
    p2 = str(d2 / "project-b")
    assert repos[p1]["root_label"] == "Work"
    assert repos[p2]["root_label"] == "Personal"
    assert repos[p1]["name"] == "project-a"
    assert repos[p2]["name"] == "project-b"


def test_scan_roots_dedup(tmp_path):
    """When two roots contain repos with the same name, both appear (keyed by path)."""
    d1 = tmp_path / "a"
    d2 = tmp_path / "b"
    init_repo(d1 / "shared")
    init_repo(d2 / "shared")
    repos = scan_roots([(str(d1), "A"), (str(d2), "B")], min_depth=1, max_depth=2)
    # Both roots contribute their own /shared dir; keyed by path so neither
    # shadows the other.
    p1 = str(d1 / "shared")
    p2 = str(d2 / "shared")
    assert len(repos) == 2
    assert p1 in repos
    assert p2 in repos
    assert repos[p1]["root_label"] == "A"
    assert repos[p2]["root_label"] == "B"


# ---------------------------------------------------------------------------
# T-021 — scan_roots caches default_branch on each repo record
# ---------------------------------------------------------------------------


def test_scan_roots_caches_default_branch(tmp_path):
    d = tmp_path / "work"
    init_repo(d / "project-a")
    init_repo(d / "project-b")
    repos = scan_roots([(str(d), "Work")], min_depth=1, max_depth=2)
    for repo in repos.values():
        assert "default_branch" in repo
        assert repo["default_branch"] == "main"


def test_scan_roots_reuses_cached_default_branch(tmp_path):
    """A second scan of the same repos doesn't re-probe default branches.

    The cross-scan probe cache (scanner._DEFAULT_BRANCH_CACHE) is what makes
    a rescan cheap — the 1-6 subprocess per-repo probe is the dominant cost.
    """
    from harbor import scanner as scanner_mod

    d = tmp_path / "work"
    init_repo(d / "project-a")
    init_repo(d / "project-b")
    with patch(
        "harbor.scanner.git_ops._default_branch",
        wraps=scanner_mod.git_ops._default_branch,
    ) as probe:
        scan_roots([(str(d), "Work")], min_depth=1, max_depth=2)
        first_calls = probe.call_count
        assert first_calls >= 1
        scan_roots([(str(d), "Work")], min_depth=1, max_depth=2)
        assert probe.call_count == first_calls  # served from cache


def test_default_branch_cache_reprobes_after_ttl(tmp_path):
    """Expired cache entries are re-probed on the next scan."""
    from harbor import scanner as scanner_mod

    d = tmp_path / "work"
    init_repo(d / "project-a")
    with patch(
        "harbor.scanner.git_ops._default_branch",
        wraps=scanner_mod.git_ops._default_branch,
    ) as probe:
        scan_roots([(str(d), "Work")], min_depth=1, max_depth=2)
        first_calls = probe.call_count
        # Age every cached entry past the TTL, then re-scan.  Entries are
        # timestamped with time.monotonic(), whose zero point is arbitrary
        # (e.g. time since boot) — not epoch time — so backdate relative to
        # the TTL instead of hardcoding 0.0, which some CI runners have not
        # been "up" long enough to still register as expired.
        expired_at = time.monotonic() - scanner_mod._DEFAULT_BRANCH_TTL - 1
        for key in list(scanner_mod._DEFAULT_BRANCH_CACHE):
            scanner_mod._DEFAULT_BRANCH_CACHE[key] = (expired_at, "main")
        scan_roots([(str(d), "Work")], min_depth=1, max_depth=2)
        assert probe.call_count > first_calls


def test_repo_status_uses_cached_default_branch(tmp_path):
    init_repo(tmp_path / "r")
    repo = {"name": "r", "path": str(tmp_path / "r"), "default_branch": "main"}
    status = repo_status(repo)
    assert status["is_main"] is True
    # Cached value is used even if it's non-standard
    repo["default_branch"] = "trunk"
    status2 = repo_status(repo)
    # Branch is actually "main", cached default is "trunk" → is_main False
    assert status2["is_main"] is False


def test_repo_status_cached_default_branch_miss(tmp_path):
    """If default_branch is not in the record, repo_status probes live."""
    init_repo(tmp_path / "r")
    repo = {"name": "r", "path": str(tmp_path / "r")}
    status = repo_status(repo)
    assert status["is_main"] is True


# ---------------------------------------------------------------------------
# T-020 — parse_porcelain_v2 parser unit tests
# ---------------------------------------------------------------------------


def test_parse_porcelain_v2_normal_branch_with_upstream():
    text = (
        "# branch.oid abc123\n"
        "# branch.head main\n"
        "# branch.upstream origin/main\n"
        "# branch.ab +2 -3\n"
        "1 .M N... 100644 100644 100644 abc def file.py\n"
    )
    r = parse_porcelain_v2(text)
    assert r["branch"] == "main"
    assert r["detached"] is False
    assert r["ahead"] == 2
    assert r["behind"] == 3
    assert r["dirty"] is True


def test_parse_porcelain_v2_unborn_branch():
    """Empty repo: oid is (initial), no branch.ab line."""
    text = "# branch.oid (initial)\n# branch.head main\n"
    r = parse_porcelain_v2(text)
    assert r["branch"] == "main"
    assert r["detached"] is False
    assert r["ahead"] is None
    assert r["behind"] is None
    assert r["dirty"] is False


def test_parse_porcelain_v2_detached_head():
    text = "# branch.oid abc123\n# branch.head (detached)\n"
    r = parse_porcelain_v2(text)
    assert r["branch"] == ""
    assert r["detached"] is True
    assert r["ahead"] is None
    assert r["behind"] is None


def test_parse_porcelain_v2_no_upstream():
    """Normal branch but no upstream configured → no branch.ab line."""
    text = "# branch.oid abc123\n# branch.head feature\n"
    r = parse_porcelain_v2(text)
    assert r["branch"] == "feature"
    assert r["detached"] is False
    assert r["ahead"] is None
    assert r["behind"] is None


def test_parse_porcelain_v2_dirty_variants():
    """Dirty tracks 1, 2, and u entries; ? (untracked) does NOT make dirty."""
    text = (
        "1 .M N... 100644 100644 100644 a b tracked.py\n? untracked.py\n! ignored.py\n"
    )
    r = parse_porcelain_v2(text)
    assert r["dirty"] is True

    r2 = parse_porcelain_v2("? new.txt\n? another.txt\n")
    assert r2["dirty"] is False


def test_repo_status_parity_with_legacy(tmp_path):
    """New porcelain=v2 implementation should match legacy semantics for
    the key fields (branch, dirty, detached, is_main)."""
    import subprocess

    init_repo(tmp_path / "r")
    repo = {"name": "r", "path": str(tmp_path / "r")}

    # Clean state
    status = repo_status(repo)
    assert status["dirty"] is False
    assert status["branch"] == "main"
    assert status["detached"] is False
    assert status["is_main"] is True

    # Make it dirty
    (tmp_path / "r" / "README.md").write_text("modified")
    status = repo_status(repo)
    assert status["dirty"] is True

    # Detach HEAD
    subprocess.run(
        ["git", "-C", str(tmp_path / "r"), "checkout", "--detach"],
        check=True,
        capture_output=True,
    )
    status = repo_status(repo)
    assert status["detached"] is True
    assert status["branch"] == ""


# ---------------------------------------------------------------------------
# Git operations
# ---------------------------------------------------------------------------


def test_repo_status_clean(tmp_path):
    init_repo(tmp_path / "clean")
    repo = {"name": "clean", "path": str(tmp_path / "clean")}
    status = repo_status(repo)
    assert status["dirty"] is False
    assert status["detached"] is False
    assert status["is_main"] is True
    assert status["branch"] == "main"


def test_repo_status_dirty_tracked(tmp_path):
    init_repo(tmp_path / "dirty")
    # Modify a tracked file — this must show as dirty
    (tmp_path / "dirty" / "README.md").write_text("modified")
    repo = {"name": "dirty", "path": str(tmp_path / "dirty")}
    status = repo_status(repo)
    assert status["dirty"] is True


def test_repo_status_clean_untracked(tmp_path):
    """Untracked files alone do NOT make the repo dirty (they show in diff preview)."""
    init_repo(tmp_path / "clean")
    (tmp_path / "clean" / "new.txt").write_text("hello")
    repo = {"name": "clean", "path": str(tmp_path / "clean")}
    status = repo_status(repo)
    assert status["dirty"] is False  # untracked ≠ dirty in git semantics


def test_repo_status_master_branch(tmp_path):
    init_repo(tmp_path / "master-repo", branch="master")
    repo = {"name": "master-repo", "path": str(tmp_path / "master-repo")}
    status = repo_status(repo)
    assert status["is_main"] is True
    assert status["branch"] == "master"


def test_do_action_unknown_repo():
    outcome = do_action("nonexistent", "pull", {})
    assert isinstance(outcome, ActionOutcome)
    assert outcome.status == "not_found"
    assert outcome.ok is False


def test_do_action_unknown_action(tmp_path):
    init_repo(tmp_path / "r")
    path = str(tmp_path / "r")
    repos = {path: {"name": "r", "path": path}}
    outcome = do_action(path, "bogus", repos)
    assert outcome.status == "bad_request"


def test_do_action_pull_no_upstream(tmp_path):
    """Pull without an upstream is not an error — it just reports the failure."""
    init_repo(tmp_path / "r")
    path = str(tmp_path / "r")
    repos = {path: {"name": "r", "path": path}}
    outcome = do_action(path, "pull", repos)
    # Pull skipped or failed — no upstream configured.
    assert outcome.status in ("ok", "skipped")
    assert (
        "upstream" in outcome.output.lower()
        or "no remote" in outcome.output.lower()
        or not outcome.ok
    )


def test_do_action_stash(tmp_path):
    init_repo(tmp_path / "r")
    (tmp_path / "r" / "dirty.txt").write_text("unstaged")
    path = str(tmp_path / "r")
    repos = {path: {"name": "r", "path": path}}
    outcome = do_action(path, "stash", repos)
    assert outcome.ok is True
    # After stash the repo should be clean
    status = repo_status(repos[path])
    assert status["dirty"] is False


def test_do_action_discard(tmp_path):
    init_repo(tmp_path / "r")
    (tmp_path / "r" / "junk.txt").write_text("to be discarded")
    path = str(tmp_path / "r")
    repos = {path: {"name": "r", "path": path}}
    outcome = do_action(path, "discard", repos)
    assert outcome.ok is True
    # Stash-based discard removes the file from the working tree but keeps it
    # recoverable on the stash list (--include-untracked via ``-u``).
    assert not (tmp_path / "r" / "junk.txt").exists()
    stash_list = subprocess.run(
        ["git", "-C", str(tmp_path / "r"), "stash", "list"],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    assert "harbor:discard" in stash_list


def test_do_action_checkout_main(tmp_path):
    init_repo(tmp_path / "r")
    # Create a feature branch
    subprocess.run(
        ["git", "-C", str(tmp_path / "r"), "checkout", "-b", "feature"],
        check=True,
        capture_output=True,
    )
    path = str(tmp_path / "r")
    repos = {path: {"name": "r", "path": path}}
    outcome = do_action(path, "checkout-main", repos)
    assert outcome.ok is True
    # Verify we're back on main
    status = repo_status(repos[path])
    assert status["branch"] == "main"


def test_run_git():
    with tempfile.TemporaryDirectory() as d:
        init_repo(Path(d))
        rc, out, _ = run_git(d, "rev-parse", "--abbrev-ref", "HEAD")
        assert rc == 0
        assert out.strip() == "main"


def test_run_git_disables_interactive_prompts():
    """T-013: every git subprocess runs with GIT_TERMINAL_PROMPT=0."""
    import harbor.git as git_mod

    with tempfile.TemporaryDirectory() as d:
        init_repo(Path(d))
        captured = {}

        class FakeProc:
            returncode = 0

            def communicate(self, timeout=None):
                return "main", ""

        def fake_popen(cmd, **kwargs):
            captured.update(kwargs)
            captured["cmd"] = cmd
            return FakeProc()

        with patch.object(git_mod.subprocess, "Popen", side_effect=fake_popen):
            rc, _out, _ = run_git(d, "rev-parse", "--abbrev-ref", "HEAD")

    assert rc == 0
    env = captured.get("env", {})
    assert env.get("GIT_TERMINAL_PROMPT") == "0"
    assert env.get("GCM_INTERACTIVE") == "never"
    # Optional locks off is what keeps status polling from ever creating
    # .git/index.lock (see test below).
    assert env.get("GIT_OPTIONAL_LOCKS") == "0"


def test_read_only_polling_never_creates_index_lock(tmp_path):
    """`git status` must not take the index lock, even when it has work to do.

    A poller that is killed while holding that lock leaves a 0-byte
    .git/index.lock behind, and every later `git pull` then fails with
    "Unable to create '.../index.lock': File exists" until it is removed by
    hand.  GIT_OPTIONAL_LOCKS=0 is git's supported way to opt out: the index
    is still read, it is just never rewritten.
    """
    from harbor.git import _git_env

    repo = tmp_path / "r"
    init_repo(repo)
    # Make the stat cache stale so a default `git status` would rewrite the
    # index (and therefore take the lock).
    (repo / "README.md").write_text("# changed content")
    assert _git_env()["GIT_OPTIONAL_LOCKS"] == "0"

    before = (repo / ".git" / "index").stat().st_mtime_ns
    repo_status({"name": "r", "path": str(repo)})
    assert not (repo / ".git" / "index.lock").exists()
    assert (repo / ".git" / "index").stat().st_mtime_ns == before


@pytest.mark.skipif(os.name == "nt", reason="POSIX process groups only")
def test_run_git_timeout_stops_process_group_gracefully(monkeypatch):
    """A timed-out git command is SIGTERMed first, SIGKILLed only as a last resort.

    The graceful step is what lets git delete its own lock files;
    subprocess.run(timeout=...) would jump straight to SIGKILL and leave them.
    """
    import harbor.git as git_mod

    signals = []

    class HangingProc:
        pid = 4242

        def communicate(self, timeout=None):
            raise subprocess.TimeoutExpired(cmd="git", timeout=timeout)

    monkeypatch.setattr(git_mod.subprocess, "Popen", lambda *a, **kw: HangingProc())
    monkeypatch.setattr(git_mod.os, "killpg", lambda pid, sig: signals.append(sig))

    rc, _, err = run_git("/nonexistent", "status", timeout=0.01)

    assert rc is None
    assert "timed out after 0.01s" in err
    assert signals == [signal.SIGTERM, signal.SIGKILL]


# ---------------------------------------------------------------------------
# Stale index.lock self-healing
# ---------------------------------------------------------------------------


def _backdate(path, seconds):
    """Age *path* so the stale-lock reaper considers it debris."""
    old = time.time() - seconds
    os.utime(path, (old, old))


def test_clear_stale_index_lock_removes_old_empty_lock(tmp_path):
    from harbor.git import clear_stale_index_lock

    repo = tmp_path / "r"
    init_repo(repo)
    lock = repo / ".git" / "index.lock"
    lock.write_text("")
    _backdate(lock, 3600)

    assert clear_stale_index_lock(str(repo)) == str(lock)
    assert not lock.exists()


def test_clear_stale_index_lock_keeps_fresh_or_nonempty_lock(tmp_path):
    from harbor.git import clear_stale_index_lock

    repo = tmp_path / "r"
    init_repo(repo)
    lock = repo / ".git" / "index.lock"

    # Fresh: could belong to a git command running right now.
    lock.write_text("")
    assert clear_stale_index_lock(str(repo)) is None
    assert lock.exists()

    # Non-empty: git already wrote the new index into it, so it is not debris.
    lock.write_text("index payload")
    _backdate(lock, 3600)
    assert clear_stale_index_lock(str(repo)) is None
    assert lock.exists()

    # No lock at all is a no-op.
    lock.unlink()
    assert clear_stale_index_lock(str(repo)) is None


def test_clear_stale_index_lock_ignores_missing_repo(tmp_path):
    from harbor.git import clear_stale_index_lock

    assert clear_stale_index_lock(str(tmp_path / "not-a-repo")) is None


def test_pull_all_reaps_stale_index_lock(tmp_path):
    """A leftover index.lock must not make the batch pull fail forever."""
    import queue as queue_mod

    from harbor.git import pull_one

    _origin, seed, work = _make_origin_and_clones(tmp_path)
    (seed / "b.txt").write_text("two\n")
    subprocess.run(
        ["git", "-C", str(seed), "add", "."], check=True, capture_output=True
    )
    subprocess.run(
        ["git", "-C", str(seed), "commit", "-m", "c2"], check=True, capture_output=True
    )
    subprocess.run(
        ["git", "-C", str(seed), "push", "origin", "main"],
        check=True,
        capture_output=True,
    )

    lock = work / ".git" / "index.lock"
    lock.write_text("")
    _backdate(lock, 3600)

    q = queue_mod.Queue()
    pull_one({"name": "work", "path": str(work)}, q)
    events = []
    while not q.empty():
        events.append(q.get_nowait())

    outcome = [e for e in events if e.get("status") in ("success", "failed")]
    assert len(outcome) == 1
    assert outcome[0]["status"] == "success", outcome[0]
    assert "cleared stale index.lock" in outcome[0]["message"]
    assert not lock.exists()
    assert (work / "b.txt").exists()  # the fast-forward actually happened


def test_do_action_pull_reaps_stale_index_lock(tmp_path):
    """The single-card pull action heals the same debris."""
    from harbor.git import do_action

    _origin, _seed, work = _make_origin_and_clones(tmp_path)
    lock = work / ".git" / "index.lock"
    lock.write_text("")
    _backdate(lock, 3600)

    path = str(work)
    outcome = do_action(path, "pull", {path: {"name": "work", "path": path}})

    assert outcome.ok is True, outcome.output
    assert "cleared stale index.lock" in outcome.output
    assert not lock.exists()


# ---------------------------------------------------------------------------
# T-041 — diff truncation
# ---------------------------------------------------------------------------


def _make_repo_with_big_diff(tmp_path):
    init_repo(tmp_path / "r")
    # Write a big file so the diff exceeds the cap
    big = "x" * 100 + "\n"
    (tmp_path / "r" / "big.txt").write_text(big * 6000)  # ~600KB
    repos = {str(tmp_path / "r"): {"name": "r", "path": str(tmp_path / "r")}}
    return repos


def test_get_diff_small_not_truncated(tmp_path):
    init_repo(tmp_path / "r")
    # Modify a tracked file so `git diff HEAD` produces output
    (tmp_path / "r" / "README.md").write_text("modified content\n")
    repos = {str(tmp_path / "r"): {"name": "r", "path": str(tmp_path / "r")}}
    from harbor.git import get_diff

    result = get_diff(str(tmp_path / "r"), repos)
    assert result is not None
    assert result["truncated"] is False
    assert "README.md" in result["diff"]


def test_get_diff_truncates_large_diff(tmp_path):
    from harbor.git import get_diff

    init_repo(tmp_path / "r")
    # Modify tracked README to be huge (exceeds 512KB)
    big_line = "x" * 100 + "\n"
    (tmp_path / "r" / "README.md").write_text(big_line * 6000)  # ~600KB diff
    repos = {str(tmp_path / "r"): {"name": "r", "path": str(tmp_path / "r")}}
    result = get_diff(str(tmp_path / "r"), repos)
    assert result is not None
    assert result["truncated"] is True
    assert len(result["diff"].encode("utf-8")) <= 512 * 1024


def test_get_diff_untracked_handles_spaces_and_quotes(tmp_path):
    """Untracked filenames with spaces / quotes must come back raw, not C-quoted."""
    from harbor.git import get_diff

    init_repo(tmp_path / "r")
    (tmp_path / "r" / "two words.txt").write_text("x\n")
    (tmp_path / "r" / "weird%@#.txt").write_text("y\n")
    repos = {str(tmp_path / "r"): {"name": "r", "path": str(tmp_path / "r")}}
    result = get_diff(str(tmp_path / "r"), repos)
    assert result is not None
    untracked = set(result["untracked"])
    assert "two words.txt" in untracked
    assert "weird%@#.txt" in untracked


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------


def test_save_load_round_trip(tmp_path):
    """tomli_w produces valid TOML that tomllib can read back unchanged."""
    config_path = tmp_path / "config.toml"
    config = {
        "roots": [
            {"path": "~/work", "label": "Work"},
            {"path": "~/personal"},
            # Edge case: path with backslashes and quotes
            {"path": 'C:\\Users\\test "quotes"', "label": 'say "hi"'},
        ],
        "port": 9999,
        "min_depth": 1,
        "max_depth": 5,
    }
    save_config(str(config_path), config)
    loaded = load_config(str(config_path))
    assert loaded["port"] == 9999
    assert loaded["min_depth"] == 1
    assert loaded["max_depth"] == 5
    assert len(loaded["roots"]) == 3
    assert loaded["roots"][0]["path"] == "~/work"
    assert loaded["roots"][0]["label"] == "Work"
    assert loaded["roots"][2]["path"] == 'C:\\Users\\test "quotes"'
    assert loaded["roots"][2]["label"] == 'say "hi"'


def test_load_config_degrades_on_oserror(tmp_path, monkeypatch):
    """An unreadable config file (e.g. permissions) must not crash startup."""
    import builtins

    from harbor import config as config_mod

    target = tmp_path / "config.toml"

    def _raising_open(*args, **kwargs):
        raise PermissionError(13, "Permission denied")

    monkeypatch.setattr(builtins, "open", _raising_open)
    assert config_mod.load_config(str(target)) is None


def test_resolve_int_setting_validates(monkeypatch):
    """resolve_int_setting rejects non-numeric / out-of-range inputs cleanly."""
    from harbor.config import resolve_int_setting

    # Non-numeric env value -> clear ValueError, not a raw traceback.
    monkeypatch.setenv("HARBOR_PORT", "abc")
    with pytest.raises(ValueError):
        resolve_int_setting(None, "HARBOR_PORT", "port", {}, 8765, 1, 65535, "port")
    # Out of valid port range.
    monkeypatch.setenv("HARBOR_PORT", "99999")
    with pytest.raises(ValueError):
        resolve_int_setting(None, "HARBOR_PORT", "port", {}, 8765, 1, 65535, "port")
    # Valid env value.
    monkeypatch.setenv("HARBOR_PORT", "8080")
    assert (
        resolve_int_setting(None, "HARBOR_PORT", "port", {}, 8765, 1, 65535, "port")
        == 8080
    )
    # CLI value wins over a bad / ignored env string.
    monkeypatch.setenv("HARBOR_PORT", "abc")
    assert (
        resolve_int_setting(7000, "HARBOR_PORT", "port", {}, 8765, 1, 65535, "port")
        == 7000
    )


def test_save_and_load_config(tmp_path):
    config_path = tmp_path / "config.toml"
    config = {
        "roots": [{"path": "~/work", "label": "Work"}, {"path": "~/personal"}],
        "port": 9999,
        "min_depth": 1,
    }
    save_config(str(config_path), config)
    loaded = load_config(str(config_path))
    assert loaded["port"] == 9999
    assert loaded["min_depth"] == 1
    assert len(loaded["roots"]) == 2
    assert loaded["roots"][0]["path"] == "~/work"
    assert loaded["roots"][0]["label"] == "Work"
    assert loaded["roots"][1]["path"] == "~/personal"


def test_migrate_legacy_config(tmp_path, monkeypatch):
    """Legacy config at ~/.config/harbor/config.toml is migrated to the platformdirs path."""
    from harbor import config as config_mod

    # Set up a fake legacy dir and a fake new config path
    legacy_dir = tmp_path / "legacy" / "harbor"
    legacy_dir.mkdir(parents=True)
    legacy_path = legacy_dir / "config.toml"
    legacy_path.write_text("port = 4242\nmin_depth = 2\n")

    new_dir = tmp_path / "new" / "harbor"
    new_path = new_dir / "config.toml"

    monkeypatch.setattr(config_mod, "_LEGACY_CONFIG_PATH", legacy_path)
    monkeypatch.setattr(config_mod, "CONFIG_PATH", new_path)
    monkeypatch.setattr(config_mod, "CONFIG_DIR", new_dir)

    # load_config from the new path should auto-migrate
    loaded = load_config(str(new_path))
    assert loaded is not None
    assert loaded["port"] == 4242
    assert loaded["min_depth"] == 2

    # New file exists, legacy file is gone, backup remains
    assert new_path.is_file()
    assert not legacy_path.is_file()
    assert legacy_path.with_suffix(".bak").is_file()


def test_migrate_legacy_noop_when_no_legacy(tmp_path, monkeypatch):
    """If no legacy config exists, load_config just returns None."""
    from harbor import config as config_mod

    new_dir = tmp_path / "new" / "harbor"
    new_path = new_dir / "config.toml"
    legacy_dir = tmp_path / "nonexistent"
    legacy_path = legacy_dir / "config.toml"

    monkeypatch.setattr(config_mod, "_LEGACY_CONFIG_PATH", legacy_path)
    monkeypatch.setattr(config_mod, "CONFIG_PATH", new_path)

    loaded = load_config(str(new_path))
    assert loaded is None
    assert not new_path.is_file()


def test_resolve_roots_no_args_uses_config_roots():
    """No CLI args, but config has saved roots → use the config roots."""
    config = {"roots": [{"path": "/a", "label": "A"}, {"path": "/b", "label": "B"}]}
    roots = resolve_roots([], config)
    assert roots == [("/a", "A"), ("/b", "B")]


def test_resolve_roots_no_args_no_config_roots_uses_cwd():
    """No CLI args, config present but no roots saved → current directory."""
    config = {"roots": []}
    roots = resolve_roots([], config)
    assert len(roots) == 1
    assert roots[0][0] == os.getcwd()


def test_resolve_roots_cli_paths():
    """CLI paths are used as-is; config is ignored."""
    config = {"roots": [{"path": "/a", "label": "A"}]}
    roots = resolve_roots(["/x", "/y"], config)
    assert len(roots) == 2
    assert roots[0][0] == "/x"
    assert roots[1][0] == "/y"


def test_resolve_roots_fallback():
    """No args, no config → current directory."""
    roots = resolve_roots([], None)
    assert len(roots) == 1
    assert roots[0][0] == os.getcwd()


def test_resolve_roots_explicit_fallback_overrides_cwd(tmp_path):
    """A caller that chdir'd away can supply the original directory.

    The daemon chdir's to ``/``; without this the cwd fallback would scan the
    entire filesystem.
    """
    roots = resolve_roots([], None, fallback=str(tmp_path))
    assert roots == [(str(tmp_path), tmp_path.name)]


# ---------------------------------------------------------------------------
# __main__ — port-in-use error handling
# ---------------------------------------------------------------------------


def test_create_server_port_in_use_exits_with_friendly_message(caplog):
    """When the port is already in use, _create_server exits with code 1
    and logs a helpful error message."""
    # Simulate "Address already in use" OSError (errno 48 on macOS/Linux)
    with patch("harbor.__main__.http.server.ThreadingHTTPServer") as mock_cls:
        mock_cls.side_effect = OSError(48, "Address already in use")
        with pytest.raises(SystemExit) as exc_info:
            _create_server(8765)
        assert exc_info.value.code == 1

    assert "Port 8765 is already in use" in caplog.text
    assert "harbor --port <number>" in caplog.text
    # The "who owns this port?" hint has to match the platform's tooling.
    if os.name == "nt":
        assert "netstat -ano | findstr :8765" in caplog.text
    else:
        assert "lsof -i :8765" in caplog.text


def test_create_server_port_in_use_by_message_text(caplog):
    """Some platforms may set errno differently but include the message text."""
    with patch("harbor.__main__.http.server.ThreadingHTTPServer") as mock_cls:
        mock_cls.side_effect = OSError(99, "Address already in use")
        with pytest.raises(SystemExit) as exc_info:
            _create_server(8765)
        assert exc_info.value.code == 1

    assert "Port 8765 is already in use" in caplog.text


@pytest.mark.parametrize(
    ("errno_value", "message"),
    [
        # Windows: WSAEADDRINUSE — "Only one usage of each socket address ..."
        (10048, "Only one usage of each socket address is normally permitted"),
        # Windows: WSAEACCES — port in an excluded range / held exclusively.
        # Seen on GitHub's Windows runners when a second bind hits a busy port.
        (
            10013,
            "An attempt was made to access a socket in a way forbidden by its "
            "access permissions",
        ),
    ],
)
def test_create_server_windows_port_errors_exit_friendly(caplog, errno_value, message):
    """Windows errno values for "port unavailable" must not leak a traceback.

    ``_create_server`` used to special-case errno 48 (macOS) plus the POSIX
    message text only, so a busy port on Windows raised PermissionError out of
    ``harbor serve`` instead of the friendly "pick another port" error.
    """
    with patch("harbor.__main__.http.server.ThreadingHTTPServer") as mock_cls:
        mock_cls.side_effect = OSError(errno_value, message)
        with pytest.raises(SystemExit) as exc_info:
            _create_server(8765)
        assert exc_info.value.code == 1

    assert "Port 8765 is already in use" in caplog.text


def test_create_server_winerror_is_recognised(caplog):
    """On Windows the socket code can land in ``winerror``, not ``errno``."""
    err = OSError(22, "Invalid argument")
    err.winerror = 10048  # type: ignore[attr-defined]

    with patch("harbor.__main__.http.server.ThreadingHTTPServer") as mock_cls:
        mock_cls.side_effect = err
        with pytest.raises(SystemExit) as exc_info:
            _create_server(8765)
        assert exc_info.value.code == 1

    assert "Port 8765 is already in use" in caplog.text


def test_create_server_other_oserror_is_raised():
    """Unrelated OSErrors should bubble up unchanged."""
    with patch("harbor.__main__.http.server.ThreadingHTTPServer") as mock_cls:
        mock_cls.side_effect = OSError(13, "Permission denied")
        with pytest.raises(OSError) as exc_info:
            _create_server(80)
        assert exc_info.value.errno == 13


def test_create_server_success():
    """Happy path: server is created and returned."""
    with patch("harbor.__main__.http.server.ThreadingHTTPServer") as mock_cls:
        mock_server = mock_cls.return_value
        result = _create_server(8765)
        assert result is mock_server
        mock_cls.assert_called_once_with(("127.0.0.1", 8765), Handler)


# ---------------------------------------------------------------------------
# T-030 — HarborApp dataclass
# ---------------------------------------------------------------------------


def test_app_state_defaults():
    from harbor.state import HarborApp

    state = HarborApp()
    assert state.repos == {}
    assert state.config_path == ""
    assert state.min_depth == 1
    assert state.max_depth == 5
    assert state.cli_min_depth is None
    assert state.cli_max_depth is None
    assert state.auth_token is None
    assert state.session_secret is None
    assert state.jobs == {}
    assert state.login_failures == {}


def test_app_state_is_independent():
    """Two HarborApp instances don't share mutable defaults."""
    from harbor.state import HarborApp

    a = HarborApp()
    b = HarborApp()
    a.repos["/x"] = {"name": "x"}
    a.jobs["j"] = {"queue": object(), "created": 0.0}
    a.login_failures["127.0.0.1"] = [1.0]
    assert b.repos == {}
    assert b.jobs == {}
    assert b.login_failures == {}


# ---------------------------------------------------------------------------
# T-031 — Repo dataclass + safe_pull_check
# ---------------------------------------------------------------------------


def test_repo_dataclass_as_dict(tmp_path):
    from harbor.git import Repo

    repo = Repo(name="myrepo", path=str(tmp_path), root_label="work")
    d = repo.as_dict()
    assert d["name"] == "myrepo"
    assert d["path"] == str(tmp_path)
    assert d["root_label"] == "work"


def test_repo_status_accepts_dataclass(tmp_path):
    from harbor.git import Repo, repo_status

    init_repo(tmp_path / "r")
    repo = Repo(name="r", path=str(tmp_path / "r"), root_label="test")
    status = repo_status(repo)
    assert status["name"] == "r"
    assert status["root_label"] == "test"
    assert "branch" in status


def test_safe_pull_check_clean_repo(tmp_path):
    from harbor.git import safe_pull_check

    init_repo(tmp_path / "r")
    can, reason = safe_pull_check(str(tmp_path / "r"))
    assert can is True
    assert reason == ""


def test_safe_pull_check_dirty_repo(tmp_path):
    from harbor.git import safe_pull_check

    init_repo(tmp_path / "r")
    # Modify a tracked file (init_repo creates README.md)
    (tmp_path / "r" / "README.md").write_text("modified\n")
    can, reason = safe_pull_check(str(tmp_path / "r"))
    assert can is False
    assert "uncommitted changes" in reason


def test_safe_pull_check_detached(tmp_path):
    from harbor.git import safe_pull_check

    init_repo(tmp_path / "r")
    subprocess.run(
        ["git", "-C", str(tmp_path / "r"), "checkout", "--detach", "HEAD"],
        capture_output=True,
        check=True,
    )
    can, reason = safe_pull_check(str(tmp_path / "r"))
    assert can is False
    assert "detached" in reason


def test_do_action_returns_action_outcome(tmp_path):
    from harbor.git import ActionOutcome

    outcome = do_action("nonexistent", "pull", {})
    assert isinstance(outcome, ActionOutcome)
    assert outcome.status == "not_found"
    assert outcome.ok is False


def test_do_action_outcome_as_dict(tmp_path):
    init_repo(tmp_path / "r")
    path = str(tmp_path / "r")
    repos = {path: {"name": "r", "path": path}}
    outcome = do_action(path, "stash", repos)
    d = outcome.as_dict()
    assert "ok" in d
    assert "output" in d
    assert isinstance(d["ok"], bool)


# ---------------------------------------------------------------------------
# Remote fetch (refresh must see upstream commits)
# ---------------------------------------------------------------------------


def _make_origin_and_clones(tmp_path, name="origin.git"):
    """Create a bare origin, a seed clone that can push, and a work clone."""
    origin = tmp_path / name
    subprocess.run(
        ["git", "init", "--bare", "-b", "main", str(origin)],
        check=True,
        capture_output=True,
    )
    seed = tmp_path / "seed"
    subprocess.run(
        ["git", "clone", str(origin), str(seed)], check=True, capture_output=True
    )
    # Repo-local identity so the test does not depend on the machine's global
    # git config (CI runners/fresh machines have none, and `commit` would fail).
    for key, value in (("user.email", "t@t"), ("user.name", "T")):
        subprocess.run(
            ["git", "-C", str(seed), "config", key, value],
            check=True,
            capture_output=True,
        )
    (seed / "a.txt").write_text("one\n")
    subprocess.run(
        ["git", "-C", str(seed), "add", "."], check=True, capture_output=True
    )
    subprocess.run(
        ["git", "-C", str(seed), "commit", "-m", "c1"], check=True, capture_output=True
    )
    subprocess.run(
        ["git", "-C", str(seed), "push", "-u", "origin", "main"],
        check=True,
        capture_output=True,
    )
    work = tmp_path / "work"
    subprocess.run(
        ["git", "clone", str(origin), str(work)], check=True, capture_output=True
    )
    return origin, seed, work


def test_fetch_repos_updates_remote_tracking_refs(tmp_path):
    """fetch_repos makes new upstream commits visible to repo_status.

    This is the core of the refresh fix: `git status --branch` only knows
    about the *local* remote-tracking refs, so without fetching, a repo whose
    remote moved ahead still looked up to date in the dashboard.
    """
    _, seed, work = _make_origin_and_clones(tmp_path)
    repo = {"name": "work", "path": str(work)}

    assert repo_status(repo)["behind"] == 0  # clone is up to date

    # A new commit lands upstream; the local clone does not know about it yet.
    (seed / "a.txt").write_text("one\ntwo\n")
    subprocess.run(
        ["git", "-C", str(seed), "commit", "-am", "c2"], check=True, capture_output=True
    )
    subprocess.run(["git", "-C", str(seed), "push"], check=True, capture_output=True)
    assert repo_status(repo)["behind"] == 0  # stale local refs — the bug

    failures = fetch_repos({"work": repo})
    assert failures == []
    assert repo_status(repo)["behind"] == 1  # now the dashboard can see it


def _git(cwd, *args):
    return subprocess.run(
        ["git", "-C", str(cwd), *args], check=True, capture_output=True, text=True
    ).stdout


def _has_ref(repo, ref):
    return (
        subprocess.run(
            ["git", "-C", str(repo), "rev-parse", "--verify", "--quiet", ref],
            capture_output=True,
        ).returncode
        == 0
    )


def _push_branch(seed, name):
    _git(seed, "checkout", "-q", "-b", name)
    (seed / f"{name.replace('/', '_')}.txt").write_text(name)
    _git(seed, "add", ".")
    _git(seed, "commit", "-q", "-m", name)
    _git(seed, "push", "-q", "origin", name)
    _git(seed, "checkout", "-q", "main")


def test_fetch_only_pulls_upstream_and_default_branch(tmp_path):
    """Unrelated remote branches are not fetched (they made big repos time out)."""
    _, seed, work = _make_origin_and_clones(tmp_path)
    _push_branch(seed, "feat/other")  # pushed after the clone: work has never seen it
    _git(work, "checkout", "-q", "-b", "mine")
    _push_branch(seed, "mine")
    # work has never fetched origin/mine, so wire the upstream by config.
    _git(work, "config", "branch.mine.remote", "origin")
    _git(work, "config", "branch.mine.merge", "refs/heads/mine")
    (seed / "a.txt").write_text("one\nnew\n")
    _git(seed, "commit", "-qam", "c2")
    _git(seed, "push", "-q", "origin", "main")

    assert fetch_repos({"work": {"name": "work", "path": str(work)}}) == []

    assert _has_ref(work, "refs/remotes/origin/mine")  # current branch's upstream
    assert _git(work, "rev-parse", "origin/main") == _git(seed, "rev-parse", "main")
    assert not _has_ref(work, "refs/remotes/origin/feat/other")  # not needed


def test_fetch_survives_upstream_deleted_on_remote(tmp_path):
    """A merged-and-deleted feature branch must not stop main from refreshing."""
    origin, seed, work = _make_origin_and_clones(tmp_path)
    _push_branch(seed, "gone")
    _git(work, "fetch", "-q", "origin")
    _git(work, "checkout", "-q", "-b", "gone", "--track", "origin/gone")
    _git(origin, "branch", "-q", "-D", "gone")
    (seed / "a.txt").write_text("one\nnew\n")
    _git(seed, "commit", "-qam", "c2")
    _git(seed, "push", "-q", "origin", "main")

    assert fetch_repos({"work": {"name": "work", "path": str(work)}}) == []
    assert _git(work, "rev-parse", "origin/main") == _git(seed, "rev-parse", "main")


def test_pull_ff_only_fast_forwards_without_fetching_other_branches(tmp_path):
    from harbor.git import pull_ff_only

    _, seed, work = _make_origin_and_clones(tmp_path)
    _push_branch(seed, "feat/other")
    (seed / "b.txt").write_text("two")
    _git(seed, "add", ".")
    _git(seed, "commit", "-qm", "c2")
    _git(seed, "push", "-q", "origin", "main")

    rc, _, err = pull_ff_only(str(work))

    assert rc == 0, err
    assert (work / "b.txt").exists()
    assert not _has_ref(work, "refs/remotes/origin/feat/other")


def test_pull_ff_only_refuses_diverged_branch(tmp_path):
    from harbor.git import pull_ff_only

    _, seed, work = _make_origin_and_clones(tmp_path)
    for key, value in (("user.email", "t@t"), ("user.name", "T")):
        _git(work, "config", key, value)
    (work / "local.txt").write_text("local")
    _git(work, "add", ".")
    _git(work, "commit", "-qm", "local")
    (seed / "b.txt").write_text("remote")
    _git(seed, "add", ".")
    _git(seed, "commit", "-qm", "remote")
    _git(seed, "push", "-q", "origin", "main")

    rc, _, _ = pull_ff_only(str(work))

    assert rc != 0  # --ff-only semantics preserved
    assert not (work / "b.txt").exists()


def test_fetch_repos_reports_failures_without_raising(tmp_path):
    """A broken remote is reported, never raised."""
    plain = tmp_path / "plain"
    plain.mkdir()
    subprocess.run(["git", "init", str(plain)], check=True, capture_output=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(plain),
            "remote",
            "add",
            "origin",
            str(tmp_path / "gone.git"),
        ],
        check=True,
        capture_output=True,
    )
    repo = {"name": "plain", "path": str(plain)}

    failures = fetch_repos({"plain": repo})
    assert len(failures) == 1
    assert str(plain) in failures[0]


def test_fetch_remote_returns_error_for_broken_path(tmp_path):
    """fetch_remote degrades a failed git command to an error string."""
    assert fetch_remote(str(tmp_path / "does-not-exist")) is not None


def test_fetch_repos_empty_dict():
    assert fetch_repos({}) == []


def test_fetch_repos_respects_overall_budget(monkeypatch):
    """A dead network must not hold the refresh for N/workers * timeout."""
    import harbor.git as git_mod

    def slow(path, timeout=None):
        time.sleep(0.4)
        return None

    monkeypatch.setattr(git_mod, "fetch_remote", slow)
    repos = {str(i): {"name": str(i), "path": str(i)} for i in range(20)}
    started = time.monotonic()
    failures = fetch_repos(repos, budget=0.15)
    elapsed = time.monotonic() - started
    assert elapsed < 5, f"overall fetch budget ignored; took {elapsed:.1f}s"
    assert any("budget" in failure for failure in failures)


def test_fetch_repos_waits_for_started_fetches_after_budget(monkeypatch):
    """The budget stops waiting for results; it must not release a live fetch.

    A `git fetch` that already started keeps holding remote ref locks after
    ``fetch_repos`` gives up on it, so a pull allowed to start now would hit
    exactly the ref-lock failure the fetch/pull interlock exists to prevent.
    """
    import threading

    import harbor.git as git_mod

    started = threading.Event()
    release = threading.Event()
    finished = threading.Event()

    def slow(path, timeout=None):
        started.set()
        release.wait(5)
        finished.set()
        return None

    monkeypatch.setattr(git_mod, "fetch_remote", slow)
    results: list[list[str]] = []
    t = threading.Thread(
        target=lambda: results.append(
            fetch_repos({"r": {"name": "r", "path": "/r"}}, timeout=5, budget=0.05)
        )
    )
    t.start()
    try:
        assert started.wait(2)
        # The budget expired, but the fetch is still running.
        time.sleep(0.2)
        assert t.is_alive(), "fetch_repos returned while a fetch was still running"
        assert finished.is_set() is False
    finally:
        release.set()
    t.join(5)
    assert finished.is_set()
    assert results and any("budget" in failure for failure in results[0])


def test_fetch_repos_tolerates_malformed_records():
    """A record without a path is reported, never raised."""
    failures = fetch_repos({"bad": {"name": "no-path"}})
    assert len(failures) == 1
    assert "invalid repo record" in failures[0]


def test_get_repos_status_tolerates_shutdown_executor(monkeypatch):
    """A daemon refresher racing interpreter shutdown must not log a traceback.

    concurrent.futures tears the module-level executor down before daemon
    threads are stopped, so a late status pass raises RuntimeError from
    ``submit``.  There is nothing useful to compute while exiting.
    """
    import harbor.git as git_mod

    class _DeadExecutor:
        def map(self, *args, **kwargs):
            raise RuntimeError("cannot schedule new futures after shutdown")

    monkeypatch.setattr(git_mod, "_EXECUTOR", _DeadExecutor())
    assert git_mod.get_repos_status({"r": {"name": "r", "path": "/r"}}) is None
