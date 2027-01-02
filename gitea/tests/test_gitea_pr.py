"""Unit tests for `gitea_pr.py` (REQ-005..REQ-009, REQ-012).

Every HTTP scenario runs against a real local server (`ThreadingHTTPServer` on
127.0.0.1, port 0) whose request log is the evidence: which calls were made,
in what order, and with which `Authorization` header. Every scenario also runs
the secrecy check: the sentinel token must reach the server's
`Authorization` header and appear nowhere else.
"""

from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import io
import json
import os
from pathlib import Path
import pickle
import socket
import stat
import subprocess
import sys
import threading
import time
from typing import Callable, Dict, Iterator, Tuple
import urllib.parse

import pytest

# Not a conftest.py: the shared CI run collects every pack's tests together, and
# runtime-herdr-core's tests `from conftest import ...` their own conftest.
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "assets" / "scripts"))

import gitea_pr  # noqa: E402


SENTINEL = "SENTINEL-7f3a9c-do-not-leak"
PACK_DIR = Path(__file__).resolve().parents[1]
SCRIPT = PACK_DIR / "assets" / "scripts" / "gitea_pr.py"
OWNER, REPO = "acme", "demo-app"
PULLS = f"/api/v1/repos/{OWNER}/{REPO}/pulls"
LABELS = f"/api/v1/repos/{OWNER}/{REPO}/labels"


def issue_labels(number: int) -> str:
    return f"/api/v1/repos/{OWNER}/{REPO}/issues/{number}/labels"


# --------------------------------------------------------------------------
# fake Gitea


@dataclass
class Logged:
    method: str
    path: str
    query: dict[str, str]
    headers: dict[str, str]
    body: object


Responder = Callable[[str, str, Dict, object], Tuple[int, object, Dict]]


@dataclass
class FakeGitea:
    responder: Responder
    log: list[Logged] = field(default_factory=list)
    url: str = ""


@contextmanager
def fake_gitea(responder: Responder) -> Iterator[FakeGitea]:
    fake = FakeGitea(responder)

    class Handler(BaseHTTPRequestHandler):
        def _handle(self) -> None:
            parts = urllib.parse.urlsplit(self.path)
            length = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(length) if length else b""
            body = json.loads(raw) if raw else None
            query = dict(urllib.parse.parse_qsl(parts.query))
            fake.log.append(Logged(self.command, parts.path, query, dict(self.headers.items()), body))
            status, payload, headers = fake.responder(self.command, parts.path, query, body)
            if isinstance(payload, bytes):
                data = payload
            else:
                data = json.dumps(payload).encode() if payload is not None else b""
            self.send_response(status)
            for key, value in headers.items():
                self.send_header(key, value)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        do_GET = do_POST = do_PATCH = _handle

        def log_message(self, *args) -> None:  # keep test output quiet
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    fake.url = f"http://127.0.0.1:{server.server_address[1]}"
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield fake
    finally:
        server.shutdown()
        server.server_close()


def pr_json(
    number: int,
    head: str = "feature",
    base: str = "main",
    full_name: str = f"{OWNER}/{REPO}",
    labels: list[dict] | None = None,
    body: object = "Already described.\n",
) -> dict:
    return {
        "number": number,
        "state": "open",
        "body": body,
        "html_url": f"http://gitea.test/{OWNER}/{REPO}/pulls/{number}",
        "head": {"ref": head, "repo_id": 1, "repo": {"full_name": full_name}},
        "base": {"ref": base, "repo_id": 1, "repo": {"full_name": f"{OWNER}/{REPO}"}},
        "labels": labels or [],
    }


def label_json(label_id: int, name: str) -> dict:
    return {"id": label_id, "name": name, "color": "00aabb"}


RELEASE_LABELS = [label_json(11, "release:major"), label_json(12, "release:minor"), label_json(13, "release:patch")]


def scripted(
    lists: list[list],
    post: tuple[int, object] = (201, pr_json(7)),
    status_for_get: int = 200,
    patch: tuple[int, object] = (201, pr_json(5)),
) -> Responder:
    """GET pulls returns the next list in `lists` (empty once exhausted); POST returns `post`.

    PATCH on one pull request returns `patch`.
    """
    pending = list(lists)

    def respond(method, path, query, body):
        if method == "PATCH" and path.startswith(f"{PULLS}/"):
            return patch[0], patch[1], {}
        if path != PULLS:
            return 404, {"message": "not found"}, {}
        if method == "GET":
            if status_for_get != 200:
                return status_for_get, {"message": f"status {status_for_get}"}, {}
            return 200, (pending.pop(0) if pending else []), {}
        return post[0], post[1], {}

    return respond


# --------------------------------------------------------------------------
# helpers


@dataclass
class Run:
    code: int
    out: str
    err: str

    @property
    def json(self) -> dict:
        return json.loads(self.out)

    @property
    def error(self) -> dict:
        return json.loads(self.err.strip().splitlines()[-1])


def no_git(args, cwd):
    return None


def token_file(tmp_path: Path, content: str = SENTINEL + "\n", mode: int = 0o600) -> Path:
    path = tmp_path / "gc-bot.token"
    path.write_text(content, encoding="utf-8")
    path.chmod(mode)
    return path


def run_main(argv: list[str], env: dict | None = None, git=no_git) -> Run:
    out, err = io.StringIO(), io.StringIO()
    code = gitea_pr.main(argv, env=env or {}, stdout=out, stderr=err, git=git)
    return Run(code, out.getvalue(), err.getvalue())


BODY_TEXT = "What changed, and why: `$HOME` stays as it is.\n\n- one\n"


def body_file(directory: Path, content: str = BODY_TEXT) -> Path:
    path = directory / "pr-body.md"
    path.write_text(content, encoding="utf-8")
    return path


def open_pr_argv(
    fake: FakeGitea, tok: Path, *extra: str, head: str = "feature", base: str = "main", with_body: bool = True
) -> list[str]:
    """Passes a body file, unless `extra` has its own `--body-file` or `with_body` is off."""
    if with_body and "--body-file" not in extra:
        extra = (*extra, "--body-file", str(body_file(tok.parent)))
    return [
        "open-pr",
        "--origin", f"{fake.url}/{OWNER}/{REPO}.git",
        "--head", head,
        "--base", base,
        "--title", "feat: widget",
        "--token-file", str(tok),
        *extra,
    ]


def assert_secret_kept(run: Run, fake: FakeGitea | None = None) -> None:
    """E14: the sentinel is only ever in the Authorization header."""
    assert SENTINEL not in run.out
    assert SENTINEL not in run.err
    if fake is not None:
        for entry in fake.log:
            assert entry.headers.get("Authorization") == f"token {SENTINEL}"
            assert SENTINEL not in entry.path
            assert SENTINEL not in json.dumps(entry.query)
            assert SENTINEL not in json.dumps(entry.body)
            others = {k: v for k, v in entry.headers.items() if k.lower() != "authorization"}
            assert SENTINEL not in json.dumps(others)


@pytest.fixture(autouse=True)
def _forget_secrets():
    gitea_pr._SECRETS.clear()
    yield
    gitea_pr._SECRETS.clear()


# --------------------------------------------------------------------------
# origin parsing (REQ-006, E4..E8)


