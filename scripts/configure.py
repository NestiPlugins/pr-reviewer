#!/usr/bin/env python3
"""Enable-time configuration for the pr-reviewer plugin (``nesti /plugin enable pr-reviewer``).

Nesti runs this before Compose starts, with these inputs:
  NESTI_PLUGIN_DIR       this package's installed sources (prompts)
  NESTI_PLUGIN_CONTEXT   Nesti's runtime context: the enabled author skills (package, skill,
                         revision, ref, arguments, phases, text) and the project path
  NESTI_PROJECT_PATH     the managed project, whose .omp/rules/*.md are embedded in the prompt
  NESTI_FORGE            must be github
  NESTI_REPOSITORY       the one owner/repo Nesti manages
  NESTI_FORGE_LOGIN      the login Nesti opens PRs with
plus NESTI_PLUGIN_SHA (the image tag), NESTI_PLUGIN_WORK_DIR (outputs) and the package .env
values. The reviewer's own login is the owner of GITHUB_TOKEN. Every problem is reported at
once; any problem leaves the plugin disabled (Nesti then stops a reviewer that was running).
Only on success does it write, below the work dir:
  generated/system_prompt.md   review task + author standard (or none) + contract + project rules
  generated/bot_login          the GITHUB_TOKEN owner's login, read by the service
Python 3.6+, standard library only.
"""

import json
import os
import re
import sys
import urllib.error
import urllib.request
from typing import Any, Dict, List, Optional, Tuple

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import prepare  # noqa: E402  (same directory: image tag and command runner)

GITHUB_API = "https://api.github.com"
HTTP_TIMEOUT = 15
REQUIRED_LABELS = ("triaged", "review:p0", "review:p1", "review:p2", "review:p3",
                   "feat", "fix", "docs", "refactor", "perf", "test", "chore", "ci", "build")
REPO_RE = re.compile(r"^[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})/[A-Za-z0-9._-]{1,100}$")
GENERATED = os.path.join("generated", "system_prompt.md")
BOT_LOGIN = os.path.join("generated", "bot_login")
_SKILL_KEYS = ("package", "skill", "revision", "ref", "arguments", "phases", "text")
_INTRO = ("The author of this pull request worked to the standard below. "
          "You write no code; you measure the diff against it.\n")


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """Never follow a redirect with the bot token."""

    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


_OPENER = urllib.request.build_opener(_NoRedirect)


# ---------------------------------------------------------------------------
# Prompt
# ---------------------------------------------------------------------------

def load_context(path: str) -> Dict[str, Any]:
    """Nesti's runtime context file, validated; raises ValueError."""
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError) as exc:
        raise ValueError("cannot read Nesti's runtime context %s: %s" % (path, exc)) from exc
    if not isinstance(data, dict) or data.get("version") != 1 or not isinstance(data.get("skills"), list):
        raise ValueError("Nesti's runtime context is not version 1; update the plugin or Nesti")
    for skill in data["skills"]:
        if not isinstance(skill, dict) or any(key not in skill for key in _SKILL_KEYS) \
                or not all(isinstance(skill[k], str) and skill[k] for k in ("package", "skill", "revision", "ref", "text")) \
                or not isinstance(skill["arguments"], dict) or not isinstance(skill["phases"], list) \
                or not all(isinstance(k, str) and isinstance(v, str) for k, v in skill["arguments"].items()):
            raise ValueError("Nesti's runtime context holds a malformed skill entry")
    return data


def provenance(skill: Dict[str, Any]) -> str:
    """``package/skill@revision (k=v, ...)``: the same form as the PR's ``plugin skills:`` line."""
    arguments = ", ".join("%s=%s" % (k, v) for k, v in sorted(skill["arguments"].items()))
    return "%s/%s@%s%s" % (skill["package"], skill["skill"], skill["revision"], " (%s)" % arguments if arguments else "")


def _prompt(root: str, name: str) -> str:
    with open(os.path.join(root, "prompts", name), encoding="utf-8") as handle:
        text = handle.read()
    return text if text.endswith("\n") else text + "\n"


