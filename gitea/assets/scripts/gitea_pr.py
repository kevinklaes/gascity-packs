#!/usr/bin/env python3
"""Find, create, read and merge Gitea pull requests.

This is the API half of the gitea pack's publish flow. The publish prompts
push over SSH with plain git, then run `gc gitea open-pr`, which execs this
script. It is standard-library only and runs as `python3`.

Subcommands:

  parse-origin  Print the API base, owner and repo derived from `origin`.
                Reads no token and makes no request.
  open-pr       Find an open PR for head -> base, or create one, then add
                each `--label` to it. It needs a description in
                `--body-file`. A PR it finds with an empty description gets
                this one; a description that has text is never changed.
                Prints the PR as JSON with `created` true or false,
                `body_set` (true when it filled in an empty description) and
                the `labels` it applied.
  pr-status     Read one PR: state (open, closed, merged), head sha and ref.
  ci-status     Read one PR's head sha and that commit's statuses, mapped to
                pending / pass / fail per context. The newest Actions run of
                a context counts, not one it replaced. Read-only.
  ci-log-tail   Best effort: the tail of an Actions job log named by a status
                target URL on the same host. Read-only.
  merge         Squash-merge one PR and delete its branch, pinned to a head
                sha. Its API base comes only from origin and
                GC_GITEA_BASE_URL, never from a flag.

pr-status, ci-status and ci-log-tail take an explicit --api-base, --owner and
--repo, because build-basic's CI gate runs them with no checkout. merge takes
the origin flags open-pr takes, so the Write token only ever goes to the
server the checkout's origin names.

Success prints one JSON object on stdout and exits 0. Failure prints one JSON
line, `{"error": "<code>", "message": "<text>"}`, on stderr and exits 2.
A labelling failure (`label_missing`, `label_failed`) and a failure to fill in
an empty description (`http_<status>`, `api_error`) come after the PR exists,
so their error line also carries `pr_url`, `pr_number` and `created`.

Configuration resolves flag, then environment, then default:

  base URL    --base-url, GC_GITEA_BASE_URL, else scheme://host[:port] of an
              http(s) origin. SSH origins have no derivable web base, so they
              need one of the first two.
  token file  --token-file, GC_GITEA_TOKEN_FILE, else
              ~/.config/gitea/gc-bot.token

The token itself is only ever read from that file. There is no flag or
environment variable for its value, and it is sent only in the
`Authorization` header. Redirects are refused so the header is never
forwarded, and every message this script prints is passed through a redaction
filter first.
"""

from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timezone
import errno
import json
import os
from pathlib import Path
import re
import stat
import subprocess
import sys
import time
from typing import Any, Callable, Mapping, Optional, Sequence
import urllib.error
import urllib.parse
import urllib.request


DEFAULT_TOKEN_PATH = "~/.config/gitea/gc-bot.token"
BASE_URL_ENV = "GC_GITEA_BASE_URL"
TOKEN_FILE_ENV = "GC_GITEA_TOKEN_FILE"
DEBUG_ENV = "GC_GITEA_DEBUG"
PAGE_LIMIT = 50
MAX_PAGES = 200
TITLE_MAX = 255
MESSAGE_MAX = 300
DEFAULT_TIMEOUT = 30.0
REDACTED = "[REDACTED]"
LOG_TAIL_LINES = 80
LOG_TAIL_BYTES = 8 * 1024

# Per-context commit status -> gate state. Anything else fails closed.
STATUS_STATES = {
    "pending": "pending",
    "success": "pass",
    "warning": "pass",
    "skipped": "pass",
    "failure": "fail",
    "error": "fail",
}

EXIT_ERROR = 2

# Every secret this process has read. Anything printed goes through `redact`.
_SECRETS: set[str] = set()


class GiteaError(Exception):
    """A failure with a machine-readable code and a token-free message."""

    def __init__(self, code: str, message: str, extra: Mapping[str, Any] | None = None) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message
        # Token-free fields added to the error line, e.g. the PR a label
        # failure left behind.
        self.extra = dict(extra or {})


def redact(text: str) -> str:
    for secret in _SECRETS:
        if secret:
            text = text.replace(secret, REDACTED)
    return text


# --------------------------------------------------------------------------
# origin parsing


@dataclass(frozen=True)
class Origin:
    scheme: str  # http, https, ssh
    host: str
    port: int | None
    owner: str
    repo: str
    kind: str  # "http" or "ssh"

    @property
    def full_name(self) -> str:
        return f"{self.owner}/{self.repo}"


SCP_ORIGIN = re.compile(r"^(?:(?P<user>[^@/:\s]+)@)?(?P<host>[^@/:\s]+):(?P<path>[^/\s].*)$")


def redact_url(url: str) -> str:
    """The URL with any userinfo replaced, so embedded credentials never print."""
    try:
        parts = urllib.parse.urlsplit(url)
    except ValueError:
        return "<unparseable origin>"
    if parts.scheme and "@" in parts.netloc:
        host = parts.netloc.rsplit("@", 1)[1]
        return urllib.parse.urlunsplit(parts._replace(netloc=f"***@{host}"))
    return url


