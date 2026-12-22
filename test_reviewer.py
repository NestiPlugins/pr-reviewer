"""
test_reviewer.py – the pr-reviewer package: prompt build (with and without an author skill, with
project rules), prepare (reuse / build argv), configure (every enable check, outputs only on success,
GitHub checks against a local HTTP server), the review service (diff helpers, model-reply parsing,
and the webhook end to end against a local fake of GitHub and OpenRouter), and manifest/compose
invariants (real `docker compose config` when Docker is available).

With NESTI_CHECKOUT=/path/to/nesti it also validates the manifest with Nesti's own host CLI and
runs a real `install --trust` (prepare builds the small image) and `enable` without settings in a
temporary Nesti root: no container may exist afterwards, and the temporary image is removed.

Run:  python3 test_reviewer.py
"""

import ast
import contextlib
import dataclasses
import hashlib
import hmac
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "scripts"))

import configure  # noqa: E402
import prepare  # noqa: E402

_spec = importlib.util.spec_from_file_location("reviewer", ROOT / "service" / "reviewer.py")
reviewer = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(reviewer)

SHA = "96608e078b2d5ea607c5c3b8b5a54d1c1fba6846"
TASK = (ROOT / "prompts" / "review_task.md").read_text(encoding="utf-8")
PONYTAIL_TEXT = ("---\nname: ponytail\n---\n\n# Ponytail\n\n## Level: ULTRA\nBuild the smallest thing.\n\n"
                 "## Nesti phase contract\nEmit FILE blocks only.\n")
TOKEN = "ghp_test-token-value"


def skill(name="ponytail", package="ponytail", arguments=None, text=PONYTAIL_TEXT, phases=("plan", "code")):
    return {"package": package, "skill": name, "revision": SHA, "ref": "v5", "arguments": dict(arguments or {}),
            "phases": list(phases), "text": text}


def nesti_provenance(s):
    """graph/nodes.py's PR provenance for one snapshot entry (the line the reviewer compares against)."""
    return f"{s['package']}/{s['skill']}@{s['revision']}" + (
        f" ({', '.join(f'{k}={v}' for k, v in sorted(s['arguments'].items()))})" if s["arguments"] else "")


def build(skills, rules=()):
    return configure.build_system_prompt(str(ROOT), skills, list(rules))


class PromptBuild(unittest.TestCase):
    def test_without_author_skill_only_the_reviewer_contract(self):
        text = build([])
        self.assertTrue(text.startswith(TASK), "review task first, byte for byte")
        self.assertIn("## No author standard", text)
        self.assertIn("# Review contract", text)
        self.assertNotIn("<author_standard", text)
        self.assertNotIn("worked to the standard", text)

    def test_author_skill_text_verbatim_with_provenance(self):
        text = build([skill(arguments={"level": "ultra"})])
        self.assertTrue(text.startswith(TASK))
        self.assertIn("<author_standard>\nprovenance: ponytail/ponytail@%s (level=ultra)\nphases: plan, code\n\n%s"
                      "</author_standard>" % (SHA, PONYTAIL_TEXT), text)
        self.assertIn("## Nesti phase contract\nEmit FILE blocks only.", text, "no heading parsing: text unmodified")
        self.assertIn("## Using the author standard", text)
        self.assertIn("### Provenance check", text)
        self.assertNotIn("## No author standard", text)
        self.assertLess(text.index("</author_standard>"), text.index("# Review contract"))

    def test_provenance_matches_nestis_pr_line(self):
        for args in ({}, {"level": "lite"}, {"b": "2", "a": "1"}, {"note": "a&b \"q\" 'x' <y>"}):
            s = skill(arguments=args)
            self.assertEqual(configure.provenance(s), nesti_provenance(s))
            self.assertIn("\nprovenance: %s\n" % nesti_provenance(s), build([s]), "byte-identical to the PR entry")

    def test_several_skills_keep_runtime_order(self):
        text = build([skill(package="b", name="two", text="Two.\n"), skill(package="a", name="one", text="One.")])
        self.assertLess(text.index("b/two@"), text.index("a/one@"))
        self.assertIn("phases: plan, code\n\nOne.\n</author_standard>", text, "a missing final newline is added once")

    def test_project_rules_are_embedded_last(self):
        text = build([], [("a.md", "A"), ("b.md", "B\n")])
        contract = text.index("# Review contract")
        a = text.index('<project_rule file="a.md">\nA\n</project_rule>\n')
        b = text.index('<project_rule file="b.md">\nB\n</project_rule>\n')
        self.assertLess(contract, text.index("# Project rules"))
        self.assertLess(contract, a)
        self.assertLess(a, b)
        self.assertNotIn("# Project rules", build([]))

    def test_context_validation(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp, "c.json")
            for bad in ({"version": 2, "skills": []}, {"version": 1, "skills": [{"package": "x"}]},
                        {"version": 1, "skills": [dict(skill(), arguments={"a": 1})]}):
                path.write_text(json.dumps(bad))
                with self.assertRaises(ValueError):
                    configure.load_context(str(path))
            path.write_text(json.dumps({"version": 1, "project_path": "/p", "skills": [skill()]}))
            self.assertEqual(configure.load_context(str(path))["skills"][0]["text"], PONYTAIL_TEXT)


