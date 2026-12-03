"""Diff-only PR reviewer for Nesti's pr-reviewer plugin.

Receives Nesti's signed ``github.pull_request.ready`` delivery on ``POST /webhook/github``, sends the
PR title, body and line-numbered diff to OpenRouter in one call, applies the rank/type labels and
posts exactly one ``COMMENT`` review. Standard library only.
"""

import hashlib
import hmac
import json
import logging
import os
import queue
import re
import sys
import threading
import urllib.error
import urllib.request
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any, Mapping, Optional

GITHUB_API = "https://api.github.com"
OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
PORT = 8080
SYSTEM_PROMPT_PATH = "/config/system_prompt.md"
GITHUB_TIMEOUT = 30
LLM_TIMEOUT = 900
MAX_BODY_BYTES = 1048576
MAX_DIFF_CHARS = 120000
MAX_FILE_PAGES = 30
RANKS = ("p0", "p1", "p2", "p3")
TYPES = ("feat", "fix", "docs", "refactor", "perf", "test", "chore", "ci", "build")
ACTIONS = ("opened", "reopened", "ready_for_review")
REPO_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9._-]{1,100}$")  # same as scripts/configure.py
_HUNK_RE = re.compile(r"^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@")
EFFORTS = ("none", "minimal", "low", "medium", "high", "xhigh")

logger = logging.getLogger("pr-reviewer")


# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Config:
    webhook_secret: bytes
    github_token: str
    openrouter_key: str
    bot_login: str
    nesti_login: str
    repo: str
    model: str
    system_prompt: str
    effort: Optional[str] = None
    github_api: str = GITHUB_API
    openrouter_url: str = OPENROUTER_URL


_REQUIRED = ("GITHUB_WEBHOOK_SECRET", "GITHUB_TOKEN", "OPENROUTER_API_KEY", "REVIEWER_BOT_LOGIN",
             "REVIEWER_NESTI_LOGIN", "REVIEWER_REPO", "REVIEWER_MODEL")


def parse_model_spec(spec: str) -> "tuple[str, Optional[str]]":
    """``[openrouter/]<model-id>[:<effort>]`` → (OpenRouter model id, reasoning effort or None)."""
    model = spec.strip()
    if model.startswith("openrouter/"):
        model = model[len("openrouter/"):]
    effort = None
    head, sep, tail = model.rpartition(":")
    if sep and tail in EFFORTS:
        model, effort = head, tail
    return model, effort


def load_config(env: Mapping[str, str], prompt_path: str) -> Config:
    """Validated settings; raises ValueError."""
    values = {key: env.get(key, "").strip() for key in _REQUIRED}
    missing = [key for key, value in values.items() if not value]
    if missing:
        raise ValueError("missing settings: %s" % ", ".join(missing))
    if not REPO_RE.match(values["REVIEWER_REPO"]):
        raise ValueError("REVIEWER_REPO must be one owner/repo")
    try:
        with open(prompt_path, encoding="utf-8") as handle:
            prompt = handle.read()
    except (OSError, ValueError) as exc:
        raise ValueError("cannot read the system prompt %s: %s" % (prompt_path, exc)) from exc
    if not prompt.strip():
        raise ValueError("the system prompt %s is empty" % prompt_path)
    model, effort = parse_model_spec(values["REVIEWER_MODEL"])
    if not model:
        raise ValueError("REVIEWER_MODEL has no model id: %r" % values["REVIEWER_MODEL"])
    return Config(webhook_secret=values["GITHUB_WEBHOOK_SECRET"].encode("utf-8"),
                  github_token=values["GITHUB_TOKEN"], openrouter_key=values["OPENROUTER_API_KEY"],
                  bot_login=values["REVIEWER_BOT_LOGIN"].lower(), nesti_login=values["REVIEWER_NESTI_LOGIN"].lower(),
                  repo=values["REVIEWER_REPO"].lower(), model=model, system_prompt=prompt, effort=effort)


# ---------------------------------------------------------------------------
# Diff helpers
# ---------------------------------------------------------------------------