def _owner_repo(path: str, shown: str) -> tuple[str, str]:
    path = path.strip().strip("/")
    if path.endswith(".git"):
        path = path[: -len(".git")]
    path = path.rstrip("/")
    segments = path.split("/") if path else []
    if len(segments) != 2 or not all(segments):
        raise GiteaError(
            "origin_unsupported",
            f"origin {shown} does not name exactly <owner>/<repo>",
        )
    return segments[0], segments[1]


def parse_origin(url: str) -> Origin:
    url = (url or "").strip()
    if not url:
        raise GiteaError("origin_unsupported", "origin URL is empty")
    shown = redact_url(url)

    if "://" in url:
        try:
            parts = urllib.parse.urlsplit(url)
            port = parts.port
        except ValueError:
            raise GiteaError("origin_unsupported", f"origin {shown} is not a valid URL") from None
        scheme = parts.scheme.lower()
        if scheme in ("http", "https"):
            kind = "http"
        elif scheme in ("ssh", "git+ssh", "ssh+git"):
            scheme, kind = "ssh", "ssh"
        else:
            raise GiteaError(
                "origin_unsupported",
                f"origin {shown} uses scheme {scheme!r}; want http, https or ssh",
            )
        host = parts.hostname or ""
        if not host:
            raise GiteaError("origin_unsupported", f"origin {shown} has no host")
        if parts.query or parts.fragment:
            raise GiteaError("origin_unsupported", f"origin {shown} has a query or fragment")
        owner, repo = _owner_repo(parts.path, shown)
        return Origin(scheme, host, port, owner, repo, kind)

    match = SCP_ORIGIN.match(url)
    if match:
        owner, repo = _owner_repo(match.group("path"), shown)
        return Origin("ssh", match.group("host"), None, owner, repo, "ssh")

    raise GiteaError("origin_unsupported", f"origin {shown} is not an http(s), ssh or scp-style URL")


def _normalize_base_url(value: str, source: str) -> str:
    value = value.strip().rstrip("/")
    try:
        parts = urllib.parse.urlsplit(value)
    except ValueError:
        raise GiteaError("base_url_invalid", f"{source} is not a valid URL") from None
    if parts.scheme not in ("http", "https") or not parts.hostname:
        raise GiteaError("base_url_invalid", f"{source} must be an http(s) URL with a host")
    if "@" in parts.netloc:
        raise GiteaError("base_url_invalid", f"{source} must not embed credentials")
    if parts.query or parts.fragment:
        raise GiteaError("base_url_invalid", f"{source} must not have a query or fragment")
    return value


def resolve_api_base(origin: Origin, flag: str | None, env: Mapping[str, str]) -> str:
    """Flag, then GC_GITEA_BASE_URL, then the http(s) origin's own base."""
    if flag:
        return _normalize_base_url(flag, "--base-url")
    if env.get(BASE_URL_ENV):
        return _normalize_base_url(env[BASE_URL_ENV], BASE_URL_ENV)
    if origin.kind != "http":
        raise GiteaError(
            "origin_unsupported",
            "origin is SSH, so the Gitea web base cannot be derived; "
            f"set {BASE_URL_ENV} or --base-url",
        )
    host = f"[{origin.host}]" if ":" in origin.host else origin.host
    netloc = f"{host}:{origin.port}" if origin.port else host
    return f"{origin.scheme}://{netloc}"


# --------------------------------------------------------------------------
# token


def resolve_token_path(flag: str | None, env: Mapping[str, str]) -> Path:
    raw = flag or env.get(TOKEN_FILE_ENV) or DEFAULT_TOKEN_PATH
    return Path(os.path.expanduser(raw))


def read_token(path: Path, warn: Callable[[str], None]) -> str:
    """Read and strip the token. The message names the path, never the content."""
    try:
        with open(path, "rb") as handle:
            raw = handle.read()
            mode = os.fstat(handle.fileno()).st_mode
    except FileNotFoundError:
        raise GiteaError("token_missing", f"token file {path} does not exist") from None
    except OSError as exc:
        name = errno.errorcode.get(exc.errno or 0, type(exc).__name__)
        raise GiteaError("token_unreadable", f"token file {path} cannot be read ({name})") from None
    try:
        token = raw.decode("utf-8").strip()
    except UnicodeDecodeError:
        raise GiteaError("token_unreadable", f"token file {path} is not UTF-8 text") from None
    if not token:
        raise GiteaError("token_empty", f"token file {path} is empty")
    if any(ch.isspace() for ch in token):
        raise GiteaError("token_unreadable", f"token file {path} holds more than one token")
    _SECRETS.add(token)
    if stat.S_IMODE(mode) & 0o077:
        warn(f"token file {path} is readable by group or other; run chmod 600 on it")
    return token


# --------------------------------------------------------------------------
# git


GitRunner = Callable[[Sequence[str], Optional[str]], Optional[str]]


