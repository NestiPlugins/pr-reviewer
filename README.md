# pr-reviewer: a comment-only PR reviewer plugin for Nesti

This package is a Nesti service plugin that reviews the GitHub PRs Nesti opens. It sends the PR title, body and diff to one OpenRouter model call, applies a rank and a type label, and posts exactly one `COMMENT` review. It never merges, pushes or approves. The service is one standard-library Python file. Nesti installs and starts the package through `nesti /plugin`, and Nesti works the same without it.

| File | Role |
|---|---|
| `nesti-plugin.json` | Manifest: compose file, `prepare` / `configure` steps, required settings, the `github.pull_request.ready` subscription |
| `compose.yml` | One `reviewer` service: no host port, read-only rootfs, uid 65534, joins `nesti-plugins` |
| `service/reviewer.py`, `service/Dockerfile` | The review service (stdlib only) and its `python:3.12-slim` image |
| `scripts/prepare.py` | Install time: reuses or builds `nesti-pr-reviewer:<sha>`; needs no secrets and starts nothing |
| `scripts/configure.py` | Enable time: validates prerequisites and writes the reviewer's system prompt |
| `prompts/review_task.md` | Task text: what to review and the JSON reply shape |
| `prompts/author_standard.md`, `prompts/no_author_standard.md`, `prompts/review_contract.md` | This package's review contract, with or without an author standard |
| `prompts/NOTICE` | Provenance and MIT licence of the upstream-derived parts |
| `LICENSE` | MIT licence for this plugin's original code and documentation |
| `.env.example` | Settings template |
| `test_reviewer.py` | Prompt build, prepare, configure, service and manifest/compose tests |

## Install

The repository is private. `nesti /plugin` clones it on the host with your own Git credentials (SSH key or credential helper):

```bash
nesti /plugin install git@github.com:NestiPlugins/pr-reviewer.git --ref <tag-or-commit> --trust
# or a local checkout:
nesti /plugin install /path/to/pr-reviewer --ref <commit> --trust
```

Before running anything, the trust check prints the repository, SHA, the `prepare` and `configure` commands, the services, mounts and networks. `--trust` approves running this package's code with your Docker privileges. Every new SHA needs approval again.

`scripts/prepare.py` builds the image `nesti-pr-reviewer:<sha>` (the full package commit) from `python:3.12-slim` plus `service/reviewer.py`, in seconds. Only `service/` is the build context, so no `.env` can enter the image. An existing tag is reused. It needs no settings and starts no container.

## Identity and GitHub permissions

The reviewer needs its own GitHub machine account, set as `REVIEWER_BOT_LOGIN`. It must never be the account Nesti pushes with (`REVIEWER_NESTI_LOGIN`). Its token goes into `GITHUB_TOKEN`. Create the account and token yourself; nothing here creates them.

- **I1**: move the repository into a free organization and give the account the **Triage** role. Issue a fine-grained PAT owned by the organization, for that repository only, with Contents: read, Pull requests: read and write, Issues: read, Metadata: read. GitHub then rejects pushes. Required before unattended use.
- **I2**: keep the personal repository and add the account as a collaborator on it alone. This needs a classic PAT with `repo` scope, which can push. The token sits in the reviewer container, which runs no agent and no shell commands, but anyone who obtains it can push. Acceptable for a supervised pilot only. `enable` prints a warning when the account can push.

## Labels (before the first enable)

The reviewer applies these labels. `enable` refuses to start while any is missing, so GitHub never invents them:

```bash
R=owner/repo                     # NESTI_GITHUB_REPOSITORY
gh label create triaged    -R $R -c ededed -d "Seen by the reviewer"
gh label create review:p0  -R $R -c 0e8a16 -d "Review: merge at a glance"
gh label create review:p1  -R $R -c fbca04 -d "Review: mergeable after a touch"
gh label create review:p2  -R $R -c d93f0b -d "Review: maintainer call"
gh label create review:p3  -R $R -c b60205 -d "Review: deprioritize"
for t in feat fix docs refactor perf test chore ci build; do gh label create $t -R $R -c c5def5 -d "PR type"; done
```