@pytest.mark.parametrize(
    ("origin", "override", "expected"),
    [
        # E4
        ("https://192.0.2.10:3000/acme/demo-app.git", None, ("https://192.0.2.10:3000", "acme", "demo-app")),
        # E5
        ("http://192.0.2.10:3000/acme/demo-app/", None, ("http://192.0.2.10:3000", "acme", "demo-app")),
        # E6
        ("ssh://git@192.0.2.10:2222/acme/demo-app.git", "http://192.0.2.10:3000", ("http://192.0.2.10:3000", "acme", "demo-app")),
        ("https://gitea.example/acme/demo-app", None, ("https://gitea.example", "acme", "demo-app")),
        ("https://gitea.example/acme/demo-app.git/", None, ("https://gitea.example", "acme", "demo-app")),
        ("git@gitea.example:acme/demo-app.git", "https://gitea.example/", ("https://gitea.example", "acme", "demo-app")),
        ("ssh://gitea.example/acme/demo-app", "https://gitea.example", ("https://gitea.example", "acme", "demo-app")),
    ],
)
def test_origin_table(origin, override, expected) -> None:
    parsed = gitea_pr.parse_origin(origin)
    api_base = gitea_pr.resolve_api_base(parsed, override, {})
    assert (api_base, parsed.owner, parsed.repo) == expected


def test_e7_ssh_origin_without_override_fails_deterministically() -> None:
    parsed = gitea_pr.parse_origin("ssh://git@192.0.2.10:2222/acme/demo-app.git")
    assert (parsed.kind, parsed.host, parsed.port) == ("ssh", "192.0.2.10", 2222)
    with pytest.raises(gitea_pr.GiteaError) as raised:
        gitea_pr.resolve_api_base(parsed, None, {})
    assert raised.value.code == "origin_unsupported"
    assert "GC_GITEA_BASE_URL" in raised.value.message


def test_e8_scp_origin_parses_but_never_guesses_a_host() -> None:
    parsed = gitea_pr.parse_origin("git@github.com:kevinklaes/x.git")
    assert (parsed.kind, parsed.host, parsed.owner, parsed.repo) == ("ssh", "github.com", "kevinklaes", "x")
    with pytest.raises(gitea_pr.GiteaError) as raised:
        gitea_pr.resolve_api_base(parsed, None, {})
    assert raised.value.code == "origin_unsupported"


@pytest.mark.parametrize(
    "origin",
    [
        "",
        "ftp://host/acme/demo-app.git",
        "https://host/acme",
        "https://host/group/acme/demo-app.git",
        "https:///acme/demo-app.git",
        "https://host/acme/demo-app?x=1",
        "/srv/git/demo-app.git",
        "file:///srv/git/acme/demo-app.git",
    ],
)
def test_unsupported_origins(origin) -> None:
    with pytest.raises(gitea_pr.GiteaError) as raised:
        gitea_pr.parse_origin(origin)
    assert raised.value.code == "origin_unsupported"


def test_origin_credentials_are_redacted_in_errors() -> None:
    with pytest.raises(gitea_pr.GiteaError) as raised:
        gitea_pr.parse_origin(f"https://bot:{SENTINEL}@host/only-owner")
    assert SENTINEL not in str(raised.value)
    assert "***@host" in raised.value.message


def test_http_origin_credentials_are_ignored_for_the_base() -> None:
    parsed = gitea_pr.parse_origin(f"https://bot:{SENTINEL}@host:3000/acme/demo-app.git")
    assert gitea_pr.resolve_api_base(parsed, None, {}) == "https://host:3000"


def test_base_url_precedence_flag_then_env_then_origin() -> None:
    parsed = gitea_pr.parse_origin("https://derived:3000/acme/demo-app.git")
    env = {"GC_GITEA_BASE_URL": "http://from-env:3000/"}
    assert gitea_pr.resolve_api_base(parsed, "http://from-flag:3000", env) == "http://from-flag:3000"
    assert gitea_pr.resolve_api_base(parsed, None, env) == "http://from-env:3000"
    assert gitea_pr.resolve_api_base(parsed, None, {}) == "https://derived:3000"


@pytest.mark.parametrize("bad", ["gitea.example", "ftp://gitea.example", "https://u:p@gitea.example", "https://g/?q=1"])
def test_invalid_base_url_override(bad) -> None:
    parsed = gitea_pr.parse_origin("https://derived/acme/demo-app.git")
    with pytest.raises(gitea_pr.GiteaError) as raised:
        gitea_pr.resolve_api_base(parsed, bad, {})
    assert raised.value.code == "base_url_invalid"


def test_parse_origin_command_reads_git_and_no_token(tmp_path) -> None:
    calls = []

    def git(args, cwd):
        calls.append(list(args))
        return "ssh://git@192.0.2.10:2222/acme/demo-app.git"

    run = run_main(["parse-origin"], env={"GC_GITEA_BASE_URL": "http://192.0.2.10:3000"}, git=git)
    assert run.code == 0, run.err
    assert run.json["api_base"] == "http://192.0.2.10:3000"
    assert (run.json["owner"], run.json["repo"], run.json["forge"]) == ("acme", "demo-app", "gitea")
    assert calls == [["remote", "get-url", "origin"]]


# --------------------------------------------------------------------------
# token file (REQ-007, REQ-008)


def test_token_is_read_and_stripped(tmp_path) -> None:
    warnings = []
    assert gitea_pr.read_token(token_file(tmp_path, f"  {SENTINEL}\n\n"), warnings.append) == SENTINEL
    assert warnings == []


@pytest.mark.parametrize(
    ("setup", "code"),
    [
        (lambda p: None, "token_missing"),
        (lambda p: p.write_text(""), "token_empty"),
        (lambda p: p.write_text(" \n\t\n"), "token_empty"),
        (lambda p: p.mkdir(), "token_unreadable"),
        (lambda p: p.write_bytes(b"\xff\xfe"), "token_unreadable"),
    ],
)
def test_token_failures_name_the_path(tmp_path, setup, code) -> None:
    path = tmp_path / "gc-bot.token"
    setup(path)
    with pytest.raises(gitea_pr.GiteaError) as raised:
        gitea_pr.read_token(path, lambda m: None)
    assert raised.value.code == code
    assert str(path) in raised.value.message


@pytest.mark.skipif(hasattr(os, "geteuid") and os.geteuid() == 0, reason="root reads mode-000 files")
def test_unreadable_token_file(tmp_path) -> None:
    path = token_file(tmp_path, mode=0o000)
    with pytest.raises(gitea_pr.GiteaError) as raised:
        gitea_pr.read_token(path, lambda m: None)
    assert raised.value.code == "token_unreadable"
    assert "EACCES" in raised.value.message
    assert SENTINEL not in str(raised.value)


def test_group_readable_token_warns_but_proceeds(tmp_path) -> None:
    warnings = []
    path = token_file(tmp_path, mode=0o644)
    assert gitea_pr.read_token(path, warnings.append) == SENTINEL
    assert len(warnings) == 1 and "chmod 600" in warnings[0] and SENTINEL not in warnings[0]


def test_token_path_precedence_and_tilde(monkeypatch, tmp_path) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    assert gitea_pr.resolve_token_path(None, {}) == tmp_path / ".config" / "gitea" / "gc-bot.token"
    assert gitea_pr.resolve_token_path(None, {"GC_GITEA_TOKEN_FILE": "~/t"}) == tmp_path / "t"
    assert gitea_pr.resolve_token_path("~/flag", {"GC_GITEA_TOKEN_FILE": "~/t"}) == tmp_path / "flag"


def test_parser_has_no_token_value_option() -> None:
    parser = gitea_pr.build_parser()
    subparsers = next(a for a in parser._actions if a.__class__.__name__ == "_SubParsersAction")
    for name, sub in subparsers.choices.items():
        options = {opt for action in sub._actions for opt in action.option_strings}
        token_options = {opt for opt in options if "token" in opt}
        assert token_options <= {"--token-file"}, (name, token_options)