def run_git(args: Sequence[str], cwd: str | None) -> str | None:
    """stdout of `git <args>`, stripped, or None if git failed or is absent."""
    try:
        result = subprocess.run(
            ["git", *args],
            cwd=cwd,
            capture_output=True,
            text=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if result.returncode != 0:
        return None
    return result.stdout.strip()


def resolve_origin_url(flag: str | None, cwd: str | None, git: GitRunner) -> str:
    if flag:
        return flag
    url = git(["remote", "get-url", "origin"], cwd)
    if not url:
        raise GiteaError("origin_missing", "git remote get-url origin failed; is this a git checkout with an origin?")
    return url


def resolve_base_branch(flag: str | None, cwd: str | None, git: GitRunner) -> str:
    """`--base` wins; `origin/HEAD` is only the fallback."""
    if flag and flag.strip():
        return flag.strip()
    ref = git(["symbolic-ref", "--short", "refs/remotes/origin/HEAD"], cwd)
    if ref and ref.startswith("origin/") and len(ref) > len("origin/"):
        return ref[len("origin/") :]
    raise GiteaError(
        "base_unresolved",
        "no --base given and refs/remotes/origin/HEAD is unset; pass the rig default_branch as --base",
    )


def resolve_head(flag: str | None, base: str, cwd: str | None, git: GitRunner) -> str:
    # symbolic-ref fails on a detached HEAD and works on an unborn branch.
    head = flag.strip() if flag else git(["symbolic-ref", "--short", "HEAD"], cwd)
    if not head or head == "HEAD":
        raise GiteaError("head_unresolved", "no --head given and the checkout is on a detached HEAD")
    if head == base:
        raise GiteaError("head_is_base", f"head branch {head!r} is the base branch; refusing to open a PR onto itself")
    return head


# --------------------------------------------------------------------------
# HTTP


class _RefuseRedirects(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect, so `Authorization` is never sent anywhere else.

    Returning None makes urllib raise the 3xx as an HTTPError, which the client
    maps to `http_<status>`.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):  # noqa: D401
        return None


def build_opener() -> urllib.request.OpenerDirector:
    # ProxyHandler({}) ignores *_proxy environment variables: the forge is
    # reached directly, and the token is never handed to a proxy.
    return urllib.request.build_opener(urllib.request.ProxyHandler({}), _RefuseRedirects())


class GiteaClient:
    def __init__(
        self,
        api_base: str,
        token: str,
        opener: urllib.request.OpenerDirector | None = None,
        timeout: float = DEFAULT_TIMEOUT,
    ) -> None:
        self.api_base = api_base.rstrip("/")
        self.__token = token
        self._opener = opener or build_opener()
        self._timeout = timeout

    def __repr__(self) -> str:
        return f"GiteaClient(api_base={self.api_base!r})"

    __str__ = __repr__

    def __reduce__(self):  # never pickle the token
        raise TypeError("GiteaClient cannot be pickled")

    def repo_path(self, owner: str, repo: str, suffix: str = "") -> str:
        quote = lambda part: urllib.parse.quote(part, safe="")  # noqa: E731
        return f"/api/v1/repos/{quote(owner)}/{quote(repo)}{suffix}"

    def build_request(
        self,
        method: str,
        path: str,
        query: Mapping[str, Any] | None = None,
        body: Mapping[str, Any] | None = None,
    ) -> urllib.request.Request:
        url = self.api_base + path
        if query:
            url += "?" + urllib.parse.urlencode(query)
        headers = {
            "Authorization": f"token {self.__token}",
            "Accept": "application/json",
            "User-Agent": "gascity-gitea-pack/0.1",
        }
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        return urllib.request.Request(url, data=data, headers=headers, method=method)

    def call_raw(
        self,
        method: str,
        path: str,
        query: Mapping[str, Any] | None = None,
        body: Mapping[str, Any] | None = None,
    ) -> bytes:
        request = self.build_request(method, path, query, body)
        try:
            with self._opener.open(request, timeout=self._timeout) as response:
                return response.read()
        except urllib.error.HTTPError as exc:
            raise GiteaError(f"http_{exc.code}", f"{method} {path}: {_error_detail(exc)}") from None
        except urllib.error.URLError as exc:
            reason = type(exc.reason).__name__ if not isinstance(exc.reason, str) else "URLError"
            raise GiteaError("api_error", f"{method} {path}: cannot reach {self.api_base} ({reason})") from None
        except (OSError, ValueError) as exc:
            raise GiteaError("api_error", f"{method} {path}: {type(exc).__name__}") from None

    def call(
        self,
        method: str,
        path: str,
        query: Mapping[str, Any] | None = None,
        body: Mapping[str, Any] | None = None,
    ) -> Any:
        payload = self.call_raw(method, path, query, body)
        if not payload:
            return None
        try:
            return json.loads(payload)
        except ValueError:
            raise GiteaError("api_error", f"{method} {path}: response is not JSON") from None

    def find_open_pr(self, owner: str, repo: str, head: str, base: str) -> dict | None:
        """The open PR from this repo's `head` onto `base`, paging until a short page."""
        path = self.repo_path(owner, repo, "/pulls")
        for page in range(1, MAX_PAGES + 1):
            items = self.call("GET", path, {"state": "open", "limit": PAGE_LIMIT, "page": page})
            if not isinstance(items, list):
                raise GiteaError("api_error", f"GET {path}: expected a JSON list")
            for pr in items:
                if _pr_matches(pr, owner, repo, head, base):
                    return pr
            if len(items) < PAGE_LIMIT:
                return None
        raise GiteaError("api_error", f"GET {path}: more than {MAX_PAGES} pages of open PRs")

    def create_pr(self, owner: str, repo: str, head: str, base: str, title: str, body: str) -> dict:
        pr = self.call(
            "POST",
            self.repo_path(owner, repo, "/pulls"),
            body={"head": head, "base": base, "title": title, "body": body},
        )
        if not isinstance(pr, dict):
            raise GiteaError("api_error", "POST pulls: expected a JSON object")
        return pr

    def set_pr_body(self, owner: str, repo: str, number: int, body: str) -> None:
        """Set the description and nothing else."""
        self.call("PATCH", self.repo_path(owner, repo, f"/pulls/{number}"), body={"body": body})

    def get_pr(self, owner: str, repo: str, number: int) -> dict:
        pr = self.call("GET", self.repo_path(owner, repo, f"/pulls/{number}"))
        if not isinstance(pr, dict):
            raise GiteaError("api_error", f"GET pulls/{number}: expected a JSON object")
        return pr

    def commit_statuses(self, owner: str, repo: str, sha: str) -> tuple[str, list]:
        """The combined state and every per-context status, paging past 50."""
        path = self.repo_path(owner, repo, f"/commits/{urllib.parse.quote(sha, safe='')}/status")
        statuses: list = []
        combined = ""
        for page in range(1, MAX_PAGES + 1):
            data = self.call("GET", path, {"page": page, "limit": PAGE_LIMIT})
            if not isinstance(data, dict):
                raise GiteaError("api_error", f"GET {path}: expected a JSON object")
            combined = combined or str(data.get("state") or "")
            items = data.get("statuses") or []
            if not isinstance(items, list):
                raise GiteaError("api_error", f"GET {path}: statuses is not a list")
            statuses.extend(items)
            total = data.get("total_count")
            if len(items) < PAGE_LIMIT or (isinstance(total, int) and len(statuses) >= total):
                return combined, statuses
        raise GiteaError("api_error", f"GET {path}: more than {MAX_PAGES} pages of statuses")

    def status_history(self, owner: str, repo: str, sha: str) -> list:
        """Every status ever posted for the commit, not only the last per context."""
        path = self.repo_path(owner, repo, f"/commits/{urllib.parse.quote(sha, safe='')}/statuses")
        history: list = []
        for page in range(1, MAX_PAGES + 1):
            items = self.call("GET", path, {"page": page, "limit": PAGE_LIMIT})
            if not isinstance(items, list):
                raise GiteaError("api_error", f"GET {path}: expected a JSON list")
            history.extend(item for item in items if isinstance(item, dict))
            if len(items) < PAGE_LIMIT:
                return history
        raise GiteaError("api_error", f"GET {path}: more than {MAX_PAGES} pages of statuses")

    def merge_pr(self, owner: str, repo: str, number: int, head_sha: str) -> None:
        self.call(
            "POST",
            self.repo_path(owner, repo, f"/pulls/{number}/merge"),
            body={"Do": "squash", "delete_branch_after_merge": True, "head_commit_id": head_sha},
        )


    def list_labels(self, owner: str, repo: str) -> list[dict]:
        """Every label defined on the repo, paging until a short page."""
        path = self.repo_path(owner, repo, "/labels")
        labels: list[dict] = []
        for page in range(1, MAX_PAGES + 1):
            items = self.call("GET", path, {"limit": PAGE_LIMIT, "page": page})
            if not isinstance(items, list):
                raise GiteaError("api_error", f"GET {path}: expected a JSON list")
            labels.extend(item for item in items if isinstance(item, dict))
            if len(items) < PAGE_LIMIT:
                return labels
        raise GiteaError("api_error", f"GET {path}: more than {MAX_PAGES} pages of labels")

    def add_labels(self, owner: str, repo: str, number: int, label_ids: Sequence[int]) -> Any:
        """Add labels to a PR (its issue). Gitea keeps labels already present."""
        return self.call(
            "POST",
            self.repo_path(owner, repo, f"/issues/{int(number)}/labels"),
            body={"labels": list(label_ids)},
        )


def _error_detail(exc: urllib.error.HTTPError) -> str:
    detail = exc.reason if isinstance(exc.reason, str) else ""
    try:
        body = exc.read()
        parsed = json.loads(body) if body else None
        if isinstance(parsed, dict) and isinstance(parsed.get("message"), str):
            detail = parsed["message"]
    except Exception:  # noqa: BLE001 -- the status code is the signal
        pass
    detail = " ".join(redact(str(detail)).split())
    return detail[:MESSAGE_MAX] or f"HTTP {exc.code}"


def _ref(side: Any) -> str | None:
    return side.get("ref") if isinstance(side, dict) else None


def _pr_matches(pr: Any, owner: str, repo: str, head: str, base: str) -> bool:
    if not isinstance(pr, dict):
        return False
    head_side, base_side = pr.get("head"), pr.get("base")
    if _ref(head_side) != head or _ref(base_side) != base:
        return False
    # Same repo, not a fork whose branch happens to share the name.
    head_repo = head_side.get("repo") if isinstance(head_side, dict) else None
    if isinstance(head_repo, dict) and isinstance(head_repo.get("full_name"), str):
        return head_repo["full_name"].lower() == f"{owner}/{repo}".lower()
    head_id = head_side.get("repo_id") if isinstance(head_side, dict) else None
    base_id = base_side.get("repo_id") if isinstance(base_side, dict) else None
    return head_id is not None and head_id == base_id


# --------------------------------------------------------------------------
# commands


def sanitize_title(raw: str | None) -> str:
    title = " ".join((raw or "").split())
    if not title:
        raise GiteaError("title_empty", "--title is empty after sanitizing")
    return title[:TITLE_MAX]


def read_body(path: str | None) -> str:
    """The PR description. A missing or blank one is refused, before the token is read."""
    if path is None:
        problem = "--body-file is missing"
    elif not path:
        problem = "--body-file is an empty path (a variable set in an earlier shell call is gone)"
    else:
        try:
            body = Path(path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise GiteaError("body_unreadable", f"--body-file {path} cannot be read ({type(exc).__name__})") from None
        if body.strip():
            return body
        problem = f"--body-file {path} " + ("holds only white space" if body else "is an empty file")
    raise GiteaError(
        "body_empty",
        f"{problem}; write the description to a file and pass its path with --body-file, in the same shell call",
    )


def sanitize_labels(raw: Sequence[str] | None) -> list[str]:
    """Label names, stripped and de-duplicated in order. Checked before the token is read."""
    labels: list[str] = []
    for name in raw or ():
        name = " ".join(name.split())
        if not name:
            raise GiteaError("label_empty", "--label is empty after sanitizing")
        if name not in labels:
            labels.append(name)
    return labels


def _label_names(items: Any) -> set[str]:
    if not isinstance(items, list):
        return set()
    return {item["name"] for item in items if isinstance(item, dict) and isinstance(item.get("name"), str)}


def fill_empty_body(client: GiteaClient, origin: Origin, pr: Mapping[str, Any], created: bool, body: str) -> bool:
    """Give a reused PR with an empty description this one; return whether it did.

    A description with text is somebody's own and stays. One the server didn't
    send, or sent as something other than a string or null, is unknown and
    stays too.
    """
    if created or "body" not in pr:
        return False
    current = pr["body"]
    if current is not None and (not isinstance(current, str) or current.strip()):
        return False
    url = pr.get("html_url") or pr.get("url")
    number = pr.get("number")
    try:
        if not isinstance(number, int):
            raise GiteaError("api_error", "the server sent no PR number")
        client.set_pr_body(origin.owner, origin.repo, number, body)
    except GiteaError as exc:
        raise GiteaError(
            exc.code,
            f"PR #{number} ({url}) is open but its description is still empty ({exc.code}: {exc.message}); "
            "run open-pr again",
            {"pr_url": url, "pr_number": number, "created": created},
        ) from None
    return True


def apply_labels(client: GiteaClient, origin: Origin, pr: Mapping[str, Any], created: bool, wanted: Sequence[str]) -> list[str]:
    """Put every `wanted` label on the PR; return them.

    Runs after the PR exists, so every failure carries the PR's url and number
    for an operator to label by hand. Labels the repo does have are still
    added when another is missing.
    """
    if not wanted:
        return []
    url = pr.get("html_url") or pr.get("url")
    number = pr.get("number")
    where = f"PR #{number} ({url})"
    extra = {"pr_url": url, "pr_number": number, "created": created}
    if not isinstance(number, int):
        raise GiteaError("label_failed", f"{where} has no PR number to label", extra)

    present = _label_names(pr.get("labels"))
    to_add = [name for name in wanted if name not in present]
    if not to_add:
        return list(wanted)

    try:
        ids_by_name: dict[str, int] = {}
        for label in client.list_labels(origin.owner, origin.repo):
            name, label_id = label.get("name"), label.get("id")
            if isinstance(name, str) and isinstance(label_id, int):
                ids_by_name.setdefault(name, label_id)
        missing = [name for name in to_add if name not in ids_by_name]
        found = [ids_by_name[name] for name in to_add if name in ids_by_name]
        if found:
            client.add_labels(origin.owner, origin.repo, number, found)
    except GiteaError as exc:
        raise GiteaError(
            "label_failed",
            f"{where} is open but labelling it failed ({exc.code}: {exc.message}); add {', '.join(to_add)} by hand",
            {**extra, "cause": exc.code},
        ) from None

    if missing:
        applied = [name for name in wanted if name not in missing]
        raise GiteaError(
            "label_missing",
            f"{where} is open but {origin.full_name} has no label named {', '.join(repr(n) for n in missing)}; "
            "create it or add the right label by hand",
            {**extra, "missing": missing, "labels": applied},
        )
    return list(wanted)


def pr_result(
    pr: Mapping[str, Any],
    created: bool,
    body_set: bool,
    head: str,
    base: str,
    api_base: str,
    origin: Origin,
    labels: Sequence[str] = (),
) -> dict:
    return {
        "url": pr.get("html_url") or pr.get("url"),
        "number": pr.get("number"),
        "state": pr.get("state"),
        "created": created,
        "body_set": body_set,
        "labels": list(labels),
        "head": head,
        "base": base,
        "api_base": api_base,
        "owner": origin.owner,
        "repo": origin.repo,
        "forge": "gitea",
    }


def cmd_parse_origin(args: argparse.Namespace, env: Mapping[str, str], git: GitRunner, warn) -> dict:
    origin = parse_origin(resolve_origin_url(args.origin, args.cwd, git))
    api_base = resolve_api_base(origin, args.base_url, env)
    return {
        "api_base": api_base,
        "owner": origin.owner,
        "repo": origin.repo,
        "host": origin.host,
        "port": origin.port,
        "origin_kind": origin.kind,
        "forge": "gitea",
    }


def cmd_open_pr(
    args: argparse.Namespace,
    env: Mapping[str, str],
    git: GitRunner,
    warn: Callable[[str], None],
    opener: urllib.request.OpenerDirector | None = None,
) -> dict:
    origin = parse_origin(resolve_origin_url(args.origin, args.cwd, git))
    api_base = resolve_api_base(origin, args.base_url, env)
    base = resolve_base_branch(args.base, args.cwd, git)
    head = resolve_head(args.head, base, args.cwd, git)
    title = sanitize_title(args.title)
    body = read_body(args.body_file)
    labels = sanitize_labels(args.label)

    # The only place the token is read, after every token-free check passed.
    token = read_token(resolve_token_path(args.token_file, env), warn)
    client = GiteaClient(api_base, token, opener=opener, timeout=args.timeout)

    pr, created = _find_or_create(client, origin, head, base, title, body)
    body_set = fill_empty_body(client, origin, pr, created, body)
    applied = apply_labels(client, origin, pr, created, labels)
    return pr_result(pr, created, body_set, head, base, api_base, origin, applied)


def _find_or_create(
    client: GiteaClient, origin: Origin, head: str, base: str, title: str, body: str
) -> tuple[dict, bool]:
    existing = client.find_open_pr(origin.owner, origin.repo, head, base)
    if existing is not None:
        return existing, False
    try:
        return client.create_pr(origin.owner, origin.repo, head, base, title, body), True
    except GiteaError as exc:
        if exc.code not in ("http_409", "http_422"):
            raise
        raced = client.find_open_pr(origin.owner, origin.repo, head, base)
        if raced is None:
            raise
        return raced, False


def pr_state(pr: Mapping[str, Any]) -> str:
    if pr.get("merged") is True:
        return "merged"
    return "open" if pr.get("state") == "open" else "closed"


def pr_status_result(pr: Mapping[str, Any]) -> dict:
    head = pr.get("head") if isinstance(pr.get("head"), dict) else {}
    return {
        "number": pr.get("number"),
        "url": pr.get("html_url") or pr.get("url"),
        "state": pr_state(pr),
        "merged": pr.get("merged") is True,
        "head_sha": head.get("sha"),
        "head_ref": head.get("ref"),
        "forge": "gitea",
    }


def _read_client(args: argparse.Namespace, env: Mapping[str, str], warn, opener) -> GiteaClient:
    api_base = _normalize_base_url(args.api_base, "--api-base")
    token = read_token(resolve_token_path(args.token_file, env), warn)
    return GiteaClient(api_base, token, opener=opener, timeout=args.timeout)


def _positive(number: int, flag: str) -> int:
    if number <= 0:
        raise GiteaError("number_invalid", f"{flag} must be a positive integer")
    return number


def map_status(item: Any) -> dict:
    item = item if isinstance(item, dict) else {}
    raw = str(item.get("status") or item.get("state") or "").lower()
    return {
        "name": " ".join(str(item.get("context") or "").split()) or "(unnamed)",
        "state": STATUS_STATES.get(raw, "fail"),
        "status": raw,
        "url": item.get("target_url") or "",
        "description": " ".join(str(item.get("description") or "").split())[:MESSAGE_MAX],
    }


RUN_URL = re.compile(r"/actions/runs/(\d+)(?:/|$)")
CANCELLED = ("has been cancelled", "has been canceled")
# A workflow that is started again cancels its older run, and the two post their
# statuses within seconds of each other, in any order.
CANCELLED_GRACE_SECONDS = 300.0


def _run_and_id(item: Mapping[str, Any]) -> tuple[int, int] | None:
    """(Actions run, status id): the order of one context's statuses, or None."""
    match = RUN_URL.search(str(item.get("target_url") or ""))
    number = item.get("id")
    return (int(match.group(1)), number) if match and isinstance(number, int) else None


def _newest_run(item: Any, history: Sequence[Mapping[str, Any]]) -> Any:
    """The last status of the newest run of `item`'s context.

    The server's own view takes the status that was posted last. That can be the
    "Has been cancelled" of a run that a newer one has already replaced.
    """
    if not isinstance(item, dict) or _run_and_id(item) is None:
        return item
    same = [old for old in history if old.get("context") == item.get("context") and _run_and_id(old)]
    return max([item, *same], key=_run_and_id)


def _just_cancelled(item: Any, now: float) -> bool:
    """Cancelled moments ago, so the run that replaces it may not have posted yet."""
    if not isinstance(item, dict) or str(item.get("description") or "").strip().lower() not in CANCELLED:
        return False
    try:
        posted = datetime.fromisoformat(str(item.get("created_at") or "").replace("Z", "+00:00"))
    except ValueError:
        return False
    if posted.tzinfo is None:
        posted = posted.replace(tzinfo=timezone.utc)
    return abs(now - posted.timestamp()) < CANCELLED_GRACE_SECONDS


def settle_reds(client: GiteaClient, owner: str, repo: str, sha: str, statuses: Sequence[Any], now: float) -> list[dict]:
    """Map the statuses, after a second look at each red one."""
    checks = [map_status(item) for item in statuses]
    if not any(check["state"] == "fail" for check in checks):
        return checks
    try:
        history = client.status_history(owner, repo, sha)
    except GiteaError as exc:
        if exc.code != "http_404":
            raise
        history = []  # a server without the list: its own view stands
    for index, check in enumerate(checks):
        if check["state"] != "fail":
            continue
        newest = _newest_run(statuses[index], history)
        checks[index] = map_status(newest)
        if checks[index]["state"] == "fail" and _just_cancelled(newest, now):
            checks[index]["state"] = "pending"
    return checks


def cmd_pr_status(args, env, git, warn, opener=None) -> dict:
    number = _positive(args.number, "--number")
    client = _read_client(args, env, warn, opener)
    return pr_status_result(client.get_pr(args.owner, args.repo, number))


def cmd_ci_status(args, env, git, warn, opener=None) -> dict:
    number = _positive(args.number, "--number")
    client = _read_client(args, env, warn, opener)
    status = pr_status_result(client.get_pr(args.owner, args.repo, number))
    head_sha = status["head_sha"]
    if not head_sha:
        raise GiteaError("api_error", f"GET pulls/{number}: no head sha")
    combined, statuses = client.commit_statuses(args.owner, args.repo, head_sha)
    return {
        "pr_state": status["state"],
        "head_sha": head_sha,
        "head_ref": status["head_ref"],
        "combined_state": combined,
        "checks": settle_reds(client, args.owner, args.repo, head_sha, statuses, time.time()),
        "forge": "gitea",
    }


JOB_URL = re.compile(r"/actions/runs/(?P<run>\d+)/jobs/(?P<job>\d+)/?$")


def tail_text(text: str, lines: int = LOG_TAIL_LINES, limit: int = LOG_TAIL_BYTES) -> str:
    tail = "\n".join(text.splitlines()[-lines:])
    data = tail.encode("utf-8")
    if len(data) > limit:
        tail = data[-limit:].decode("utf-8", errors="ignore")
    return tail


def cmd_ci_log_tail(args, env, git, warn, opener=None) -> dict:
    api_base = _normalize_base_url(args.api_base, "--api-base")
    try:
        target = urllib.parse.urlsplit(args.target_url or "")
        base = urllib.parse.urlsplit(api_base)
        same = (target.scheme, target.netloc.lower()) == (base.scheme, base.netloc.lower())
    except ValueError:
        same = False
    if not same:
        raise GiteaError("target_url_foreign", "--target-url is not on the --api-base host; refusing to send the token there")
    prefix = base.path.rstrip("/") + f"/{args.owner}/{args.repo}"
    match = JOB_URL.search(target.path)
    if not target.path.startswith(prefix + "/") or not match:
        return {"tail": None, "reason": "not_an_actions_job_url"}
    client = _read_client(args, env, warn, opener)
    try:
        jobs = client.call("GET", client.repo_path(args.owner, args.repo, f"/actions/runs/{match.group('run')}/jobs"))
        items = jobs.get("jobs") if isinstance(jobs, dict) else None
        index = int(match.group("job"))
        if not isinstance(items, list) or index >= len(items) or not isinstance(items[index], dict):
            return {"tail": None, "reason": "job_not_found"}
        job_id = items[index].get("id")
        raw = client.call_raw("GET", client.repo_path(args.owner, args.repo, f"/actions/jobs/{job_id}/logs"))
    except GiteaError as exc:
        return {"tail": None, "reason": exc.code}
    return {"tail": redact(tail_text(raw.decode("utf-8", errors="replace"))), "reason": None}


def cmd_merge(
    args: argparse.Namespace,
    env: Mapping[str, str],
    git: GitRunner,
    warn: Callable[[str], None],
    opener: urllib.request.OpenerDirector | None = None,
) -> dict:
    origin = parse_origin(resolve_origin_url(args.origin, args.cwd, git))
    api_base = resolve_api_base(origin, args.base_url, env)
    number = _positive(args.number, "--number")
    head_sha = (args.head_sha or "").strip()
    if not re.fullmatch(r"[0-9a-fA-F]{7,64}", head_sha):
        raise GiteaError("head_sha_invalid", "--head-sha must be a hex commit sha")

    # The only place the merge token is read, after every token-free check passed.
    token = read_token(resolve_token_path(args.token_file, env), warn)
    client = GiteaClient(api_base, token, opener=opener, timeout=args.timeout)
    client.merge_pr(origin.owner, origin.repo, number, head_sha)
    return {
        "merged": True,
        "number": number,
        "head_sha": head_sha,
        "api_base": api_base,
        "owner": origin.owner,
        "repo": origin.repo,
        "forge": "gitea",
    }


# Looked up by name at call time, so tests can replace a command function.
COMMANDS = {
    "parse-origin": "cmd_parse_origin",
    "open-pr": "cmd_open_pr",
    "pr-status": "cmd_pr_status",
    "ci-status": "cmd_ci_status",
    "ci-log-tail": "cmd_ci_log_tail",
    "merge": "cmd_merge",
}


def dispatch(args, env, git, warn, opener) -> dict:
    command = globals()[COMMANDS[args.command]]
    if args.command == "parse-origin":
        return command(args, env, git, warn)
    return command(args, env, git, warn, opener)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="gitea_pr.py",
        description="Find or create Gitea pull requests. The token is read only from a file.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    def common(p: argparse.ArgumentParser) -> None:
        p.add_argument("--origin", help="origin URL (default: git remote get-url origin)")
        p.add_argument("--base-url", help=f"Gitea web base URL (default: ${BASE_URL_ENV}, else derived from an http(s) origin)")
        p.add_argument("--cwd", help="git checkout to inspect (default: current directory)")

    parse = sub.add_parser("parse-origin", help="print api_base/owner/repo derived from origin; reads no token")
    common(parse)

    open_pr = sub.add_parser("open-pr", help="find the open PR for head->base, or create it")
    common(open_pr)
    open_pr.add_argument("--head", help="head branch (default: current branch)")
    open_pr.add_argument("--base", help="base branch; pass the rig default_branch (fallback: origin/HEAD)")
    open_pr.add_argument("--title", required=True, help="PR title; whitespace is collapsed, capped at 255 chars")
    open_pr.add_argument("--body-file", help="file holding the PR description; required, and must not be blank")
    open_pr.add_argument(
        "--label",
        action="append",
        default=[],
        metavar="NAME",
        help="existing repo label to add to the PR, by name (repeatable)",
    )
    open_pr.add_argument("--token-file", help=f"token file (default: ${TOKEN_FILE_ENV}, else {DEFAULT_TOKEN_PATH})")
    open_pr.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help="per-request timeout in seconds")

    def read_flags(p: argparse.ArgumentParser) -> None:
        p.add_argument("--api-base", required=True, help="Gitea web base URL, e.g. https://gitea.example")
        p.add_argument("--owner", required=True)
        p.add_argument("--repo", required=True)
        p.add_argument("--number", type=int, required=True, help="PR number")
        p.add_argument("--token-file", help=f"token file (default: ${TOKEN_FILE_ENV}, else {DEFAULT_TOKEN_PATH})")
        p.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help="per-request timeout in seconds")

    read_flags(sub.add_parser("pr-status", help="read one PR's state and head; read-only"))
    read_flags(sub.add_parser("ci-status", help="read one PR's head commit statuses; read-only"))
    log_tail = sub.add_parser("ci-log-tail", help="best-effort tail of an Actions job log on the same host")
    read_flags(log_tail)
    log_tail.add_argument("--target-url", required=True, help="a status target_url on the --api-base host")

    merge = sub.add_parser("merge", help="squash-merge a PR at --head-sha and delete its branch")
    common(merge)
    merge.add_argument("--number", type=int, required=True, help="PR number")
    merge.add_argument("--head-sha", required=True, help="merge only if the PR head is still this sha")
    merge.add_argument("--token-file", help=f"token file (default: ${TOKEN_FILE_ENV}, else {DEFAULT_TOKEN_PATH})")
    merge.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT, help="per-request timeout in seconds")
    return parser