def build_system_prompt(root: str, skills: List[Dict[str, Any]], rules: List[Tuple[str, str]]) -> str:
    """The reviewer's system prompt: task, then the author standard (or its absence), the contract and the project rules.

    Each skill text is embedded unchanged after a plain ``provenance:`` line that is byte-identical to the
    PR's ``plugin skills:`` entry; each rule file is embedded unchanged.
    """
    parts = [_prompt(root, "review_task.md")]
    if skills:
        blocks = []
        for skill in skills:
            blocks.append("<author_standard>\nprovenance: %s\nphases: %s\n\n%s%s</author_standard>\n" % (
                provenance(skill), ", ".join(skill["phases"]), skill["text"], "" if skill["text"].endswith("\n") else "\n"))
        parts.append(_INTRO + "\n" + "\n".join(blocks))
        parts.append(_prompt(root, "author_standard.md"))
    else:
        parts.append(_prompt(root, "no_author_standard.md"))
    parts.append(_prompt(root, "review_contract.md"))
    if rules:
        parts.append("# Project rules\n\nThe managed project's rules (`.omp/rules`), verbatim. A breach in the diff is a "
                     "**should-fix** finding.\n\n" + "".join(
                         '<project_rule file="%s">\n%s%s</project_rule>\n' % (name, text, "" if text.endswith("\n") else "\n")
                         for name, text in rules))
    return "\n".join(parts)


# ---------------------------------------------------------------------------
# Checks: each returns a list of operator-facing problems
# ---------------------------------------------------------------------------

def check_settings(env: Dict[str, str]) -> List[str]:
    """Nesti's values: a GitHub forge, one repository and the login Nesti opens PRs with."""
    forge = env.get("NESTI_FORGE", "")
    if forge != "github":
        return ["pr-reviewer reviews GitHub pull requests only; Nesti's NESTI_FORGE is %s, not github"
                % (forge or "unset")]
    problems = []
    if not REPO_RE.match(env.get("NESTI_REPOSITORY", "")):
        problems.append("NESTI_GITHUB_REPOSITORY in Nesti's .env must name exactly one owner/repo")
    if not env.get("NESTI_FORGE_LOGIN", "").strip():
        problems.append("Nesti could not resolve the login it opens PRs with (NESTI_FORGE_LOGIN): "
                        "check NESTI_GITHUB_TOKEN in Nesti's .env, then enable again")
    return problems


def read_rules(project_path: str) -> Tuple[List[str], List[Tuple[str, str]]]:
    """(problems, [(name, text)]) for the managed project's .omp/rules/*.md, sorted by name."""
    if not project_path:
        return ["NESTI_PROJECT_PATH is not set in Nesti's .env"], []
    directory = os.path.join(project_path, ".omp", "rules")
    if not os.path.isdir(directory):
        return ["%s does not exist: run 'nesti /boost' for the managed project, then enable again "
                "(on Docker Desktop/Git Bash NESTI_PROJECT_PATH is a Docker path this host check cannot read)"
                % directory], []
    problems, rules = [], []
    for name in sorted(os.listdir(directory)):
        path = os.path.join(directory, name)
        if not name.endswith(".md") or not os.path.isfile(path):
            continue
        try:
            with open(path, encoding="utf-8") as handle:
                rules.append((name, handle.read()))
        except (OSError, ValueError) as exc:
            problems.append("cannot read %s: %s" % (path, exc))
    return problems, rules


def check_image(runner: prepare.Runner, sha: str) -> List[str]:
    """The prepared image is present (prepare ran; nobody removed it since)."""
    tag = prepare.image(sha)
    if runner(["docker", "image", "inspect", "--format", "{{.Id}}", tag])[0]:
        return ["image %s is missing: install or update the plugin again to prepare it" % tag]
    return []