class FakeDocker:
    def __init__(self, image=True, build_code=0):
        self.image, self.build_code, self.calls = image, build_code, []

    def __call__(self, argv, cwd=None, env=None, timeout=None, capture=True):
        argv = list(argv)
        self.calls.append(argv)
        if argv[:3] == ["docker", "image", "inspect"]:
            return (0 if self.image else 1), "sha256:x"
        if argv[:2] == ["docker", "build"]:
            return self.build_code, ""
        raise AssertionError("unexpected argv %r" % argv)


class Prepare(unittest.TestCase):
    def run_main(self, fake, sha=SHA):
        env = {"NESTI_PLUGIN_SHA": sha} if sha is not None else {}
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            code = prepare.main(env, fake, str(ROOT))
        return code, out.getvalue(), err.getvalue()

    def test_reuses_an_existing_image(self):
        fake = FakeDocker()
        code, out, _ = self.run_main(fake)
        self.assertEqual(code, 0)
        self.assertIn("reusing nesti-pr-reviewer:%s" % SHA, out)
        self.assertFalse([a for a in fake.calls if a[:2] == ["docker", "build"]])

    def test_builds_a_missing_image_from_the_service_dir(self):
        fake = FakeDocker(image=False)
        code, out, err = self.run_main(fake)
        self.assertEqual(code, 0, err)
        builds = [a for a in fake.calls if a[:2] == ["docker", "build"]]
        self.assertEqual(len(builds), 1)
        argv = builds[0]
        self.assertEqual(argv[argv.index("-t") + 1], "nesti-pr-reviewer:%s" % SHA)
        self.assertEqual(argv[-1], os.path.join(str(ROOT), "service"))
        self.assertTrue(argv[argv.index("-f") + 1].endswith(os.path.join("service", "Dockerfile")))
        self.assertIn("built nesti-pr-reviewer:%s" % SHA, out)

    def test_failed_build(self):
        code, _, err = self.run_main(FakeDocker(image=False, build_code=1))
        self.assertEqual(code, 1)
        self.assertIn("docker build failed (exit 1)", err)

    def test_needs_the_plugin_sha(self):
        for sha in (None, "", "not-a-sha"):
            self.assertEqual(self.run_main(FakeDocker(), sha)[0], 1, sha)


class FakeGitHub(BaseHTTPRequestHandler):
    routes = {}
    auth = []

    def do_GET(self):
        FakeGitHub.auth.append(self.headers.get("Authorization"))
        body = FakeGitHub.routes.get(self.path)
        if body is None:
            self.send_response(404)
            self.end_headers()
            return
        data = json.dumps(body).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, *args):
        pass


def github_routes(login="rev-bot", permissions=None, labels=configure.REQUIRED_LABELS):
    names = ["filler-%d" % i for i in range(100)] + list(labels)  # forces a second page
    return {"/user": {"login": login},
            "/repos/owner/app": {"permissions": permissions or {"triage": True, "push": False, "pull": True}},
            "/repos/owner/app/labels?per_page=100&page=1": [{"name": n} for n in names[:100]],
            "/repos/owner/app/labels?per_page=100&page=2": [{"name": n} for n in names[100:]]}