def _emit_error(code: str, message: str, stderr, extra: Mapping[str, Any] | None = None) -> int:
    line = {**(extra or {}), "error": code, "message": redact(message)}
    stderr.write(redact(json.dumps(line, sort_keys=True)) + "\n")
    return EXIT_ERROR


def main(
    argv: Sequence[str] | None = None,
    *,
    env: Mapping[str, str] | None = None,
    stdout=None,
    stderr=None,
    git: GitRunner = run_git,
    opener: urllib.request.OpenerDirector | None = None,
) -> int:
    env = os.environ if env is None else env
    stdout = stdout or sys.stdout
    stderr = stderr or sys.stderr

    def warn(message: str) -> None:
        stderr.write(json.dumps({"warning": redact(message)}) + "\n")

    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return int(exc.code or 0) and EXIT_ERROR
    try:
        result = dispatch(args, env, git, warn, opener)
    except GiteaError as exc:
        return _emit_error(exc.code, exc.message, stderr, exc.extra)
    except Exception as exc:  # noqa: BLE001 -- never print a raw traceback
        if env.get(DEBUG_ENV) == "1":
            import traceback

            stderr.write(redact(traceback.format_exc()))
        return _emit_error("internal_error", type(exc).__name__, stderr)
    stdout.write(redact(json.dumps(result, sort_keys=True)) + "\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
