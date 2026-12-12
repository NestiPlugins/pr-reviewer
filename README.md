# pr-reviewer

A Nesti plugin that reviews the GitHub PRs Nesti opens. It sends the PR title, body and diff to one OpenRouter model call, adds a rank label (`review:p0`–`review:p3`) and a type label, and posts one comment-only review. It never approves, merges or pushes. GitHub only; it sees the diff, not the rest of the code.

## Install

```bash
nesti /plugin install NestiPlugins/pr-reviewer
```

Nesti shows what the package runs and asks you to trust it, then builds the image and prints the path of the settings file.

## Identity

The reviewer needs its own GitHub machine account, never the one Nesti pushes with. Create the account and its token yourself.

- **Recommended:** the repository in an organization, the account with the **Triage** role, and a fine-grained PAT for that one repository with Contents: read, Pull requests: read and write, Issues: read, Metadata: read.
- **Supervised pilot only:** a personal repository with the account as collaborator and a classic PAT with `repo` scope. That token can push; `enable` warns about it.

## Labels

Create the labels before the first enable; `enable` refuses while any is missing:

```bash
R=owner/repo
for l in triaged review:p0 review:p1 review:p2 review:p3 feat fix docs refactor perf test chore ci build; do gh label create "$l" -R "$R"; done
```

## Settings

Copy `.env.example` to the settings file `install` printed (`<Nesti>/.private/plugins/config/pr-reviewer/.env`) and fill it in:

| Key | Meaning |
|---|---|
| `GITHUB_WEBHOOK_SECRET` | Signs Nesti's deliveries; generate it with `openssl rand -hex 32` |
| `GITHUB_TOKEN` | The reviewer account's PAT (see Identity) |
| `REVIEWER_BOT_LOGIN` | The reviewer account's login |
| `REVIEWER_NESTI_LOGIN` | The login Nesti opens PRs with; PRs by other authors are skipped |
| `REVIEWER_REPO` | The one `owner/repo` Nesti manages |
| `OPENROUTER_API_KEY` | OpenRouter key for the review model |
| `REVIEWER_MODEL` | Optional OpenRouter model id with an optional `:<effort>`; default `deepseek/deepseek-v4-pro:high` |

Change `REVIEWER_MODEL` or `OPENROUTER_API_KEY` later with `nesti /pr-reviewer <KEY> <value>` (value `-` asks for a secret at a hidden prompt); an enabled reviewer restarts.

## Enable

```bash
nesti /boost                       # only if the managed project has no .omp/rules yet
nesti /plugin enable pr-reviewer
```

`enable` checks the settings, the token, the Triage role and the labels, and reports every problem at once. From then on every PR Nesti opens gets one review. Run `enable` again after changing skills or running `nesti /boost`; `nesti /plugin list` then shows the reviewer as `stale`. If a PR gets no review, check `docker logs nesti-pr-reviewer`.

## Update, disable, remove

```bash
nesti /plugin update pr-reviewer     # latest revision; a failure keeps the running one
nesti /plugin disable pr-reviewer
nesti /plugin remove pr-reviewer     # keeps your .env
```

## Contributing

Contribute through a fork and a pull request; see [CONTRIBUTING.md](CONTRIBUTING.md) for the workflow and contribution terms.

You can visit the Nesti Plugins Telegram channel: https://t.me/nestiplugins

## Licence

This plugin's original code and documentation are licensed under the [MIT License](LICENSE), copyright © 2026 Samet Temizer.

`prompts/review_task.md` and the functions `anchorable_lines` and `filter_comments` in `service/reviewer.py` are derived from robomp and retain their upstream copyright, © 2026 Stencil Labs, Inc.; their provenance, adaptations and complete MIT licence are in [prompts/NOTICE](prompts/NOTICE). Keep `LICENSE` and `prompts/NOTICE` with redistributed copies of this package, and retain the applicable notices when copying individual files or substantial portions.

The root licence does not replace third-party licences: container base images and runtime-loaded skills remain under their own licences. Redistributing built images or generated prompts requires preserving the applicable third-party notices and meeting those licences' terms.