class Configure(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = HTTPServer(("127.0.0.1", 0), FakeGitHub)
        threading.Thread(target=cls.server.serve_forever, daemon=True).start()
        cls.api = "http://127.0.0.1:%d" % cls.server.server_port

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.work, self.config, self.project = base / "work", base / "config", base / "project"
        (self.project / ".omp" / "rules").mkdir(parents=True)
        (self.project / ".omp" / "rules" / "style.md").write_text("Use tabs.\n", encoding="utf-8")
        (self.project / ".omp" / "rules" / "notes.txt").write_text("ignored\n", encoding="utf-8")
        self.config.mkdir()
        self.context = base / "context.json"
        self.write_context([])
        self.env = {"NESTI_PLUGIN_DIR": str(ROOT), "NESTI_PLUGIN_WORK_DIR": str(self.work),
                    "NESTI_PLUGIN_CONFIG_DIR": str(self.config), "NESTI_PLUGIN_CONTEXT": str(self.context),
                    "NESTI_PLUGIN_NAME": "pr-reviewer", "NESTI_PLUGIN_SHA": SHA,
                    "NESTI_PROJECT_PATH": str(self.project), "GITHUB_TOKEN": TOKEN,
                    "NESTI_FORGE": "github", "NESTI_REPOSITORY": "owner/app", "NESTI_FORGE_LOGIN": "nesti-bot"}
        self.docker = FakeDocker()
        FakeGitHub.routes, FakeGitHub.auth = github_routes(), []

    def tearDown(self):
        self.tmp.cleanup()

    def write_context(self, skills):
        self.context.write_text(json.dumps({"version": 1, "project_path": "/p", "skills": skills}))

    def run_main(self, **env):
        full = dict(self.env, **env)
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()) as err:
            code = configure.main(full, self.docker, self.api)
        return code, out.getvalue(), err.getvalue()

    @property
    def generated(self):
        return self.work / configure.GENERATED

    def assert_refused(self, code, err, fragment):
        self.assertEqual(code, 1)
        self.assertIn(fragment, err)
        self.assertIn("stays disabled; Nesti stops it if it was running", err)
        self.assertFalse(self.generated.exists(), "nothing is written on failure")
        self.assertFalse((self.work / configure.BOT_LOGIN).exists(), "nothing is written on failure")

    def test_success_writes_the_prompt_with_the_project_rules(self):
        self.write_context([skill(arguments={"level": "ultra"})])
        code, out, err = self.run_main()
        self.assertEqual(code, 0, err)
        self.assertEqual(configure.GENERATED, os.path.join("generated", "system_prompt.md"))
        self.assertEqual(self.generated.read_text(encoding="utf-8"),
                         build([skill(arguments={"level": "ultra"})], [("style.md", "Use tabs.\n")]))
        self.assertEqual(self.generated.stat().st_mode & 0o777, 0o644, "readable by the container's uid 65534")
        self.assertIn("author standard: ponytail/ponytail@%s (level=ultra)" % SHA, out)
        self.assertIn("project rules: 1 files", out)
        self.assertIn("reviewing owner/app as rev-bot; PRs by nesti-bot", out)
        self.assertEqual((self.work / configure.BOT_LOGIN).read_text(encoding="utf-8"), "rev-bot")
        self.assertEqual((self.work / configure.BOT_LOGIN).stat().st_mode & 0o777, 0o644)
        self.assertEqual(set(FakeGitHub.auth), {"Bearer %s" % TOKEN})
        self.assertNotIn(TOKEN, out + err)

    def test_without_author_skill_says_so(self):
        code, out, _ = self.run_main()
        self.assertEqual(code, 0)
        self.assertIn("author standard: none", out)
        self.assertIn("## No author standard", self.generated.read_text(encoding="utf-8"))

    def test_missing_rules_dir(self):
        shutil.rmtree(self.project / ".omp")
        code, _, err = self.run_main()
        self.assert_refused(code, err, "nesti /boost")

    def test_empty_rules_dir(self):
        for path in (self.project / ".omp" / "rules").iterdir():
            path.unlink()
        code, out, _ = self.run_main()
        self.assertEqual(code, 0)
        self.assertIn("project rules: none", out)
        self.assertNotIn("# Project rules", self.generated.read_text(encoding="utf-8"))

    def test_missing_image(self):
        self.docker = FakeDocker(image=False)
        code, _, err = self.run_main()
        self.assert_refused(code, err, "image nesti-pr-reviewer:%s is missing" % SHA)

    def test_nestis_values(self):
        for forge in ("gitlab", ""):
            code, _, err = self.run_main(NESTI_FORGE=forge)
            self.assert_refused(code, err, "GitHub pull requests only; Nesti's NESTI_FORGE is %s" % (forge or "unset"))
        self.assertEqual(FakeGitHub.auth, [], "no GitHub call on another forge")
        code, _, err = self.run_main(NESTI_REPOSITORY="owner/app,owner/other")
        self.assert_refused(code, err, "NESTI_GITHUB_REPOSITORY in Nesti's .env must name exactly one owner/repo")
        code, _, err = self.run_main(NESTI_FORGE_LOGIN="")
        self.assert_refused(code, err, "NESTI_FORGE_LOGIN")

    def test_github_prerequisites(self):
        FakeGitHub.routes = github_routes(login="Nesti-Bot")
        code, _, err = self.run_main()
        self.assert_refused(code, err, "belongs to 'Nesti-Bot', the account Nesti opens PRs with")
        FakeGitHub.routes = github_routes(permissions={"pull": True})
        code, _, err = self.run_main()
        self.assert_refused(code, err, "no Triage (or higher) access")
        FakeGitHub.routes = github_routes(labels=("triaged", "review:p0", "feat"))
        code, _, err = self.run_main()
        self.assert_refused(code, err,
                            "lacks the labels the reviewer applies: review:p1, review:p2, review:p3, fix")
        FakeGitHub.routes = github_routes(permissions={"triage": True, "push": True})
        code, out, _ = self.run_main()
        self.assertEqual(code, 0)
        self.assertIn("can push to owner/app; the reviewer never pushes", out)
        FakeGitHub.routes = {}
        self.generated.unlink()
        (self.work / configure.BOT_LOGIN).unlink()
        code, _, err = self.run_main()
        self.assert_refused(code, err, "GitHub answered 404")
        self.assertNotIn(TOKEN, err)

    def test_needs_nestis_inputs(self):
        with contextlib.redirect_stderr(io.StringIO()) as err:
            self.assertEqual(configure.main({"NESTI_PLUGIN_DIR": str(ROOT)}, self.docker, self.api), 1)
        self.assertIn("NESTI_PLUGIN_CONTEXT", err.getvalue())
        self.assertIn("NESTI_PLUGIN_SHA", err.getvalue())