def test_token_environment_variables_are_ignored(tmp_path) -> None:
    with fake_gitea(scripted([])) as fake:
        env = {"GITEA_TOKEN": SENTINEL, "GC_GITEA_TOKEN": SENTINEL, "TOKEN": SENTINEL}
        run = run_main(open_pr_argv(fake, tmp_path / "absent.token"), env=env)
    assert run.code == 2 and run.error["error"] == "token_missing"
    assert fake.log == []
    assert_secret_kept(run)


# --------------------------------------------------------------------------
# base and head (REQ-005, A2)


def fake_git(origin_head: str | None = "origin/trunk", current: str | None = "feature"):
    def git(args, cwd):
        if list(args) == ["symbolic-ref", "--short", "refs/remotes/origin/HEAD"]:
            return origin_head
        if list(args) == ["symbolic-ref", "--short", "HEAD"]:
            return current
        return None

    return git


def test_base_flag_wins_over_origin_head() -> None:
    assert gitea_pr.resolve_base_branch("main", None, fake_git("origin/trunk")) == "main"


def test_base_falls_back_to_origin_head() -> None:
    assert gitea_pr.resolve_base_branch(None, None, fake_git("origin/trunk")) == "trunk"


def test_base_unresolved_without_flag_or_origin_head() -> None:
    with pytest.raises(gitea_pr.GiteaError) as raised:
        gitea_pr.resolve_base_branch("", None, fake_git(None))
    assert raised.value.code == "base_unresolved"


def test_head_defaults_to_current_branch_and_refuses_detached_or_base() -> None:
    assert gitea_pr.resolve_head(None, "main", None, fake_git(current="feature")) == "feature"
    for current, code in (("HEAD", "head_unresolved"), (None, "head_unresolved"), ("main", "head_is_base")):
        with pytest.raises(gitea_pr.GiteaError) as raised:
            gitea_pr.resolve_head(None, "main", None, fake_git(current=current))
        assert raised.value.code == code


def test_title_is_sanitized_and_capped() -> None:
    assert gitea_pr.sanitize_title("  feat:\n  widget\t now ") == "feat: widget now"
    assert len(gitea_pr.sanitize_title("x" * 400)) == 255
    with pytest.raises(gitea_pr.GiteaError) as raised:
        gitea_pr.sanitize_title(" \n ")
    assert raised.value.code == "title_empty"


# --------------------------------------------------------------------------
# request building (REQ-005)


def test_request_shape() -> None:
    client = gitea_pr.GiteaClient("http://gitea.test:3000/", SENTINEL)
    request = client.build_request(
        "POST",
        client.repo_path("acme", "demo app", "/pulls"),
        body={"head": "feature", "base": "main", "title": "t", "body": "b"},
    )
    assert request.get_method() == "POST"
    assert request.full_url == "http://gitea.test:3000/api/v1/repos/acme/demo%20app/pulls"
    assert request.get_header("Authorization") == f"token {SENTINEL}"
    assert request.get_header("Accept") == "application/json"
    assert request.get_header("Content-type") == "application/json"
    assert json.loads(request.data) == {"head": "feature", "base": "main", "title": "t", "body": "b"}

    listing = client.build_request("GET", client.repo_path("acme", "demo-app", "/pulls"), {"state": "open", "limit": 50, "page": 2})
    assert listing.get_method() == "GET" and listing.data is None
    assert listing.full_url.endswith("/pulls?state=open&limit=50&page=2")


def test_client_repr_and_pickle_never_carry_the_token() -> None:
    client = gitea_pr.GiteaClient("http://gitea.test", SENTINEL)
    assert SENTINEL not in repr(client) and SENTINEL not in str(client)
    assert SENTINEL not in repr(vars(client).keys())
    with pytest.raises(TypeError):
        pickle.dumps(client)


# --------------------------------------------------------------------------
# find-or-create against the fake server (REQ-009, E9..E11, E14)


def test_e9_creates_when_none_open(tmp_path) -> None:
    body = tmp_path / "body.md"
    body.write_text("Body text.\n", encoding="utf-8")
    with fake_gitea(scripted([[]])) as fake:
        run = run_main(open_pr_argv(fake, token_file(tmp_path), "--body-file", str(body)))
    assert run.code == 0, run.err
    result = run.json
    assert result["created"] is True and result["number"] == 7
    assert result["body_set"] is False
    assert result["url"].endswith("/pulls/7")
    assert (result["head"], result["base"], result["owner"], result["repo"], result["forge"]) == (
        "feature", "main", OWNER, REPO, "gitea")
    assert [(e.method, e.path) for e in fake.log] == [("GET", PULLS), ("POST", PULLS)]
    assert fake.log[0].query == {"state": "open", "limit": "50", "page": "1"}
    assert fake.log[1].body == {"head": "feature", "base": "main", "title": "feat: widget", "body": "Body text.\n"}
    assert fake.log[1].headers.get("Content-Type") == "application/json"
    assert_secret_kept(run, fake)


def test_e10_reuses_an_open_pr_without_posting(tmp_path) -> None:
    with fake_gitea(scripted([[pr_json(3, head="other"), pr_json(5)]])) as fake:
        run = run_main(open_pr_argv(fake, token_file(tmp_path)))
    assert run.code == 0, run.err
    assert run.json["created"] is False and run.json["number"] == 5
    assert [e.method for e in fake.log] == ["GET"]
    assert_secret_kept(run, fake)


@pytest.mark.parametrize("status", [409, 422])
def test_e11_conflict_on_post_resolves_to_the_existing_pr(tmp_path, status) -> None:
    with fake_gitea(scripted([[], [pr_json(9)]], post=(status, {"message": "pull request already exists"}))) as fake:
        run = run_main(open_pr_argv(fake, token_file(tmp_path)))
    assert run.code == 0, run.err
    assert run.json["created"] is False and run.json["number"] == 9
    assert [e.method for e in fake.log] == ["GET", "POST", "GET"]
    assert_secret_kept(run, fake)


def test_conflict_with_no_pr_found_reraises_the_status(tmp_path) -> None:
    with fake_gitea(scripted([[], []], post=(409, {"message": "conflict"}))) as fake:
        run = run_main(open_pr_argv(fake, token_file(tmp_path)))
    assert run.code == 2 and run.error["error"] == "http_409"
    assert_secret_kept(run, fake)


def test_pagination_finds_a_match_on_page_two(tmp_path) -> None:
    page_one = [pr_json(100 + i, head=f"other-{i}") for i in range(gitea_pr.PAGE_LIMIT)]
    with fake_gitea(scripted([page_one, [pr_json(42)]])) as fake:
        run = run_main(open_pr_argv(fake, token_file(tmp_path)))
    assert run.code == 0, run.err
    assert run.json["number"] == 42 and run.json["created"] is False
    assert [(e.method, e.query.get("page")) for e in fake.log] == [("GET", "1"), ("GET", "2")]
    assert_secret_kept(run, fake)


def test_a_fork_branch_with_the_same_name_is_not_reused(tmp_path) -> None:
    fork = pr_json(4, full_name="someone/demo-app")
    with fake_gitea(scripted([[fork]])) as fake:
        run = run_main(open_pr_argv(fake, token_file(tmp_path)))
    assert run.code == 0, run.err
    assert run.json["created"] is True
    assert [e.method for e in fake.log] == ["GET", "POST"]


def test_base_mismatch_is_not_reused(tmp_path) -> None:
    with fake_gitea(scripted([[pr_json(4, base="release")]])) as fake:
        run = run_main(open_pr_argv(fake, token_file(tmp_path)))
    assert run.json["created"] is True


@pytest.mark.parametrize("status", [401, 403, 404, 500])
def test_http_errors_map_to_codes(tmp_path, status) -> None:
    with fake_gitea(scripted([], status_for_get=status)) as fake:
        run = run_main(open_pr_argv(fake, token_file(tmp_path)))
    assert run.code == 2
    assert run.error == {"error": f"http_{status}", "message": f"GET {PULLS}: status {status}"}
    assert_secret_kept(run, fake)