def _github(api: str, token: str, path: str) -> Any:
    request = urllib.request.Request(api.rstrip("/") + path, headers={
        "Authorization": "Bearer %s" % token, "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "nesti-pr-reviewer"})
    with _OPENER.open(request, timeout=HTTP_TIMEOUT) as response:
        return json.loads(response.read().decode("utf-8"))


def check_github(api: str, token: str, nesti_login: str, repo: str) -> Tuple[List[str], List[str], str]:
    """(problems, warnings, bot login): the token's owner is not Nesti, has triage access to repo, the labels exist."""
    try:
        user = _github(api, token, "/user")
        bot = str(user.get("login", "")) if isinstance(user, dict) else ""
        if not bot:
            return ["GitHub reported no login for GITHUB_TOKEN"], [], ""
        if bot.lower() == nesti_login.strip().lower():
            return ["GITHUB_TOKEN belongs to %r, the account Nesti opens PRs with; the reviewer needs its own "
                    "account (README, Identity)" % bot], [], ""
        info = _github(api, token, "/repos/%s" % repo)
        permissions = info.get("permissions") if isinstance(info, dict) else None
        if not isinstance(permissions, dict):
            return ["GitHub did not report %s's permissions on %s" % (bot, repo)], [], ""
        if not any(permissions.get(level) for level in ("triage", "push", "maintain", "admin")):
            return ["%s has no Triage (or higher) access to %s: it cannot label PRs (README, Identity)" % (bot, repo)], \
                [], ""
        warnings = []
        if any(permissions.get(level) for level in ("push", "maintain", "admin")):
            warnings.append("%s can push to %s; the reviewer never pushes, but its token could "
                            "(README, Identity: supervised pilot only)" % (bot, repo))
        names, page = set(), 1
        while True:
            labels = _github(api, token, "/repos/%s/labels?per_page=100&page=%d" % (repo, page))
            if not isinstance(labels, list):
                return ["GitHub returned no label list for %s" % repo], warnings, ""
            names.update(str(label.get("name", "")) for label in labels if isinstance(label, dict))
            if len(labels) < 100:
                break
            page += 1
        missing = [label for label in REQUIRED_LABELS if label not in names]
        if missing:
            return ["%s lacks the labels the reviewer applies: %s (README, Labels)" % (repo, ", ".join(missing))], \
                warnings, ""
        return [], warnings, bot
    except urllib.error.HTTPError as exc:
        return ["GitHub answered %d %s for the bot token (check GITHUB_TOKEN and its repository access)"
                % (exc.code, exc.reason)], [], ""
    except (urllib.error.URLError, OSError, ValueError) as exc:
        return ["cannot check the GitHub prerequisites: %s" % exc], [], ""


# ---------------------------------------------------------------------------
# Outputs
# ---------------------------------------------------------------------------

def _write_atomic(path: str, data: bytes, mode: int = 0o644) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = "%s.tmp-%d" % (path, os.getpid())
    try:
        fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, mode)
        with os.fdopen(fd, "wb") as handle:
            handle.write(data)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def main(env: Optional[Dict[str, str]] = None, runner: Optional[prepare.Runner] = None, api: str = GITHUB_API) -> int:
    """0 when every prerequisite holds and the configuration is written; 1 otherwise (nothing written)."""
    env = dict(os.environ) if env is None else env
    runner = runner or prepare.run
    missing = [key for key in ("NESTI_PLUGIN_DIR", "NESTI_PLUGIN_WORK_DIR", "NESTI_PLUGIN_CONFIG_DIR",
                               "NESTI_PLUGIN_CONTEXT", "NESTI_PLUGIN_NAME", "NESTI_PLUGIN_SHA") if not env.get(key)]
    if missing:
        print("pr-reviewer configure: %s not set; run it through 'nesti /plugin enable'" % ", ".join(missing),
              file=sys.stderr)
        return 1
    root, work_dir = env["NESTI_PLUGIN_DIR"], env["NESTI_PLUGIN_WORK_DIR"]
    problems, warnings, text, bot = [], [], "", ""
    rule_problems, rules = read_rules(env.get("NESTI_PROJECT_PATH", ""))
    problems += rule_problems
    try:
        context = load_context(env["NESTI_PLUGIN_CONTEXT"])
        text = build_system_prompt(root, context["skills"], rules)
    except (OSError, ValueError) as exc:
        context = {"skills": []}
        problems.append(str(exc))
    settings = check_settings(env)
    problems += settings
    problems += check_image(runner, env["NESTI_PLUGIN_SHA"])
    if not settings:
        github_problems, warnings, bot = check_github(api, env.get("GITHUB_TOKEN", ""), env["NESTI_FORGE_LOGIN"],
                                                      env["NESTI_REPOSITORY"])
        problems += github_problems
    for warning in warnings:
        print("pr-reviewer configure: warning: %s" % warning)
    if problems:
        for problem in problems:
            print("pr-reviewer configure: %s" % problem, file=sys.stderr)
        print("pr-reviewer configure: the reviewer stays disabled; Nesti stops it if it was running.", file=sys.stderr)
        return 1
    _write_atomic(os.path.join(work_dir, GENERATED), text.encode("utf-8"))
    _write_atomic(os.path.join(work_dir, BOT_LOGIN), bot.encode("utf-8"))
    standards = [provenance(skill) for skill in context["skills"]]
    print("pr-reviewer configure: reviewing %s as %s; PRs by %s" % (env["NESTI_REPOSITORY"], bot,
                                                                     env["NESTI_FORGE_LOGIN"]))
    print("pr-reviewer configure: author standard: %s" % ("; ".join(standards) if standards
                                                           else "none (the reviewer's own contract only)"))
    print("pr-reviewer configure: project rules: %s" % (
        "%d files (%d characters)" % (len(rules), sum(len(t) for _, t in rules)) if rules else "none"))
    return 0


if __name__ == "__main__":
    sys.exit(main())