def _walk(patch: str):
    """Yield (kind, old, new, raw) for hunk lines; kind in 'hunk', 'skip', '+', '-', ' '."""
    old_line: Optional[int] = None
    new_line: Optional[int] = None
    for raw in patch.splitlines():
        m = _HUNK_RE.match(raw)
        if m:
            old_line, new_line = int(m.group(1)), int(m.group(2))
            yield "hunk", old_line, new_line, raw
            continue
        in_hunk = new_line is not None and old_line is not None
        if not in_hunk:
            continue
        if raw.startswith("\\"):
            yield "skip", old_line, new_line, raw
            continue
        if raw.startswith("+"):
            yield "+", old_line, new_line, raw
            new_line += 1
        elif raw.startswith("-"):
            yield "-", old_line, new_line, raw
            old_line += 1
        else:
            yield " ", old_line, new_line, raw
            new_line += 1
            old_line += 1


# Derived in part from robomp (MIT); see prompts/NOTICE.
def anchorable_lines(patch: str) -> tuple[frozenset[int], frozenset[int]]:
    """(RIGHT, LEFT) line sets GitHub accepts review comments on.

    RIGHT = new-file numbers of added and in-hunk context lines; LEFT = old-file numbers of removed
    and in-hunk context lines. ``+++``/``---`` are file headers only before the first hunk.
    """
    right: set[int] = set()
    left: set[int] = set()
    for kind, old, new, _ in _walk(patch):
        if kind in ("+", " "):
            right.add(new)
        if kind in ("-", " "):
            left.add(old)
    return frozenset(right), frozenset(left)


def filter_comments(comments: list[dict], files: list[dict]) -> tuple[list[dict], list[dict]]:
    """(kept, dropped): a comment is kept only on a line inside its file's visible hunks."""
    by_path = {f.get("filename"): f for f in files}
    cache: dict[str, tuple[frozenset[int], frozenset[int]]] = {}
    kept: list[dict] = []
    dropped: list[dict] = []
    for c in comments:
        entry = by_path.get(c["path"])
        if entry is None or not entry.get("patch"):
            dropped.append(c)  # unknown path, or a file the model never saw lines of: fail closed
            continue
        if c["path"] not in cache:
            cache[c["path"]] = anchorable_lines(entry["patch"])
        right, left = cache[c["path"]]
        lines = right if c["side"] == "RIGHT" else left
        start = c.get("start_line")
        if c["line"] not in lines or (start is not None and (start >= c["line"] or start not in lines)):
            dropped.append(c)
            continue
        kept.append(c)
    return kept, dropped


def numbered_patch(patch: str) -> str:
    """The patch with each hunk line prefixed by its anchor (R<new> or L<old>)."""
    out = []
    for kind, old, new, raw in _walk(patch):
        if kind in ("hunk", "skip"):
            out.append(raw)
        elif kind == "+":
            out.append("+ R%d | %s" % (new, raw[1:]))
        elif kind == "-":
            out.append("- L%d | %s" % (old, raw[1:]))
        else:
            out.append("  R%d | %s" % (new, raw[1:]))
    return "\n".join(out)


def comment_payload(c: dict) -> dict:
    payload = {"path": c["path"], "line": c["line"], "side": c["side"], "body": no_mentions(c["body"])}
    if c.get("start_line") is not None:
        payload["start_line"] = c["start_line"]
        payload["start_side"] = c["side"]
    return payload


# ---------------------------------------------------------------------------
# Prompt I/O
# ---------------------------------------------------------------------------

def build_user_message(pr: dict, files: list[dict], budget: int = MAX_DIFF_CHARS) -> str:
    body = pr.get("body") or ""
    lines = ["# %s#%s: %s" % (pr["base"]["repo"]["full_name"], pr["number"], pr.get("title", "")), "",
             "Author: @%s · Head: `%s` → Base: `%s` · %s" % (pr["user"]["login"], pr["head"]["ref"],
                                                              pr["base"]["ref"], pr.get("html_url", "")),
             "", "## PR body", "", body if body.strip() else "(empty)", ""]
    blocks, not_shown, used = [], [], 0
    for f in files:
        name = f["filename"]
        patch = f.get("patch")
        if not patch:
            not_shown.append("- `%s`: no patch from GitHub (binary or too large)" % name)
            continue
        previous = ' previous="%s"' % f["previous_filename"] if f.get("previous_filename") else ""
        block = '<file path="%s" status="%s"%s>\n%s\n</file>' % (name, f.get("status", ""), previous,
                                                                 numbered_patch(patch))
        if used + len(block) > budget:
            not_shown.append("- `%s`: diff budget exceeded" % name)
            continue
        used += len(block)
        blocks.append(block)
    lines += ["## Diff (%d of %d files)" % (len(blocks), len(files)), ""]
    lines += blocks
    if not_shown:
        lines += ["", "## Not shown", ""] + not_shown
    return "\n".join(lines) + "\n"