PATCH = "@@ -1,3 +1,4 @@\n a\n-b\n+c\n+d\n e"


class ServiceUnits(unittest.TestCase):
    def test_model_and_effort_in_config(self):
        with tempfile.TemporaryDirectory() as tmp:
            prompt = os.path.join(tmp, "p.md")
            with open(prompt, "w") as handle:
                handle.write("PROMPT")
            bot = os.path.join(tmp, "bot_login")
            with open(bot, "w") as handle:
                handle.write("Rev-Bot")
            env = {"GITHUB_WEBHOOK_SECRET": "s", "GITHUB_TOKEN": "t", "OPENROUTER_API_KEY": "k",
                   "REVIEWER_NESTI_LOGIN": "nesti", "REVIEWER_REPO": "o/r", "REVIEWER_MODEL": "a/b:free"}
            cfg = reviewer.load_config(dict(env, REVIEWER_EFFORT="medium"), prompt, bot)
            self.assertEqual((cfg.model, cfg.effort, cfg.bot_login), ("a/b:free", "medium", "rev-bot"))
            for unset in ({}, {"REVIEWER_EFFORT": " "}):
                cfg = reviewer.load_config(dict(env, **unset), prompt, bot)
                self.assertEqual((cfg.model, cfg.effort), ("a/b:free", None))
            for effort in ("max", "High", "free"):
                with self.assertRaises(ValueError, msg=effort):
                    reviewer.load_config(dict(env, REVIEWER_EFFORT=effort), prompt, bot)
            with self.assertRaisesRegex(ValueError, "bot login"):
                reviewer.load_config(env, prompt, os.path.join(tmp, "missing"))

    def test_anchors_and_numbered_patch(self):
        self.assertEqual(reviewer.anchorable_lines(PATCH), (frozenset({1, 2, 3, 4}), frozenset({1, 2, 3})))
        self.assertEqual(reviewer.numbered_patch(PATCH).split("\n"),
                         ["@@ -1,3 +1,4 @@", "  R1 | a", "- L2 | b", "+ R2 | c", "+ R3 | d", "  R4 | e"])

    def test_header_lines_count_only_before_the_first_hunk(self):
        patch = "--- a/x\n+++ b/x\n@@ -1,2 +1,2 @@\n---x\n+++y\n\\ No newline at end of file"
        self.assertEqual(reviewer.anchorable_lines(patch), (frozenset({1}), frozenset({1})))

    def test_filter_comments(self):
        files = [{"filename": "a.py", "patch": PATCH}, {"filename": "bin.png"}]
        c = lambda path, line, side="RIGHT", **kw: dict(path=path, line=line, side=side, body="x", **kw)
        keep = [c("a.py", 2), c("a.py", 2, "LEFT"), c("a.py", 3, start_line=2)]
        drop = [c("a.py", 10), c("b.py", 1), c("bin.png", 1), c("a.py", 2, start_line=3)]
        self.assertEqual(reviewer.filter_comments(keep + drop, files), (keep, drop))
        self.assertEqual(reviewer.comment_payload(keep[2]),
                         {"path": "a.py", "line": 3, "side": "RIGHT", "body": "x", "start_line": 2,
                          "start_side": "RIGHT"})

    def test_review_text_neutralizes_mentions_and_escapes_paths(self):
        zwj = "\u200d"
        self.assertEqual(reviewer.no_mentions("hi @alice, @org/team, a@b, @ x"),
                         "hi @%salice, @%sorg/team, a@%sb, @ x" % (zwj, zwj, zwj))
        once = reviewer.no_mentions("@alice")
        self.assertEqual(reviewer.no_mentions(once), once)
        c = {"path": "@a.py", "line": 3, "side": "RIGHT", "body": "ask @bob"}
        self.assertEqual(reviewer.comment_payload(c),
                         {"path": "@a.py", "line": 3, "side": "RIGHT", "body": "ask @%sbob" % zwj})
        self.assertEqual(reviewer.review_body("cc @alice", []), "cc @%salice" % zwj)
        body = reviewer.review_body("cc @alice", [dict(c, path="a`b.py"), dict(c, path="x``y.py")])
        self.assertEqual(body, "cc @%salice\n\n## Not anchored to diff\n"
                               "- **`` a`b.py:3 ``**: ask @%sbob\n"
                               "- **``` x``y.py:3 ```**: ask @%sbob" % (zwj, zwj, zwj))
        line = reviewer.review_body("s", [dict(c, path="x\n\n@alice")]).split("\n")[-1]
        self.assertEqual(line, "- **`x  @%salice:3`**: ask @%sbob" % (zwj, zwj))

    def test_parse_review(self):
        reply = '{"rank": "P1", "type": "fix", "summary": "ok", "comments": [{"path": "a.py", "line": 2, "body": "b"}]}'
        for text in ("```json\n%s\n```" % reply, "Here you go:\n%s\nThanks." % reply):
            review = reviewer.parse_review(text)
            self.assertEqual((review["rank"], review["type"], review["summary"]), ("p1", "fix", "ok"))
            self.assertEqual(review["comments"], [{"path": "a.py", "line": 2, "side": "RIGHT", "body": "b"}])
        for bad in ('{"rank": "p5", "type": "fix", "summary": "s"}', '{"rank": "p1", "type": "fix", "summary": "s", "comments": null}', '{"rank": "p1", "type": "fix"}', "no json"):
            with self.assertRaises(ValueError):
                reviewer.parse_review(bad)
        with self.assertLogs("pr-reviewer", "WARNING"):
            review = reviewer.parse_review(
                '{"rank": "p0", "type": "docs", "summary": "s", "comments": [{"path": "a", "line": "3", "body": "b"}]}')
        self.assertEqual(review["comments"], [])

    def test_user_message_budget(self):
        pr = {"number": 7, "title": "T", "body": None, "html_url": "https://x/7", "user": {"login": "nesti-bot"},
              "head": {"ref": "h"}, "base": {"ref": "main", "repo": {"full_name": "owner/app"}}}
        big = "@@ -1,1 +1,1 @@\n-" + "x" * 500 + "\n+" + "y" * 500
        files = [{"filename": "big.py", "status": "modified", "patch": big},
                 {"filename": "img.png", "status": "added"},
                 {"filename": "small.py", "status": "renamed", "previous_filename": "old.py", "patch": PATCH}]
        text = reviewer.build_user_message(pr, files, budget=300)
        self.assertTrue(text.startswith("# owner/app#7: T\n"))
        self.assertIn("(empty)", text)
        self.assertIn("## Diff (1 of 3 files)", text)
        self.assertIn("- `big.py`: diff budget exceeded", text)
        self.assertIn("- `img.png`: no patch from GitHub (binary or too large)", text)
        self.assertIn('<file path="small.py" status="renamed" previous="old.py">\n@@', text)
        self.assertNotIn("yyyy", text)