def test_server_echoing_the_token_is_redacted(tmp_path) -> None:
    def respond(method, path, query, body):
        return 401, {"message": f"bad token {SENTINEL}"}, {}

    with fake_gitea(respond) as fake:
        run = run_main(open_pr_argv(fake, token_file(tmp_path)))
    assert run.code == 2 and run.error["error"] == "http_401"
    assert "[REDACTED]" in run.error["message"]
    assert_secret_kept(run, fake)


def test_a3_redirects_are_refused_and_never_forward_the_token(tmp_path) -> None:
    with fake_gitea(scripted([[pr_json(1)]])) as elsewhere:
        target = f"{elsewhere.url}{PULLS}"

        def respond(method, path, query, body):
            return 302, None, {"Location": target}

        with fake_gitea(respond) as fake:
            run = run_main(open_pr_argv(fake, token_file(tmp_path)))
    assert run.code == 2 and run.error["error"] == "http_302"
    assert len(fake.log) == 1
    assert elsewhere.log == [], "a redirect reached the second listener"
    assert_secret_kept(run, fake)


def test_unreachable_server_maps_to_api_error(tmp_path) -> None:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    argv = [
        "open-pr", "--origin", f"http://127.0.0.1:{port}/{OWNER}/{REPO}.git",
        "--head", "feature", "--base", "main", "--title", "t",
        "--token-file", str(token_file(tmp_path)), "--timeout", "5",
        "--body-file", str(body_file(tmp_path)),
    ]
    run = run_main(argv)
    assert run.code == 2 and run.error["error"] == "api_error"
    assert_secret_kept(run)


def test_token_is_read_only_after_token_free_checks(tmp_path) -> None:
    """A bad origin fails before the token file is touched."""
    run = run_main(["open-pr", "--origin", "ftp://x/a/b", "--base", "main", "--head", "f",
                    "--title", "t", "--token-file", str(tmp_path / "absent")])
    assert run.error["error"] == "origin_unsupported"


def test_internal_errors_print_no_traceback(tmp_path, monkeypatch) -> None:
    def boom(*args, **kwargs):
        raise RuntimeError(f"exploded with {SENTINEL}")

    monkeypatch.setattr(gitea_pr, "cmd_open_pr", boom)
    gitea_pr._SECRETS.add(SENTINEL)
    run = run_main(["open-pr", "--title", "t"])
    assert run.code == 2
    assert run.error == {"error": "internal_error", "message": "RuntimeError"}
    assert "Traceback" not in run.err
    run = run_main(["open-pr", "--title", "t"], env={"GC_GITEA_DEBUG": "1"})
    assert "Traceback" in run.err
    assert_secret_kept(run)


def test_raised_errors_never_carry_the_token(tmp_path) -> None:
    with fake_gitea(scripted([], status_for_get=500)) as fake:
        client = gitea_pr.GiteaClient(fake.url, SENTINEL)
        with pytest.raises(gitea_pr.GiteaError) as raised:
            client.find_open_pr(OWNER, REPO, "feature", "main")
    assert SENTINEL not in str(raised.value) and SENTINEL not in repr(raised.value)
    assert fake.log[0].headers["Authorization"] == f"token {SENTINEL}"


# --------------------------------------------------------------------------
# the description: refused when empty, filled in on a reused PR that has none


def missing_flag(tmp_path: Path) -> list[str]:
    return []


def empty_path(tmp_path: Path) -> list[str]:
    return ["--body-file", ""]


def empty_file(tmp_path: Path) -> list[str]:
    return ["--body-file", str(body_file(tmp_path, ""))]


def blank_file(tmp_path: Path) -> list[str]:
    return ["--body-file", str(body_file(tmp_path, " \n\t\n"))]


@pytest.mark.parametrize(
    ("flags", "problem"),
    [
        (missing_flag, "--body-file is missing"),
        (empty_path, "--body-file is an empty path"),
        (empty_file, "is an empty file"),
        (blank_file, "holds only white space"),
    ],
)
def test_no_description_is_refused_before_the_token_is_read(tmp_path, monkeypatch, flags, problem) -> None:
    with fake_gitea(scripted([[]])) as fake:
        # An absent token file must not win over the missing description.
        absent = run_main(open_pr_argv(fake, tmp_path / "absent.token", *flags(tmp_path), with_body=False))
        monkeypatch.setattr(gitea_pr, "read_token", lambda *args: pytest.fail("the token was read"))
        present = run_main(open_pr_argv(fake, token_file(tmp_path), *flags(tmp_path), with_body=False))
    for run in (absent, present):
        assert run.code == 2 and run.out == ""
        assert run.error["error"] == "body_empty"
        assert problem in run.error["message"]
        assert "pass its path with --body-file, in the same shell call" in run.error["message"]
        assert_secret_kept(run)
    assert fake.log == []


def test_an_unreadable_body_file_keeps_its_own_error(tmp_path) -> None:
    absent = tmp_path / "absent.md"
    latin = tmp_path / "latin.md"
    latin.write_bytes("caf\u00e9\n".encode("latin-1"))
    with fake_gitea(scripted([[]])) as fake:
        for path, reason in ((absent, "FileNotFoundError"), (latin, "UnicodeDecodeError")):
            run = run_main(open_pr_argv(fake, token_file(tmp_path), "--body-file", str(path)))
            assert run.code == 2
            assert run.error == {
                "error": "body_unreadable",
                "message": f"--body-file {path} cannot be read ({reason})",
            }
    assert fake.log == []


@pytest.mark.parametrize("empty", ["", None, "\n "])
def test_an_empty_description_on_a_reused_pr_is_filled_in(tmp_path, empty) -> None:
    with fake_gitea(scripted([[pr_json(5, body=empty)]])) as fake:
        run = run_main(open_pr_argv(fake, token_file(tmp_path)))
    assert run.code == 0, run.err
    assert run.json["created"] is False and run.json["number"] == 5
    assert run.json["body_set"] is True
    assert [(e.method, e.path) for e in fake.log] == [("GET", PULLS), ("PATCH", f"{PULLS}/5")]
    assert fake.log[1].body == {"body": BODY_TEXT}
    assert_secret_kept(run, fake)


def without_body(pr: dict) -> dict:
    return {key: value for key, value in pr.items() if key != "body"}


@pytest.mark.parametrize(
    "existing",
    [pr_json(5, body="Edited by hand"), without_body(pr_json(5)), pr_json(5, body=0), pr_json(5, body=[])],
    ids=["text", "no_field", "number", "list"],
)
def test_a_description_with_text_or_an_unknown_one_is_never_changed(tmp_path, existing) -> None:
    with fake_gitea(scripted([[existing]])) as fake:
        run = run_main(open_pr_argv(fake, token_file(tmp_path)))
    assert run.code == 0, run.err
    assert run.json["created"] is False and run.json["body_set"] is False
    assert [e.method for e in fake.log] == ["GET"]
    assert_secret_kept(run, fake)


@pytest.mark.parametrize("status", [409, 422])
@pytest.mark.parametrize(("existing", "filled_in"), [("", True), ("Edited by hand", False)])
def test_the_description_rule_holds_after_a_conflict_on_post(tmp_path, status, existing, filled_in) -> None:
    lists = [[], [pr_json(9, body=existing)]]
    with fake_gitea(scripted(lists, post=(status, {"message": "pull request already exists"}))) as fake:
        run = run_main(open_pr_argv(fake, token_file(tmp_path)))
    assert run.code == 0, run.err
    assert run.json["created"] is False and run.json["body_set"] is filled_in
    repair = [("PATCH", f"{PULLS}/9")] if filled_in else []
    assert [(e.method, e.path) for e in fake.log] == [("GET", PULLS), ("POST", PULLS), ("GET", PULLS), *repair]
    assert_secret_kept(run, fake)