def _positive_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def parse_review(text: str) -> dict:
    """The model's JSON reply, validated; raises ValueError."""
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end < start:
        raise ValueError("no JSON object in the reply")
    data = json.loads(text[start:end + 1])  # json.JSONDecodeError is a ValueError
    if not isinstance(data, dict):
        raise ValueError("the reply is not a JSON object")
    rank = data.get("rank")
    rank = rank.strip().lower() if isinstance(rank, str) else ""
    if rank not in RANKS:
        raise ValueError("invalid rank %r" % data.get("rank"))
    kind = data.get("type")
    kind = kind.strip().lower() if isinstance(kind, str) else ""
    if kind not in TYPES:
        raise ValueError("invalid type %r" % data.get("type"))
    summary = data.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        raise ValueError("missing summary")
    items = data.get("comments", [])
    if not isinstance(items, list):
        raise ValueError("comments is not a list")
    comments = []
    for item in items:
        if not (isinstance(item, dict) and isinstance(item.get("path"), str) and item["path"].strip()
                and _positive_int(item.get("line")) and isinstance(item.get("body"), str) and item["body"].strip()
                and item.get("side", "RIGHT") in ("RIGHT", "LEFT")
                and ("start_line" not in item or _positive_int(item["start_line"]))):
            logger.warning("skipping malformed comment: %r", item)
            continue
        comment = {"path": item["path"].strip(), "line": item["line"], "side": item.get("side", "RIGHT"),
                   "body": item["body"].strip()}
        if "start_line" in item:
            comment["start_line"] = item["start_line"]
        comments.append(comment)
    return {"rank": rank, "type": kind, "summary": summary.strip(), "comments": comments}


_MENTION_RE = re.compile(r"@(?=[A-Za-z0-9])")


def no_mentions(text: str) -> str:
    """A zero-width joiner after each @ that would ping a user or team on GitHub; idempotent."""
    return _MENTION_RE.sub("@\u200d", text)


def _code_span(text: str) -> str:
    """``text`` as a Markdown code span its own backticks cannot close."""
    if "`" not in text:
        return "`%s`" % text
    fence = "`" * (max(len(run) for run in re.findall("`+", text)) + 1)
    return "%s %s %s" % (fence, text, fence)


def review_body(summary: str, dropped: list[dict], heading: str = "Not anchored to diff") -> str:
    summary = no_mentions(summary)
    if not dropped:
        return summary
    return summary + "\n\n## %s\n" % heading + "\n".join(
        "- **%s**: %s" % (_code_span(no_mentions(re.sub(r"[\r\n]", " ", "%s:%s" % (c["path"], c["line"])))),
                          no_mentions(c["body"])) for c in dropped)


# ---------------------------------------------------------------------------
# GitHub client
# ---------------------------------------------------------------------------

class GitHubError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__("GitHub %d: %s" % (status, message))
        self.status = status
        self.message = message


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect with the bot token."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


class GitHub:
    def __init__(self, token: str, api: str) -> None:
        self._token = token
        self._api = api.rstrip("/")

    def request(self, method: str, path: str, body: Any = None) -> Any:
        data = None if body is None else json.dumps(body).encode("utf-8")
        req = urllib.request.Request(self._api + path, data=data, method=method, headers={
            "Authorization": "Bearer %s" % self._token, "Accept": "application/vnd.github+json",
            "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "nesti-pr-reviewer",
            "Content-Type": "application/json"})
        try:
            with _OPENER.open(req, timeout=GITHUB_TIMEOUT) as response:
                raw = response.read()
        except urllib.error.HTTPError as exc:
            raise GitHubError(exc.code, exc.read().decode("utf-8", "replace")[:300]) from exc
        except (urllib.error.URLError, OSError) as exc:
            raise GitHubError(0, str(exc)) from exc
        return json.loads(raw.decode("utf-8")) if raw.strip() else None

    def paginate(self, path: str, max_pages: int) -> list:
        items: list = []
        sep = "&" if "?" in path else "?"
        for page in range(1, max_pages + 1):
            batch = self.request("GET", "%s%sper_page=100&page=%d" % (path, sep, page))
            items.extend(batch)
            if len(batch) < 100:
                break
        return items


# ---------------------------------------------------------------------------
# Model call
# ---------------------------------------------------------------------------