HEAD = "c0ffee" * 6 + "abcd"


class FakeService(BaseHTTPRequestHandler):
    """GitHub routes and /chat/completions on one local server; records every request."""
    requests = []
    reviews = []
    model_reply = ""
    fail_first_review = False
    redirect_model = False

    def _send(self, status, body):
        data = json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _record(self):
        length = int(self.headers.get("Content-Length") or 0)
        body = json.loads(self.rfile.read(length)) if length else None
        FakeService.requests.append({"method": self.command, "path": self.path, "headers": dict(self.headers),
                                     "json": body})
        return body

    def do_GET(self):
        self._record()
        path = self.path.split("?")[0]
        if path == "/repos/owner/app/pulls/5":
            self._send(200, {"number": 5, "state": "open", "draft": False, "title": "Fix it", "body": "plan",
                             "html_url": "https://github.com/owner/app/pull/5", "user": {"login": "nesti-bot"},
                             "head": {"ref": "fix", "sha": HEAD},
                             "base": {"ref": "main", "repo": {"full_name": "owner/app"}}})
        elif path == "/repos/owner/app/pulls/5/reviews":
            self._send(200, FakeService.reviews)
        elif path == "/repos/owner/app/pulls/5/files":
            self._send(200, [{"filename": "a.py", "status": "modified", "patch": PATCH}])
        else:
            self._send(404, {"message": "Not Found"})

    def do_POST(self):
        self._record()
        if self.path == "/chat/completions" and FakeService.redirect_model:
            self.send_response(302)
            self.send_header("Location", "/stolen")
            self.send_header("Content-Length", "0")
            self.end_headers()
        elif self.path == "/chat/completions":
            self._send(200, {"choices": [{"message": {"content": FakeService.model_reply}}]})
        elif self.path == "/repos/owner/app/issues/5/labels":
            self._send(200, [])
        elif self.path == "/repos/owner/app/pulls/5/reviews":
            if FakeService.fail_first_review:
                FakeService.fail_first_review = False
                self._send(422, {"message": "Unprocessable"})
            else:
                self._send(200, {"id": 99})
        else:
            self._send(404, {"message": "Not Found"})

    def log_message(self, *args):
        pass


MODEL_REPLY = json.dumps({"rank": "p1", "type": "fix", "summary": "Looks right, @alice.", "comments": [
    {"path": "a.py", "line": 2, "side": "RIGHT", "body": "**nit** name, @bob"},
    {"path": "a.py", "line": 40, "body": "**blocking** off the diff, @org/team"}]})


def assert_no_raw_mentions(test, review):
    text = json.dumps(review, ensure_ascii=False)
    for login in ("@alice", "@bob", "@org/team"):
        test.assertNotIn(login, text)
        test.assertIn("@\u200d" + login[1:], text)