def test_a_forks_empty_description_is_not_touched(tmp_path) -> None:
    fork = pr_json(4, full_name="someone/demo-app", body="")
    with fake_gitea(scripted([[fork]])) as fake:
        run = run_main(open_pr_argv(fake, token_file(tmp_path)))
    assert run.code == 0, run.err
    assert run.json["created"] is True and run.json["body_set"] is False
    assert [e.method for e in fake.log] == ["GET", "POST"]


@pytest.mark.parametrize("status", [403, 500])
def test_a_failed_repair_is_an_error_that_names_the_pr(tmp_path, status) -> None:
    refused = (status, {"message": f"status {status} {SENTINEL}"})
    with fake_gitea(labelled([[pr_json(5, body="")]], patch=refused)) as fake:
        run = run_main(open_pr_argv(fake, token_file(tmp_path), "--label", "release:minor"))
    assert run.code == 2 and run.out == ""
    error = run.error
    url = pr_json(5)["html_url"]
    assert error["error"] == f"http_{status}"
    assert (error["pr_url"], error["pr_number"], error["created"]) == (url, 5, False)
    assert f"PR #5 ({url}) is open but its description is still empty" in error["message"]
    assert calls(fake) == [("GET", PULLS), ("PATCH", f"{PULLS}/5")], "no label request after a failed repair"
    assert_secret_kept(run, fake)


def test_an_empty_pr_without_a_number_is_an_error_without_a_request(tmp_path) -> None:
    with fake_gitea(scripted([[{**pr_json(5, body=""), "number": None}]])) as fake:
        run = run_main(open_pr_argv(fake, token_file(tmp_path)))
    assert run.code == 2 and run.error["error"] == "api_error"
    assert run.error["pr_url"] == pr_json(5)["html_url"] and run.error["created"] is False
    assert [e.method for e in fake.log] == ["GET"]


# --------------------------------------------------------------------------
# --label: add existing repo labels to the opened or reused PR


def labelled(
    lists: list[list],
    repo_labels: list[dict] = RELEASE_LABELS,
    post: tuple[int, object] = (201, pr_json(7)),
    add_status: int = 200,
    patch: tuple[int, object] = (201, pr_json(5)),
) -> Responder:
    """`scripted` plus the repo label list (paged by limit/page) and the issue-labels POST."""
    pulls = scripted(lists, post=post, patch=patch)
    by_id = {label["id"]: label for label in repo_labels}

    def respond(method, path, query, body):
        if path == LABELS and method == "GET":
            limit, page = int(query["limit"]), int(query["page"])
            return 200, repo_labels[(page - 1) * limit : page * limit], {}
        if path.endswith("/labels") and path.startswith(f"/api/v1/repos/{OWNER}/{REPO}/issues/") and method == "POST":
            if add_status != 200:
                return add_status, {"message": f"status {add_status}"}, {}
            return 200, [by_id[i] for i in body["labels"]], {}
        return pulls(method, path, query, body)

    return respond


def calls(fake: FakeGitea) -> list[tuple[str, str]]:
    return [(e.method, e.path) for e in fake.log]


def test_label_is_added_to_a_created_pr(tmp_path) -> None:
    with fake_gitea(labelled([[]])) as fake:
        run = run_main(open_pr_argv(fake, token_file(tmp_path), "--label", "release:minor"))
    assert run.code == 0, run.err
    assert run.json["created"] is True and run.json["number"] == 7
    assert run.json["labels"] == ["release:minor"]
    assert calls(fake) == [("GET", PULLS), ("POST", PULLS), ("GET", LABELS), ("POST", issue_labels(7))]
    assert fake.log[2].query == {"limit": "50", "page": "1"}
    assert fake.log[3].body == {"labels": [12]}
    assert_secret_kept(run, fake)


def test_label_is_added_to_a_reused_pr(tmp_path) -> None:
    with fake_gitea(labelled([[pr_json(5)]])) as fake:
        run = run_main(open_pr_argv(fake, token_file(tmp_path), "--label", "release:patch"))
    assert run.code == 0, run.err
    assert run.json["created"] is False and run.json["number"] == 5
    assert run.json["labels"] == ["release:patch"]
    assert calls(fake) == [("GET", PULLS), ("GET", LABELS), ("POST", issue_labels(5))]
    assert fake.log[2].body == {"labels": [13]}
    assert_secret_kept(run, fake)


def test_label_already_on_the_pr_makes_no_label_calls(tmp_path) -> None:
    reused = pr_json(5, labels=[label_json(12, "release:minor")])
    with fake_gitea(labelled([[reused]])) as fake:
        run = run_main(open_pr_argv(fake, token_file(tmp_path), "--label", "release:minor"))
    assert run.code == 0, run.err
    assert run.json["labels"] == ["release:minor"]
    assert calls(fake) == [("GET", PULLS)]
    assert_secret_kept(run, fake)


def test_only_labels_not_yet_on_the_pr_are_posted(tmp_path) -> None:
    reused = pr_json(5, labels=[label_json(12, "release:minor")])
    with fake_gitea(labelled([[reused]], repo_labels=RELEASE_LABELS + [label_json(20, "docs")])) as fake:
        run = run_main(open_pr_argv(fake, token_file(tmp_path), "--label", "release:minor", "--label", "docs"))
    assert run.code == 0, run.err
    assert run.json["labels"] == ["release:minor", "docs"]
    assert fake.log[-1].body == {"labels": [20]}


def test_repeated_labels_are_deduplicated(tmp_path) -> None:
    with fake_gitea(labelled([[]])) as fake:
        run = run_main(open_pr_argv(fake, token_file(tmp_path), "--label", "release:minor", "--label", " release:minor "))
    assert run.code == 0, run.err
    assert run.json["labels"] == ["release:minor"]
    assert fake.log[-1].body == {"labels": [12]}


def test_missing_label_fails_after_the_pr_exists(tmp_path) -> None:
    with fake_gitea(labelled([[]])) as fake:
        run = run_main(open_pr_argv(fake, token_file(tmp_path), "--label", "release:huge"))
    assert run.code == 2
    assert run.out == ""
    error = run.error
    assert error["error"] == "label_missing"
    assert (error["pr_number"], error["pr_url"], error["created"]) == (7, "http://gitea.test/acme/demo-app/pulls/7", True)
    assert error["missing"] == ["release:huge"] and error["labels"] == []
    assert "release:huge" in error["message"] and "#7" in error["message"]
    assert calls(fake) == [("GET", PULLS), ("POST", PULLS), ("GET", LABELS)], "nothing to add, so no POST"
    assert_secret_kept(run, fake)


def test_missing_label_still_adds_the_ones_that_exist(tmp_path) -> None:
    with fake_gitea(labelled([[pr_json(5)]])) as fake:
        run = run_main(open_pr_argv(fake, token_file(tmp_path), "--label", "release:minor", "--label", "nope"))
    assert run.code == 2
    assert run.error["error"] == "label_missing"
    assert (run.error["pr_number"], run.error["created"]) == (5, False)
    assert run.error["missing"] == ["nope"] and run.error["labels"] == ["release:minor"]
    assert calls(fake) == [("GET", PULLS), ("GET", LABELS), ("POST", issue_labels(5))]
    assert fake.log[-1].body == {"labels": [12]}
    assert_secret_kept(run, fake)