def call_model(cfg: Config, user_message: str) -> str:
    payload: "dict[str, Any]" = {"model": cfg.model, "messages": [{"role": "system", "content": cfg.system_prompt},
                                                                  {"role": "user", "content": user_message}]}
    if cfg.effort:
        payload["reasoning"] = {"effort": cfg.effort}
    logger.info("model call: model %s, effort %s", cfg.model, cfg.effort or "default")
    body = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(cfg.openrouter_url, data=body, method="POST", headers={
        "Authorization": "Bearer %s" % cfg.openrouter_key, "Content-Type": "application/json",
        "User-Agent": "nesti-pr-reviewer"})
    raw = b""
    try:
        with _OPENER.open(req, timeout=LLM_TIMEOUT) as response:
            raw = response.read()
        reply = json.loads(raw.decode("utf-8"))
        logger.info("model reply: model %s", reply.get("model") if isinstance(reply, dict) else None)
        content = reply["choices"][0]["message"]["content"]
    except urllib.error.HTTPError as exc:
        raise RuntimeError("OpenRouter %d: %s" % (exc.code, exc.read().decode("utf-8", "replace")[:300])) from exc
    except (urllib.error.URLError, OSError) as exc:
        raise RuntimeError("OpenRouter 0: %s" % exc) from exc
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise RuntimeError("OpenRouter 200: no content: %s" % raw.decode("utf-8", "replace")[:300]) from exc
    if not isinstance(content, str) or not content:
        raise RuntimeError("OpenRouter 200: no content: %s" % raw.decode("utf-8", "replace")[:300])
    return content


# ---------------------------------------------------------------------------
# Review flow
# ---------------------------------------------------------------------------

def review_pr(cfg: Config, gh: GitHub, number: int) -> None:
    base = "/repos/%s" % cfg.repo
    pr = gh.request("GET", "%s/pulls/%d" % (base, number))
    if pr.get("state") != "open" or pr.get("draft"):
        logger.info("skipping %s#%d: state %s, draft %s", cfg.repo, number, pr.get("state"), pr.get("draft"))
        return
    head = pr["head"]["sha"]
    for review in gh.paginate("%s/pulls/%d/reviews" % (base, number), 10):
        if str((review.get("user") or {}).get("login", "")).lower() == cfg.bot_login and review.get("commit_id") == head:
            logger.info("already reviewed %s", head)
            return
    files = gh.paginate("%s/pulls/%d/files" % (base, number), MAX_FILE_PAGES)
    text = call_model(cfg, build_user_message(pr, files))
    try:
        review = parse_review(text)
    except ValueError as exc:
        logger.error("invalid model reply for %s#%d (%s): %s", cfg.repo, number, exc, text[:500])
        return
    try:
        gh.request("POST", "/repos/%s/issues/%d/labels" % (cfg.repo, number),
                   {"labels": ["triaged", "review:" + review["rank"], review["type"]]})
    except GitHubError as exc:
        logger.warning("labelling %s#%d failed: %s", cfg.repo, number, exc)
    kept, dropped = filter_comments(review["comments"], files)
    body = review_body(review["summary"], dropped)
    path = "%s/pulls/%d/reviews" % (base, number)
    fallback = False
    try:
        posted = gh.request("POST", path, {"commit_id": head, "event": "COMMENT", "body": body,
                                           "comments": [comment_payload(c) for c in kept]})
    except GitHubError as exc:
        if exc.status != 422:
            raise
        logger.warning("review with inline comments rejected (%s); posting them in the body", exc.message)
        fallback = True
        posted = gh.request("POST", path, {"commit_id": head, "event": "COMMENT", "comments": [],
                                           "body": review_body(body, kept, "Inline findings")})
    logger.info("reviewed %s#%d at %s: review %s, %d inline, %d not anchored%s", cfg.repo, number, head,
                (posted or {}).get("id"), len(kept), len(dropped), ", fallback" if fallback else "")


# ---------------------------------------------------------------------------
# Routing
# ---------------------------------------------------------------------------

def verify_signature(secret: bytes, body: bytes, header: Optional[str]) -> bool:
    return hmac.compare_digest(header or "", "sha256=" + hmac.new(secret, body, hashlib.sha256).hexdigest())