class ServiceWebhook(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.fake = HTTPServer(("127.0.0.1", 0), FakeService)
        threading.Thread(target=cls.fake.serve_forever, daemon=True).start()
        base = "http://127.0.0.1:%d" % cls.fake.server_port
        cls.cfg = reviewer.Config(webhook_secret=b"hook-secret", github_token=TOKEN, openrouter_key="or-key-value",
                                  bot_login="rev-bot", nesti_login="nesti-bot", repo="owner/app", model="m/x",
                                  system_prompt="SYSTEM PROMPT", github_api=base,
                                  openrouter_url=base + "/chat/completions")

    @classmethod
    def tearDownClass(cls):
        cls.fake.shutdown()
        cls.fake.server_close()

    def setUp(self):
        FakeService.requests, FakeService.reviews = [], []
        FakeService.model_reply, FakeService.fail_first_review = MODEL_REPLY, False
        FakeService.redirect_model = False
        self.reviewer = reviewer.Reviewer(self.cfg)
        self.server = reviewer.make_server(self.reviewer, "127.0.0.1", 0)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = "http://127.0.0.1:%d" % self.server.server_port

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()

    def post(self, payload, signature=None, event="pull_request"):
        body = json.dumps(payload).encode()
        sig = signature or "sha256=" + hmac.new(self.cfg.webhook_secret, body, hashlib.sha256).hexdigest()
        req = urllib.request.Request(self.url + "/webhook/github", data=body, headers={
            "Content-Type": "application/json", "X-GitHub-Event": event, "X-GitHub-Delivery": "d-1",
            "X-Hub-Signature-256": sig})
        try:
            with urllib.request.urlopen(req) as resp:
                return resp.status, json.loads(resp.read())
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read())

    @staticmethod
    def payload(author="nesti-bot", repo="owner/app", draft=False):
        return {"action": "opened", "repository": {"full_name": repo},
                "pull_request": {"number": 5, "state": "open", "draft": draft, "user": {"login": author},
                                 "head": {"sha": HEAD}}}

    def posts(self, path):
        return [r for r in FakeService.requests if r["method"] == "POST" and r["path"] == path]

    def test_model_effort_is_sent(self):
        reviewer.call_model(dataclasses.replace(self.cfg, model="a/b:free", effort="high"), "hi")
        body = self.posts("/chat/completions")[0]["json"]
        self.assertEqual((body["model"], body["reasoning"]), ("a/b:free", {"effort": "high"}))

    def test_end_to_end(self):
        self.assertEqual(self.post(self.payload()), (202, {"delivery": "d-1", "state": "queued"}))
        with self.assertLogs("pr-reviewer", "INFO") as logs:
            self.reviewer.drain()
        self.assertIn("reviewed owner/app#5 at %s: review 99, 1 inline, 1 not anchored" % HEAD, "\n".join(logs.output))
        labels = self.posts("/repos/owner/app/issues/5/labels")
        self.assertEqual(labels[0]["json"], {"labels": ["triaged", "review:p1", "fix"]})
        review = self.posts("/repos/owner/app/pulls/5/reviews")
        self.assertEqual(len(review), 1)
        review = review[0]["json"]
        self.assertEqual((review["event"], review["commit_id"]), ("COMMENT", HEAD))
        self.assertEqual(review["comments"],
                         [{"path": "a.py", "line": 2, "side": "RIGHT", "body": "**nit** name, @\u200dbob"}])
        self.assertIn("## Not anchored to diff", review["body"])
        assert_no_raw_mentions(self, review)
        model = self.posts("/chat/completions")[0]
        self.assertEqual(model["json"]["model"], self.cfg.model)
        self.assertNotIn("reasoning", model["json"])
        self.assertEqual(model["json"]["messages"][0]["content"], self.cfg.system_prompt)
        self.assertIn("R2 | c", model["json"]["messages"][1]["content"])
        self.assertNotIn(TOKEN, json.dumps(model["headers"]))
        self.assertEqual(model["headers"]["Authorization"], "Bearer or-key-value")
        for r in FakeService.requests:
            if r["path"] != "/chat/completions":
                self.assertNotIn("or-key-value", json.dumps(r["headers"]))
                self.assertEqual(r["headers"]["Authorization"], "Bearer %s" % TOKEN)

    def test_rejections(self):
        self.assertEqual(self.post(self.payload(), signature="sha256=00")[0], 401)
        self.assertEqual(self.post(self.payload(author="someone")),
                         (202, {"delivery": "d-1", "state": "skipped", "reason": "not opened by nesti-bot"}))
        self.assertEqual(self.post(self.payload(repo="owner/other"))[1]["state"], "skipped")
        self.assertEqual(self.post(self.payload(draft=True))[1]["state"], "skipped")
        self.assertEqual(reviewer.route(self.cfg, "pull_request", dict(self.payload(), pull_request=dict(
            self.payload()["pull_request"], head={"sha": None}))), ("queue", (5, "")))
        self.assertEqual(self.post(self.payload())[1]["state"], "queued")
        self.assertEqual(self.post(self.payload())[1]["state"], "duplicate")
        with urllib.request.urlopen(self.url + "/healthz") as resp:
            self.assertEqual((resp.status, json.loads(resp.read())), (200, {"status": "ok"}))
        self.assertEqual(FakeService.requests, [], "nothing is fetched before drain()")

    def test_already_reviewed(self):
        FakeService.reviews = [{"user": {"login": "Rev-Bot"}, "commit_id": HEAD}]
        self.post(self.payload())
        self.reviewer.drain()
        self.assertFalse([r for r in FakeService.requests if r["method"] == "POST"])

    def test_422_fallback(self):
        FakeService.fail_first_review = True
        self.post(self.payload())
        self.reviewer.drain()
        reviews = self.posts("/repos/owner/app/pulls/5/reviews")
        self.assertEqual(len(reviews), 2)
        self.assertEqual(reviews[1]["json"]["comments"], [])
        self.assertIn("## Inline findings", reviews[1]["json"]["body"])
        self.assertIn("## Not anchored to diff", reviews[1]["json"]["body"])
        assert_no_raw_mentions(self, reviews[1]["json"])

    def test_model_redirect_is_not_followed(self):
        FakeService.redirect_model = True
        self.post(self.payload())
        with self.assertLogs("pr-reviewer", "ERROR"):
            self.reviewer.drain()
        self.assertFalse([r for r in FakeService.requests if r["path"] == "/stolen"], "the key never follows a redirect")
        self.assertEqual([r["path"] for r in FakeService.requests if r["method"] == "POST"], ["/chat/completions"])

    def test_invalid_model_output(self):
        FakeService.model_reply = "no json here"
        self.post(self.payload())
        with self.assertLogs("pr-reviewer", "ERROR"):
            self.reviewer.drain()
        self.assertEqual([r["path"] for r in FakeService.requests if r["method"] == "POST"], ["/chat/completions"])