def test_label_lookup_pages_through_the_repo_labels(tmp_path) -> None:
    page_one = [label_json(100 + i, f"area:{i}") for i in range(gitea_pr.PAGE_LIMIT)]
    with fake_gitea(labelled([[]], repo_labels=page_one + [label_json(12, "release:minor")])) as fake:
        run = run_main(open_pr_argv(fake, token_file(tmp_path), "--label", "release:minor"))
    assert run.code == 0, run.err
    assert run.json["labels"] == ["release:minor"]
    label_pages = [e.query.get("page") for e in fake.log if e.path == LABELS]
    assert label_pages == ["1", "2"]
    assert fake.log[-1].body == {"labels": [12]}
    assert_secret_kept(run, fake)


def test_label_lookup_stops_after_a_full_last_page(tmp_path) -> None:
    """Exactly one full page: the empty page two ends the listing."""
    page_one = [label_json(100 + i, f"area:{i}") for i in range(gitea_pr.PAGE_LIMIT - 1)] + [label_json(12, "release:minor")]
    with fake_gitea(labelled([[]], repo_labels=page_one)) as fake:
        run = run_main(open_pr_argv(fake, token_file(tmp_path), "--label", "release:minor"))
    assert run.code == 0, run.err
    assert [e.query.get("page") for e in fake.log if e.path == LABELS] == ["1", "2"]


@pytest.mark.parametrize("status", [403, 500])
def test_label_api_error_is_label_failed_with_the_pr(tmp_path, status) -> None:
    with fake_gitea(labelled([[]], add_status=status)) as fake:
        run = run_main(open_pr_argv(fake, token_file(tmp_path), "--label", "release:minor"))
    assert run.code == 2
    error = run.error
    assert error["error"] == "label_failed" and error["cause"] == f"http_{status}"
    assert (error["pr_number"], error["created"]) == (7, True)
    assert "release:minor" in error["message"]
    assert_secret_kept(run, fake)


def test_label_error_echoing_the_token_is_redacted(tmp_path) -> None:
    def respond(method, path, query, body):
        if path == LABELS:
            return 500, {"message": f"boom {SENTINEL}"}, {}
        return labelled([[]])(method, path, query, body)

    with fake_gitea(respond) as fake:
        run = run_main(open_pr_argv(fake, token_file(tmp_path), "--label", "release:minor"))
    assert run.error["error"] == "label_failed"
    assert "[REDACTED]" in run.error["message"]
    assert_secret_kept(run, fake)


def test_empty_label_fails_before_the_token_is_read(tmp_path) -> None:
    with fake_gitea(labelled([[]])) as fake:
        run = run_main(open_pr_argv(fake, tmp_path / "absent.token", "--label", "  "))
    assert run.code == 2 and run.error == {"error": "label_empty", "message": "--label is empty after sanitizing"}
    assert fake.log == []


def test_no_label_flag_makes_no_label_calls(tmp_path) -> None:
    with fake_gitea(labelled([[]])) as fake:
        run = run_main(open_pr_argv(fake, token_file(tmp_path)))
    assert run.code == 0, run.err
    assert run.json["labels"] == []
    assert calls(fake) == [("GET", PULLS), ("POST", PULLS)]


# --------------------------------------------------------------------------
# subprocess runs through the command wrapper (E12, A5, E14)


@pytest.fixture
def shim_path(tmp_path) -> tuple[Path, Path]:
    """A PATH with only git, python3 and a recording gh that fails if called."""
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    gh_record = tmp_path / "gh-called"
    real_git = subprocess.run(["sh", "-c", "command -v git"], capture_output=True, text=True, check=True).stdout.strip()
    shims = {
        "git": f'#!/bin/sh\nexec "{real_git}" "$@"\n',
        "python3": f'#!/bin/sh\nexec "{sys.executable}" "$@"\n',
        "gh": f'#!/bin/sh\necho "$@" >> "{gh_record}"\nexit 97\n',
    }
    for name, text in shims.items():
        path = bin_dir / name
        path.write_text(text, encoding="utf-8")
        path.chmod(0o755)
    return bin_dir, gh_record


def git_checkout(tmp_path: Path, origin: str, bin_dir: Path) -> Path:
    repo = tmp_path / "checkout"
    repo.mkdir()
    env = {"PATH": str(bin_dir), "HOME": str(tmp_path)}
    for args in (["init", "-q", "-b", "feature"], ["remote", "add", "origin", origin]):
        subprocess.run([str(bin_dir / "git"), *args], cwd=repo, env=env, check=True)
    return repo


def run_wrapper(repo: Path, bin_dir: Path, home: Path, argv: list[str], extra_env: dict | None = None):
    env = {"PATH": str(bin_dir), "HOME": str(home), "GC_PACK_DIR": str(PACK_DIR), **(extra_env or {})}
    command = ["/bin/sh", str(PACK_DIR / "commands" / "open-pr.sh"), *argv]
    result = subprocess.run(command, cwd=repo, env=env, capture_output=True, text=True, timeout=60)
    return command, env, result


def test_e12_missing_token_fails_closed_without_gh(tmp_path, shim_path) -> None:
    bin_dir, gh_record = shim_path
    home = tmp_path / "home"
    home.mkdir()
    with fake_gitea(scripted([[]])) as fake:
        repo = git_checkout(tmp_path, f"{fake.url}/{OWNER}/{REPO}.git", bin_dir)
        command, env, result = run_wrapper(
            repo, bin_dir, home,
            ["--base", "main", "--title", "feat: widget", "--body-file", str(body_file(tmp_path))],
            extra_env={"GITEA_TOKEN": SENTINEL},
        )
    assert result.returncode == 2, result.stderr
    error = json.loads(result.stderr.strip().splitlines()[-1])
    assert error["error"] == "token_missing"
    assert str(home / ".config" / "gitea" / "gc-bot.token") in error["message"]
    assert result.stdout == ""
    assert fake.log == [], "no request may be made without a token"
    assert not gh_record.exists(), f"gh was called: {gh_record.read_text()}"
    assert SENTINEL not in result.stderr


def test_e9_through_the_wrapper_keeps_the_token_out_of_argv_and_env(tmp_path, shim_path) -> None:
    bin_dir, gh_record = shim_path
    home = tmp_path / "home"
    (home / ".config" / "gitea").mkdir(parents=True)
    token_path = home / ".config" / "gitea" / "gc-bot.token"
    token_path.write_text(SENTINEL + "\n", encoding="utf-8")
    token_path.chmod(0o600)
    with fake_gitea(scripted([[]])) as fake:
        repo = git_checkout(tmp_path, f"{fake.url}/{OWNER}/{REPO}.git", bin_dir)
        command, env, result = run_wrapper(
            repo, bin_dir, home,
            ["--base", "main", "--title", "feat: widget", "--body-file", str(body_file(tmp_path))],
        )
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["created"] is True
    assert json.loads(result.stdout)["head"] == "feature"
    assert [e.method for e in fake.log] == ["GET", "POST"]
    assert not gh_record.exists()
    assert SENTINEL not in " ".join(command)
    assert SENTINEL not in json.dumps(env)
    assert SENTINEL not in result.stdout + result.stderr
    for entry in fake.log:
        assert entry.headers["Authorization"] == f"token {SENTINEL}"


def test_wrapper_refuses_without_pack_context(tmp_path) -> None:
    result = subprocess.run(
        ["/bin/sh", str(PACK_DIR / "commands" / "open-pr.sh"), "--title", "t"],
        env={"PATH": os.environ.get("PATH", "")}, capture_output=True, text=True,
    )
    assert result.returncode == 1
    assert "missing Gas City pack context" in result.stderr


def test_script_runs_standalone_with_help() -> None:
    result = subprocess.run([sys.executable, str(SCRIPT), "open-pr", "--help"], capture_output=True, text=True)
    assert result.returncode == 0
    assert "--token-file" in result.stdout
    assert "--label" in result.stdout
    assert SCRIPT.stat().st_mode & stat.S_IXUSR