def route(cfg: Config, event_type: str, payload: dict) -> tuple[str, Any]:
    if event_type != "pull_request":
        return "skip", "not a pull_request event"
    action = payload.get("action")
    if action not in ACTIONS:
        return "skip", "action %s is not reviewed" % action
    if str((payload.get("repository") or {}).get("full_name", "")).lower() != cfg.repo:
        return "skip", "repository is not %s" % cfg.repo
    pull = payload.get("pull_request") or {}
    number = pull.get("number")
    if not _positive_int(number):
        return "skip", "no pull request number"
    author = str((pull.get("user") or {}).get("login", "")).lower()
    if author == cfg.bot_login:
        return "skip", "own pull request"
    if author != cfg.nesti_login:
        return "skip", "not opened by %s" % cfg.nesti_login
    if pull.get("draft"):
        return "skip", "draft"
    if pull.get("state") != "open":
        return "skip", "not open"
    return "queue", (number, str((pull.get("head") or {}).get("sha") or ""))


# ---------------------------------------------------------------------------
# Queue and server
# ---------------------------------------------------------------------------

class Reviewer:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        self.github = GitHub(cfg.github_token, cfg.github_api)
        self._queue: "queue.Queue[tuple]" = queue.Queue()
        self._pending: set = set()
        self._lock = threading.Lock()

    def submit(self, key: tuple) -> bool:
        with self._lock:
            if key in self._pending:
                return False
            self._pending.add(key)
        self._queue.put(key)
        return True

    def start(self) -> None:
        def loop() -> None:
            while True:
                self._run(self._queue.get())
        threading.Thread(target=loop, name="reviewer", daemon=True).start()

    def drain(self) -> None:
        while True:
            try:
                key = self._queue.get_nowait()
            except queue.Empty:
                return
            self._run(key)

    def _run(self, key: tuple) -> None:
        try:
            review_pr(self.cfg, self.github, key[0])
        except Exception:
            logger.exception("review of %s#%s failed", self.cfg.repo, key[0])
        finally:
            with self._lock:
                self._pending.discard(key)


def make_server(reviewer: Reviewer, host: str, port: int) -> ThreadingHTTPServer:
    class Handler(BaseHTTPRequestHandler):
        timeout = 30  # seconds per socket operation: a stalled body read cannot hold a thread

        def _reply(self, status: int, data: dict) -> None:
            raw = json.dumps(data).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

        def do_GET(self) -> None:
            if self.path == "/healthz":
                self._reply(200, {"status": "ok"})
            else:
                self._reply(404, {"error": "not found"})

        def do_POST(self) -> None:
            if self.path != "/webhook/github":
                self._reply(404, {"error": "not found"})
                return
            try:
                length = int(self.headers.get("Content-Length", ""))
            except ValueError:
                length = -1
            if length < 0 or length > MAX_BODY_BYTES:
                self._reply(413, {"error": "body too large"})
                return
            body = self.rfile.read(length)
            if not verify_signature(reviewer.cfg.webhook_secret, body, self.headers.get("X-Hub-Signature-256")):
                self._reply(401, {"error": "invalid signature"})
                return
            try:
                payload = json.loads(body.decode("utf-8"))
            except ValueError:
                payload = None
            if not isinstance(payload, dict):
                self._reply(400, {"error": "invalid JSON"})
                return
            delivery = self.headers.get("X-GitHub-Delivery", "")
            decision, value = route(reviewer.cfg, self.headers.get("X-GitHub-Event", ""), payload)
            if decision == "skip":
                logger.info("delivery %s skipped: %s", delivery, value)
                self._reply(202, {"delivery": delivery, "state": "skipped", "reason": value})
            elif reviewer.submit(value):
                logger.info("delivery %s queued: PR #%d at %s", delivery, value[0], value[1])
                self._reply(202, {"delivery": delivery, "state": "queued"})
            else:
                logger.info("delivery %s duplicate: PR #%d at %s already pending", delivery, value[0], value[1])
                self._reply(202, {"delivery": delivery, "state": "duplicate"})

        def do_PUT(self) -> None:
            self._reply(404, {"error": "not found"})

        do_DELETE = do_PATCH = do_HEAD = do_PUT

        def log_message(self, format: str, *args: Any) -> None:
            logger.debug(format, *args)

    return ThreadingHTTPServer((host, port), Handler)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    try:
        cfg = load_config(os.environ, SYSTEM_PROMPT_PATH)
    except ValueError as exc:
        print("pr-reviewer: %s" % exc, file=sys.stderr)
        return 1
    logger.info("model %s, effort %s", cfg.model, cfg.effort or "default")
    reviewer = Reviewer(cfg)
    reviewer.start()
    make_server(reviewer, "0.0.0.0", PORT).serve_forever()
    return 0


if __name__ == "__main__":
    sys.exit(main())