(`docs` may already exist as GitHub's `documentation`; the reviewer uses `docs`.)

## Settings

Copy `.env.example` to the path `install` printed, `<Nesti>/.private/plugins/config/pr-reviewer/.env`, and fill it in:

- `GITHUB_WEBHOOK_SECRET` signs Nesti's deliveries: `enable` copies it into Nesti's signing-key file, so it is set in one place only.
- `GITHUB_TOKEN`, `REVIEWER_BOT_LOGIN`: the reviewer account (see Identity).
- `REVIEWER_NESTI_LOGIN`: the login Nesti opens PRs with; PRs by any other author are skipped.
- `REVIEWER_REPO`: the one `owner/repo` Nesti manages.
- `OPENROUTER_API_KEY`, `REVIEWER_MODEL`: the model goes through OpenRouter (default `deepseek/deepseek-v4-pro:high`). `REVIEWER_MODEL` takes `[openrouter/]<openrouter-model-id>[:<effort>]`: a leading `openrouter/` is dropped, and a final `:none`, `:minimal`, `:low`, `:medium`, `:high` or `:xhigh` is sent as the reasoning effort instead of being part of the id. Any other suffix, such as `:free`, stays in the id; without an effort suffix the model's default reasoning applies. Examples: `openrouter/nvidia/nemotron-3.5-super-vl:free:high`, `deepseek/deepseek-v4-pro:low`. Switch it with `nesti /pr-reviewer REVIEWER_MODEL <spec>` or in the interactive `nesti` menu (either restarts an enabled reviewer), and see the current one with `nesti /pr-reviewer settings`.

Nesti supplies `NESTI_PROJECT_PATH` from its own `.env`. The managed project's rules (`<NESTI_PROJECT_PATH>/.omp/rules/*.md`) are embedded in the prompt at enable.

## Enable

```bash
nesti /boost                     # if <NESTI_PROJECT_PATH>/.omp/rules does not exist yet
nesti /plugin enable pr-reviewer
```

`nesti /plugin` checks that the required settings are present. `scripts/configure.py` then reports every remaining problem at once. Any problem leaves the plugin disabled and its subscription off. A reviewer that was already running (a re-enable) is stopped, and a first enable starts nothing. It checks:

- `REVIEWER_REPO` is exactly one `owner/repo`;
- `REVIEWER_BOT_LOGIN` is not `REVIEWER_NESTI_LOGIN`;
- `<NESTI_PROJECT_PATH>/.omp/rules` exists and its `*.md` files are readable;
- the image `nesti-pr-reviewer:<sha>` is present;
- on GitHub, with the bot token: the token belongs to `REVIEWER_BOT_LOGIN`, the account has Triage or higher on the repository, and every label exists.

Only then does it write `generated/system_prompt.md` into the work dir. Nesti then recreates the container and waits for `/healthz` before it publishes the subscription.

### Author standard

The reviewer's system prompt is assembled at enable from four parts:

1. `prompts/review_task.md`.
2. The author standard, or a statement that none is loaded.
3. `prompts/review_contract.md`.
4. The project rules, when the rules directory holds any.

The author standard comes from Nesti's runtime context: the skills other enabled plugins bind (for example Ponytail). Each skill's text is embedded unchanged in an `<author_standard>` block, after a `provenance: package/skill@revision (arguments)` line. That line is byte-identical to the PR's entry. Nothing is parsed out of the text, and no copy is kept in this package. Without an enabled skill, the reviewer uses only its own contract and never claims an author standard.

Nesti's PR body names the standard the PR was written to on its **AI provider:** line (`plugin skills: package/skill@revision (arguments)`). When that differs from the loaded provenance, the review says so in one summary line and still applies the loaded standard. An old PR is therefore never judged silently against a newer standard.

The prompt changes only at enable. After any of these, `nesti /plugin list` and the other `/plugin` commands mark the reviewer `stale`:

- enabling, disabling or updating a skill package;
- changing a skill's arguments;
- changing `NESTI_PROJECT_PATH`.

Regenerate and restart it with `nesti /plugin enable pr-reviewer`. Run the same after `nesti /boost`, because the project rules are embedded at enable. Prompt edits arrive as a new package revision through `nesti /plugin update pr-reviewer --ref <ref> --trust`.

## Automatic review

After Nesti opens a GitHub PR, it POSTs a signed `pull_request` webhook (`action=opened`) to `http://nesti-pr-reviewer:8080/webhook/github` over the `nesti-plugins` network. `202 queued` means accepted, not reviewed. The reviewer then fetches the PR, its files and its reviews; when a review by `REVIEWER_BOT_LOGIN` already exists on the head commit, it does nothing. Otherwise it calls the model, applies `triaged`, `review:pN` and the type label, and posts one `COMMENT` review. Comments on lines outside the diff go into the review body. A failed delivery is logged and sent to Telegram on Nesti's side, and it never changes the PR or the issue. GitLab runs send nothing.

## Trigger a review by hand (fallback and retry)

No host port exists, so the signed delivery runs inside the reviewer container with that container's own `GITHUB_WEBHOOK_SECRET`. `AUTHOR` must be `REVIEWER_NESTI_LOGIN`.

```bash
R=owner/repo PR=3 AUTHOR=nesti-login             # AUTHOR = REVIEWER_NESTI_LOGIN
HEAD_SHA=$(gh pr view $PR -R $R --json headRefOid -q .headRefOid)
docker exec -i -e R=$R -e PR=$PR -e AUTHOR=$AUTHOR -e HEAD_SHA=$HEAD_SHA nesti-pr-reviewer python - <<'PY'
import hashlib, hmac, json, os, urllib.request
repo, pr = os.environ["R"], int(os.environ["PR"])
body = json.dumps({
    "action": "opened",
    "repository": {"full_name": repo},
    "pull_request": {
        "number": pr, "state": "open", "draft": False,
        "user": {"login": os.environ["AUTHOR"], "type": "User"},
        "head": {"sha": os.environ["HEAD_SHA"]},
    },
}).encode()
sig = hmac.new(os.environ["GITHUB_WEBHOOK_SECRET"].encode(), body, hashlib.sha256).hexdigest()
req = urllib.request.Request("http://127.0.0.1:8080/webhook/github", data=body, headers={
    "Content-Type": "application/json",
    "X-GitHub-Event": "pull_request",
    "X-GitHub-Delivery": f"nesti-{repo.replace('/', '__')}-{pr}-{os.environ['HEAD_SHA']}",
    "X-Hub-Signature-256": f"sha256={sig}",
})
with urllib.request.urlopen(req) as resp:
    print(resp.status, resp.read().decode())
PY
```

The expected answer is `202 {"delivery": "...", "state": "queued"}`. `skipped` carries the reason, which is also in `docker logs nesti-pr-reviewer`. Re-running the script is the retry path: a head commit that already has the bot's review is never reviewed twice.

## Disable, update, remove

- `nesti /plugin disable pr-reviewer`: unpublishes the subscription, then stops the container.
- `nesti /plugin update pr-reviewer --ref <ref> --trust`: prepares the new revision first. A failure leaves the running one in place.
- `nesti /plugin remove pr-reviewer`: removes the container and sources. It keeps `.env`.

## Security

- No agent and no `bash`: the model's output is only text in review comments and labels chosen from fixed lists.
- The container runs with a read-only rootfs as uid 65534, with all capabilities dropped and `no-new-privileges`. Its only mount is the generated prompt, read-only.
- No port is published. The reviewer shares one network with Nesti, the internal `nesti-plugins`; webhooks without a valid signature are rejected.
- The GitHub token goes only to GitHub and the OpenRouter key only to OpenRouter; no secret is logged. Under I2 the token can push (see Identity).
- PR content is untrusted input (LLM output and issue text). It reaches the model as text; a prompt injection can at worst change the review's text and labels.

## Limits

- The reviewer sees only the diff, not the surrounding code. Files beyond the 120 000-character diff budget, and files GitHub gives no patch for, are listed in the prompt, not reviewed.
- Verified on Linux only. On Docker Desktop with Git Bash, Nesti stores `NESTI_PROJECT_PATH` as a Docker path (`/run/desktop/mnt/host/...`). `configure.py`'s host-side rules check cannot read it and reports the rules directory as missing.

## Tests

```bash
python3 test_reviewer.py                                   # offline
NESTI_CHECKOUT=/path/to/nesti python3 test_reviewer.py     # adds Nesti's manifest validation and a real
                                                           # install / enable-without-settings in a temp Nesti root
```

## Contributing

Request access through the Nesti Discord channel. See [CONTRIBUTING.md](CONTRIBUTING.md) for the private-fork PR workflow and contribution terms.

## Licence

This plugin's original code and documentation are licensed under the [MIT License](LICENSE), copyright © 2026 Samet Temizer.

`prompts/review_task.md` and the functions `anchorable_lines` and `filter_comments` in `service/reviewer.py` are derived from robomp and retain their upstream copyright, © 2026 Stencil Labs, Inc. Their provenance, adaptations and complete MIT licence are in [prompts/NOTICE](prompts/NOTICE). Keep `LICENSE` and `prompts/NOTICE` with redistributed copies of this package, and retain the applicable notices when copying individual files or substantial portions.

The root licence does not replace third-party licences. Container base images and runtime-loaded skills remain under their respective licences. Redistributing built images or generated prompts requires preserving the applicable third-party notices and meeting those licences' terms.