# --------------------------------------------------------------------------
# read and merge subcommands for build-basic's CI gate (ci-gate-merge REQ-004, REQ-009)

PR7 = f"/api/v1/repos/{OWNER}/{REPO}/pulls/7"
HEAD_SHA = "abc1234def5678abc1234def5678abc1234def56"
STATUS_PATH = f"/api/v1/repos/{OWNER}/{REPO}/commits/{HEAD_SHA}/status"
HISTORY_PATH = f"{STATUS_PATH}es"
MERGE_PATH = f"{PR7}/merge"


def pr7(state: str = "open", merged: bool = False, sha: str = HEAD_SHA) -> dict:
    return {
        "number": 7,
        "state": state,
        "merged": merged,
        "html_url": f"http://gitea.test/{OWNER}/{REPO}/pulls/7",
        "head": {"ref": "build/x", "sha": sha},
    }


def status(context: str, state: str, url: str = "", description: str = "") -> dict:
    return {"context": context, "status": state, "target_url": url, "description": description}


def read_argv(command: str, fake: FakeGitea, tok: Path, *extra: str) -> list[str]:
    return [command, "--api-base", fake.url, "--owner", OWNER, "--repo", REPO, "--number", "7",
            "--token-file", str(tok), *extra]


def routes(table: dict) -> Responder:
    """(method, path) -> response, or a list of responses popped in order (last one sticks)."""
    def respond(method, path, query, body):
        entry = table.get((method, path))
        if entry is None:
            return 404, {"message": "not found"}, {}
        if isinstance(entry, list):
            entry = entry.pop(0) if len(entry) > 1 else entry[0]
        if callable(entry):
            entry = entry(query, body)
        status_code, payload = entry
        return status_code, payload, {}
    return respond


@pytest.mark.parametrize(
    ("pr", "expected"),
    [(pr7(), "open"), (pr7("closed"), "closed"), (pr7("closed", merged=True), "merged")],
)
def test_pr_status_maps_state_and_head(tmp_path, pr, expected) -> None:
    with fake_gitea(routes({("GET", PR7): (200, pr)})) as fake:
        run = run_main(read_argv("pr-status", fake, token_file(tmp_path)))
    assert run.code == 0, run.err
    assert run.json["state"] == expected
    assert run.json["head_sha"] == HEAD_SHA and run.json["head_ref"] == "build/x"
    assert [entry.method for entry in fake.log] == ["GET"]
    assert_secret_kept(run, fake)


def test_ci_status_maps_every_context_state(tmp_path) -> None:
    statuses = [
        status("lint", "success"), status("warn", "warning"), status("skip", "skipped"),
        status("queued", "pending"), status("test", "failure", "http://x/1", "boom\nline"),
        status("infra", "error"), status("odd", "brand-new-state"),
    ]
    table = {("GET", PR7): (200, pr7()), ("GET", STATUS_PATH): (200, {"state": "failure", "statuses": statuses, "total_count": 7})}
    with fake_gitea(routes(table)) as fake:
        run = run_main(read_argv("ci-status", fake, token_file(tmp_path)))
    assert run.code == 0, run.err
    result = run.json
    assert result["head_sha"] == HEAD_SHA and result["pr_state"] == "open"
    assert {c["name"]: c["state"] for c in result["checks"]} == {
        "lint": "pass", "warn": "pass", "skip": "pass", "queued": "pending",
        "test": "fail", "infra": "fail", "odd": "fail",
    }
    test = next(c for c in result["checks"] if c["name"] == "test")
    assert test["url"] == "http://x/1" and test["description"] == "boom line"
    assert all(entry.method == "GET" for entry in fake.log), "ci-status must be read-only"
    assert_secret_kept(run, fake)