MANIFEST = {
    "schema_version": 1,
    "name": "pr-reviewer",
    "nesti_plugin_api": 1,
    "version": "1.1.0",
    "compose": "compose.yml",
    "prepare": ["python3", "scripts/prepare.py"],
    "configure": ["python3", "scripts/configure.py"],
    "config": {
        "env_example": ".env.example",
        "required": ["GITHUB_TOKEN", "OPENROUTER_API_KEY"],
    },
    "settings": [{"key": "REVIEWER_MODEL", "model": "openrouter"},
                 {"key": "REVIEWER_EFFORT", "choices": ["none", "minimal", "low", "medium", "high", "xhigh"]},
                 {"key": "OPENROUTER_API_KEY", "secret": True},
                 {"key": "GITHUB_TOKEN", "secret": True}],
    "events": [
        {"name": "github.pull_request.ready", "service": "reviewer", "port": 8080, "path": "/webhook/github",
         "readiness_path": "/healthz", "secret_key": "GITHUB_WEBHOOK_SECRET"},
    ],
}


def stdlib_imports(path, version):
    tree = ast.parse(path.read_text(encoding="utf-8"), feature_version=version)
    modules = {a.name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names}
    modules |= {n.module.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module}
    return modules


class PackageFiles(unittest.TestCase):
    def test_scripts_are_python36_stdlib(self):
        for name in ("prepare.py", "configure.py"):
            modules = stdlib_imports(ROOT / "scripts" / name, (3, 6))
            self.assertLessEqual(modules - {"prepare"}, set(sys.stdlib_module_names), name)

    def test_service_is_python311_stdlib(self):
        modules = stdlib_imports(ROOT / "service" / "reviewer.py", (3, 11))
        self.assertLessEqual(modules, set(sys.stdlib_module_names))

    def test_manifest(self):
        manifest = json.loads((ROOT / "nesti-plugin.json").read_text())
        self.assertEqual(manifest, MANIFEST)
        example = (ROOT / manifest["config"]["env_example"]).read_text()
        keys = re.findall(r"^([A-Z_]+)=", example, re.M)
        self.assertEqual(keys, ["GITHUB_TOKEN", "OPENROUTER_API_KEY", "REVIEWER_MODEL", "REVIEWER_EFFORT"],
                         "the operator sets only these; Nesti supplies the repository, its login and the secret")
        self.assertIn("REVIEWER_MODEL=deepseek/deepseek-v4-pro\n", example)
        self.assertIn("REVIEWER_EFFORT=high\n", example)
        compose = (ROOT / "compose.yml").read_text()
        self.assertIn("REVIEWER_REPO: ${NESTI_REPOSITORY:?", compose)
        self.assertIn("REVIEWER_NESTI_LOGIN: ${NESTI_FORGE_LOGIN:?", compose)
        self.assertNotIn("REVIEWER_BOT_LOGIN", compose)
        self.assertIn("${REVIEWER_MODEL:-deepseek/deepseek-v4-pro}", compose)
        self.assertIn("${REVIEWER_EFFORT:-high}", compose)
        for name in (".env.example", "compose.yml", "nesti-plugin.json"):
            self.assertNotIn("ROBOMP", (ROOT / name).read_text(), name)

    @unittest.skipUnless(shutil.which("docker"), "docker not installed")
    def test_compose_invariants(self):
        proc = subprocess.run(["docker", "compose", "-f", str(ROOT / "compose.yml"), "config", "--no-interpolate",
                               "--format", "json"], capture_output=True, text=True)
        if proc.returncode:
            self.skipTest("docker compose config unavailable: %s" % proc.stderr.strip()[-200:])
        config = json.loads(proc.stdout)
        self.assertEqual(list(config["services"]), ["reviewer"])
        svc = config["services"]["reviewer"]
        self.assertFalse(svc.get("ports"), "no published port")
        self.assertEqual((svc.get("read_only"), svc.get("user"), svc.get("cap_drop")), (True, "65534:65534", ["ALL"]))
        self.assertIn(str(svc.get("mem_limit")), ("256m", "268435456"))
        self.assertEqual(svc.get("pids_limit"), 64)
        self.assertEqual([(m["type"], m.get("read_only"), m["target"]) for m in svc["volumes"]],
                         [("bind", True, reviewer.SYSTEM_PROMPT_PATH), ("bind", True, reviewer.BOT_LOGIN_PATH)])
        self.assertEqual(set(svc["networks"]), {"default", "nesti-plugins"})
        self.assertIs(config["networks"]["nesti-plugins"].get("external"), True)
        self.assertIn("${NESTI_PLUGIN_SHA", svc["image"])