def at(seconds_ago: float) -> str:
    return datetime.fromtimestamp(time.time() - seconds_ago, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def posted(number: int, state: str, run: int, description: str = "", seconds_ago: float = 0, context: str = "note") -> dict:
    url = f"http://gitea.test/{OWNER}/{REPO}/actions/runs/{run}/jobs/0"
    return {**status(context, state, url, description), "id": number, "created_at": at(seconds_ago)}


def ci_checks(tmp_path, shown: list, history, *, expect_history: bool = True) -> list:
    table = {("GET", PR7): (200, pr7()), ("GET", STATUS_PATH): (200, {"state": "failure", "statuses": shown, "total_count": len(shown)})}
    if history is not None:
        table[("GET", HISTORY_PATH)] = history
    with fake_gitea(routes(table)) as fake:
        run = run_main(read_argv("ci-status", fake, token_file(tmp_path)))
    assert run.code == 0, run.err
    assert any(entry.path == HISTORY_PATH for entry in fake.log) is expect_history
    assert all(entry.method == "GET" for entry in fake.log), "ci-status must be read-only"
    assert_secret_kept(run, fake)
    return run.json["checks"]


# One check as Forgejo posted it on 2027-01-01, when a PR's description was edited while run
# 1196 was working: run 1201 replaces it, and 1196 reports its end after 1201 has started.
REPLACED = [
    (1, "pending", 1196, "Blocked by required conditions"),
    (19, "failure", 1196, "Has been cancelled"),
    (20, "pending", 1201, "Blocked by required conditions"),
    (25, "failure", 1196, "Has been cancelled"),
    (30, "success", 1201, "Successful in 0s"),
]


@pytest.mark.parametrize("seconds_ago", [0, 3600], ids=["now", "an_hour_ago"])
@pytest.mark.parametrize(
    ("last", "expected"), [(20, "pending"), (25, "pending"), (30, "pass")], ids=["before", "late_cancel", "done"]
)
def test_ci_status_takes_the_newest_run_of_a_check(tmp_path, last, expected, seconds_ago) -> None:
    history = [posted(*entry, seconds_ago=seconds_ago) for entry in REPLACED if entry[0] <= last]
    checks = ci_checks(tmp_path, [history[-1]], (200, history[::-1]), expect_history=last == 25)
    assert [(c["name"], c["state"]) for c in checks] == [("note", expected)]


def test_ci_status_newest_run_that_fails_is_red(tmp_path) -> None:
    history = [posted(1, "failure", 10, "Has been cancelled"), posted(2, "failure", 11, "Failing after 3s"),
               posted(3, "failure", 10, "Has been cancelled")]
    (check,) = ci_checks(tmp_path, [history[-1]], (200, history))
    assert check["state"] == "fail"
    assert check["description"] == "Failing after 3s" and "/runs/11/" in check["url"]


@pytest.mark.parametrize(("seconds_ago", "expected"), [(5, "pending"), (-5, "pending"), (400, "fail"), (-4000, "fail")])
def test_ci_status_cancelled_and_not_started_again_is_red_after_the_grace(tmp_path, seconds_ago, expected) -> None:
    item = posted(4, "failure", 10, "Has been cancelled", seconds_ago)
    (check,) = ci_checks(tmp_path, [item], (200, [item]))
    assert check["state"] == expected and check["description"] == "Has been cancelled"


def test_ci_status_a_cancelled_check_does_not_hide_a_red_one(tmp_path) -> None:
    shown = [posted(4, "failure", 10, "Has been cancelled"), posted(5, "failure", 10, "Failing after 9s", context="test")]
    checks = ci_checks(tmp_path, shown, (200, shown))
    assert {c["name"]: c["state"] for c in checks} == {"note": "pending", "test": "fail"}


@pytest.mark.parametrize("created", ["", "yesterday", None])
def test_ci_status_cancelled_without_a_readable_time_is_red(tmp_path, created) -> None:
    item = {**posted(4, "failure", 10, "Has been cancelled"), "created_at": created}
    (check,) = ci_checks(tmp_path, [item], (200, [item]))
    assert check["state"] == "fail"


def test_ci_status_red_stays_red_on_a_server_without_the_history(tmp_path) -> None:
    (check,) = ci_checks(tmp_path, [posted(4, "failure", 10, "Failing after 9s")], None)
    assert check["state"] == "fail"


def test_ci_status_unreadable_history_is_an_error_not_a_verdict(tmp_path) -> None:
    shown = [posted(4, "failure", 10, "Failing after 9s")]
    table = {("GET", PR7): (200, pr7()), ("GET", STATUS_PATH): (200, {"state": "failure", "statuses": shown, "total_count": 1}),
             ("GET", HISTORY_PATH): (503, {"message": "busy"})}
    with fake_gitea(routes(table)) as fake:
        run = run_main(read_argv("ci-status", fake, token_file(tmp_path)))
    assert run.code == 2 and run.error["error"] == "http_503"


def test_ci_status_reads_every_page_of_the_history(tmp_path) -> None:
    shown = posted(200, "failure", 10, "Has been cancelled", 3600)
    pages = {"1": [shown, *(posted(n, "pending", 10) for n in range(199, 150, -1))], "2": [posted(150, "pending", 11)]}
    checks = ci_checks(tmp_path, [shown], lambda query, body: (200, pages.get(query["page"], [])))
    assert checks[0]["state"] == "pending"


def test_ci_status_pages_past_fifty_statuses(tmp_path) -> None:
    page1 = [status(f"job-{i}", "success") for i in range(50)]
    page2 = [status("job-50", "failure")]

    def statuses(query, body):
        page = int(query.get("page", "1"))
        items = page1 if page == 1 else page2 if page == 2 else []
        return 200, {"state": "failure", "statuses": items, "total_count": 51}

    with fake_gitea(routes({("GET", PR7): (200, pr7()), ("GET", STATUS_PATH): statuses})) as fake:
        run = run_main(read_argv("ci-status", fake, token_file(tmp_path)))
    assert run.code == 0, run.err
    assert len(run.json["checks"]) == 51
    assert [e.query.get("page") for e in fake.log if e.path == STATUS_PATH] == ["1", "2"]


def test_ci_status_with_no_statuses_is_an_empty_list(tmp_path) -> None:
    table = {("GET", PR7): (200, pr7()), ("GET", STATUS_PATH): (200, {"state": "", "statuses": [], "total_count": 0})}
    with fake_gitea(routes(table)) as fake:
        run = run_main(read_argv("ci-status", fake, token_file(tmp_path)))
    assert run.code == 0 and run.json["checks"] == []


@pytest.mark.parametrize("code", [401, 403, 404, 500])
def test_ci_status_http_errors_map_to_codes(tmp_path, code) -> None:
    with fake_gitea(routes({("GET", PR7): (code, {"message": f"nope {SENTINEL}"})})) as fake:
        gitea_pr._SECRETS.add(SENTINEL)
        run = run_main(read_argv("ci-status", fake, token_file(tmp_path)))
    assert run.code == 2 and run.error["error"] == f"http_{code}"
    assert_secret_kept(run, fake)


def test_ci_log_tail_reads_the_job_log_and_caps_it(tmp_path) -> None:
    log_lines = [f"line {i}" for i in range(200)] + [f"Authorization: token {SENTINEL}"]
    table = {
        ("GET", f"/api/v1/repos/{OWNER}/{REPO}/actions/runs/12/jobs"): (200, {"jobs": [{"id": 900}, {"id": 901}]}),
        ("GET", f"/api/v1/repos/{OWNER}/{REPO}/actions/jobs/901/logs"): (200, "\n".join(log_lines).encode()),
    }
    with fake_gitea(routes(table)) as fake:
        target = f"{fake.url}/{OWNER}/{REPO}/actions/runs/12/jobs/1"
        run = run_main(read_argv("ci-log-tail", fake, token_file(tmp_path), "--target-url", target))
    assert run.code == 0, run.err
    tail = run.json["tail"]
    assert len(tail.splitlines()) == 80
    assert SENTINEL not in tail and "[REDACTED]" in tail
    assert all(entry.method == "GET" for entry in fake.log)
    assert_secret_kept(run, fake)


def test_ci_log_tail_is_best_effort_on_404(tmp_path) -> None:
    with fake_gitea(routes({})) as fake:
        target = f"{fake.url}/{OWNER}/{REPO}/actions/runs/12/jobs/0"
        run = run_main(read_argv("ci-log-tail", fake, token_file(tmp_path), "--target-url", target))
    assert run.code == 0
    assert run.json == {"tail": None, "reason": "http_404"}


def test_ci_log_tail_refuses_a_foreign_host_before_reading_the_token(tmp_path) -> None:
    with fake_gitea(routes({})) as fake:
        argv = read_argv("ci-log-tail", fake, tmp_path / "absent.token",
                         "--target-url", f"http://elsewhere.example/{OWNER}/{REPO}/actions/runs/1/jobs/0")
        run = run_main(argv)
    assert run.code == 2 and run.error["error"] == "target_url_foreign"
    assert fake.log == []


def merge_argv(fake: FakeGitea, tok: Path, *extra: str) -> list[str]:
    return ["merge", "--origin", f"{fake.url}/{OWNER}/{REPO}.git", "--number", "7",
            "--head-sha", HEAD_SHA, "--token-file", str(tok), *extra]


def test_merge_posts_squash_delete_pinned_to_the_head_sha_once(tmp_path) -> None:
    with fake_gitea(routes({("POST", MERGE_PATH): (200, None)})) as fake:
        run = run_main(merge_argv(fake, token_file(tmp_path)))
    assert run.code == 0, run.err
    assert run.json["merged"] is True
    assert [(e.method, e.path) for e in fake.log] == [("POST", MERGE_PATH)]
    assert fake.log[0].body == {"Do": "squash", "delete_branch_after_merge": True, "head_commit_id": HEAD_SHA}
    assert_secret_kept(run, fake)


@pytest.mark.parametrize("code", [405, 409, 422])
def test_merge_refusals_map_to_http_codes(tmp_path, code) -> None:
    with fake_gitea(routes({("POST", MERGE_PATH): (code, {"message": "not mergeable"})})) as fake:
        run = run_main(merge_argv(fake, token_file(tmp_path)))
    assert run.code == 2 and run.error == {"error": f"http_{code}", "message": f"POST {MERGE_PATH}: not mergeable"}
    assert_secret_kept(run, fake)


def test_merge_has_no_api_base_flag_and_takes_its_base_from_origin_or_env(tmp_path) -> None:
    run = run_main(["merge", "--api-base", "http://elsewhere.example", "--number", "7", "--head-sha", HEAD_SHA])
    assert run.code == 2
    with fake_gitea(routes({("POST", MERGE_PATH): (200, None)})) as fake:
        argv = ["merge", "--origin", f"ssh://git@gitea.test/{OWNER}/{REPO}.git", "--number", "7",
                "--head-sha", HEAD_SHA, "--token-file", str(token_file(tmp_path))]
        run = run_main(argv, env={"GC_GITEA_BASE_URL": fake.url})
    assert run.code == 0, run.err
    assert len(fake.log) == 1


@pytest.mark.parametrize("sha", ["", "not-a-sha", "abc"])
def test_merge_validates_the_head_sha_before_reading_the_token(tmp_path, sha) -> None:
    run = run_main(["merge", "--origin", f"http://gitea.test/{OWNER}/{REPO}.git", "--number", "7",
                    "--head-sha", sha, "--token-file", str(tmp_path / "absent")])
    assert run.code == 2 and run.error["error"] == "head_sha_invalid"