@unittest.skipUnless(os.environ.get("NESTI_CHECKOUT"), "set NESTI_CHECKOUT to a Nesti checkout")
class NestiLifecycle(unittest.TestCase):
    """Nesti's own host CLI against this package: manifest validation and a real install."""

    @classmethod
    def setUpClass(cls):
        sys.path.insert(0, os.path.join(os.environ["NESTI_CHECKOUT"], "scripts"))
        import nesti_plugins
        cls.np = nesti_plugins

    def test_manifest_passes_nestis_validation(self):
        info = self.np.inspect_package(str(ROOT), str(ROOT))
        self.assertEqual((info["name"], info["kind"]), ("pr-reviewer", "service"))

    def test_real_install_prepares_and_enable_without_settings_stays_inactive(self):
        project = "nesti-plugin-pr-reviewer"
        ps = ["docker", "ps", "-a", "--filter", "label=com.docker.compose.project=%s" % project,
              "--format", "{{.ID}} {{.State}}"]
        before = sorted(subprocess.run(ps, capture_output=True, text=True).stdout.split("\n"))
        # A failed enable stops the project's live containers, whichever Nesti root owns them.
        if any(line.endswith(" running") for line in before):
            self.skipTest("a real %s is running; a failed enable here would stop it" % project)
        git_env = dict(os.environ, GIT_AUTHOR_NAME="t", GIT_AUTHOR_EMAIL="t@example.invalid",
                       GIT_COMMITTER_NAME="t", GIT_COMMITTER_EMAIL="t@example.invalid")
        with tempfile.TemporaryDirectory(prefix="pr-reviewer-lifecycle-") as tmp:
            repo, nesti_root = Path(tmp, "pkg"), Path(tmp, "nesti")
            shutil.copytree(str(ROOT), str(repo), ignore=shutil.ignore_patterns(".git", "__pycache__"))
            nesti_root.mkdir()
            for argv in (["init", "-q", "-b", "main"], ["add", "-A"], ["commit", "-q", "-m", "snapshot"]):
                subprocess.run(["git"] + argv, cwd=str(repo), env=git_env, check=True, capture_output=True)
            sha = subprocess.run(["git", "rev-parse", "HEAD"], cwd=str(repo), capture_output=True, text=True).stdout.strip()
            try:
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    code = self.np.main(["install", str(repo), "--ref", sha, "--trust"], root=str(nesti_root))
                self.assertEqual(code, 0, err.getvalue())
                self.assertIn("configure:  python3 scripts/configure.py", out.getvalue())
                self.assertEqual(sorted(subprocess.run(ps, capture_output=True, text=True).stdout.split("\n")), before,
                                 "install creates, starts and removes no container")
                out, err = io.StringIO(), io.StringIO()
                with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
                    code = self.np.main(["enable", "pr-reviewer"], root=str(nesti_root))
                self.assertEqual(code, 1)
                self.assertIn("missing settings", err.getvalue())
                registry = json.loads(Path(nesti_root, "state", "plugins", "registry.json").read_text())
                self.assertIs(registry["packages"]["pr-reviewer"]["enabled"], False)
                self.assertEqual(json.loads(Path(nesti_root, "state", "plugins", "runtime", "active.json").read_text())
                                 ["subscriptions"], [])
                self.assertEqual(sorted(subprocess.run(ps, capture_output=True, text=True).stdout.split("\n")), before,
                                 "a failed enable creates, starts and removes no container")
            finally:
                subprocess.run(["docker", "image", "rm", prepare.image(sha)], capture_output=True)


if __name__ == "__main__":
    unittest.main(verbosity=2)
