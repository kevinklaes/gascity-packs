# gitea

Publish `build-basic` results as Gitea pull requests, on the rigs that ask for
it.

Import this pack on a rig whose primary forge is a Gitea server. On that rig the
build publish stage still pushes the branch over SSH with plain `git`, then
opens (or reuses) the pull request through the Gitea REST API instead of `gh`.
It records the same publish metadata the gascity publish stage records. Every
rig that does not import the pack keeps the gascity `gh` path, byte for byte.

## What it does and doesn't do

Does:

- Shadow the gascity publish-stage prompts on importing rigs:
  `assets/workflows/build-basic/publish.md`, `build-base/publish.md`, and
  `publish/{preflight,push,open-pr}.md`. The formulas and their step IDs stay
  gascity's; only the prose changes.
- Ship `assets/scripts/gitea_pr.py`, a standard-library Python script that
  parses `origin`, reads the bot token from a file, finds or creates the PR
  (`GET`/`POST /api/v1/repos/{owner}/{repo}/pulls`), and adds the labels it is
  given (`GET /labels`, `POST /issues/{number}/labels`). For `build-basic`'s CI
  gate it also reads a PR's head commit statuses and Actions job logs, and
  squash-merges a PR (see "CI gate and merge").
- Ship two pack commands, `gitea open-pr` and `gitea parse-origin`, that wrap
  the script.

Doesn't:

- Change the gascity pack, its agents, or rigs that don't import this pack.
- Touch the GitHub issue-fix or PR-review workflows.
- Merge, except through `build-basic`'s `ci-merge` step, when CI is green (or
  absent) and `merge` is true.
- Approve, assign reviewers, or comment on PRs. It labels a PR only with
  existing repo labels the run names (see "Labels"), and never creates a
  label. No Gitea issues or webhooks. It reads commit statuses and Actions
  logs, but never re-runs or cancels Actions.
- Create the bot account or its token. That's an operator task, described
  below.
- Open draft or `WIP:` PRs.

## Enable it on one rig

Import gascity and this pack at rig scope. The binding names matter (see the
next section):

```toml
[[rigs]]
name = "demo-app"
default_branch = "main"

[rigs.imports.gc]
source = "https://github.com/gastownhall/gascity-packs/tree/main/gascity/roles"
version = "sha:<pin>"

[rigs.imports.gitea]          # binding must sort after "gc"
source = "https://github.com/kevinklaes/gascity-packs/tree/main/gitea"

# Settings for the rig's publisher (see "Configuration").
[[rigs.overrides]]
agent = "publisher"
env = { GC_GITEA_BASE_URL = "http://192.0.2.10:3000", GC_GITEA_TOKEN_FILE = "~/.config/gitea/gc-bot.token" }
```

If your city imports gascity at **city** scope (`[imports.gc]` in `pack.toml`)
instead, keep the `[rigs.imports.gitea]` block and set the env with a city
patch instead, because `[[rigs.overrides]]` only reaches agents that a rig
import brings in:

```toml
[[patches.agent]]
rig = "demo-app"
name = "gc.publisher"
env = { GC_GITEA_BASE_URL = "http://192.0.2.10:3000" }
```

Check the result from the rig directory. The publish step should come from this
pack:

```sh
gc formula show build-basic --rig demo-app --json
```

Its `search_paths` ends with this pack's `formulas/` dir. The
`build-basic.publish` step description either holds this pack's text, or (gc
moves large prompts out of line) names
`.../gitea/assets/workflows/build-basic/publish.md` as its resolved prompt
file.

### The binding-order rule

gc resolves a step's `description_file` through the rig's formula layers, from
lowest to highest priority: city pack imports, the city's `formulas/`, the
rig's imports **in sorted binding-name order**, and then the rig's
`formulas_dir`. The highest layer that ships the asset wins.

So when gascity and this pack are both rig imports, this pack's binding name
must sort after gascity's. `gitea` sorts after `gc` and wins. A binding such as
`aaa-gitea` sorts before `gc` and **silently loses**: the rig keeps the gascity
prompts and publishes with `gh`. `gitea/tests/test_composition_live_gc.py`
pins both outcomes against a real `gc`.

When gascity is imported at city scope, every rig import sits above it, so the
gitea binding wins whatever its name. Use `gitea` anyway, so the config stays
correct if gascity later moves to rig scope.

The pack ships an empty `formulas/` directory (`formulas/.gitkeep`) on purpose.
gc adds a formula layer only for a pack whose `formulas/` dir exists. The pack
defines no formulas.

## The publish flow

On an importing rig, the `build-basic` publish step (run by gascity's
`gc.publisher` agent) does the following:

1. **Preflight.** `git remote get-url origin` works. The script is found, and
   `parse-origin` resolves the API base. When `open_pr` is on, the token file
   exists and is non-empty (`test -s`; it is never printed).
2. **Changelog.** When `push` is on, it reads which shared release workflows
   the repo's own workflow files call, and decides the style from that:
   - `release-label-check` or `release-on-merge`, with or without
     `version-check`: **release-label** style. `CHANGELOG.md` is left alone,
     because CI writes it at merge.
   - `version-check` without `require-unreleased-bullet: false`: **bullet**
     style. It makes sure the branch adds a bullet under `## Unreleased` in the
     root `CHANGELOG.md` that ends with the run's root bead id, and commits it
     as `changelog: ...`. A repo without that file or section is left alone.
   - Anything else, or when it can't tell: **unknown**. `CHANGELOG.md` is left
     alone. An `## Unreleased` heading by itself decides nothing.

   `VERSION` and release sections are never touched.
3. **Push** over SSH with plain `git push`, create-if-absent or
   `--force-with-lease`. No token is used.
4. If `open_pr` is off, it **stops** after the push. The token file is never
   read.
5. It prepares the sanitized PR title and body, and collects the labels the
   final report or body names (see "Labels"). In a release-label repo the body
   also gets one `## Changelog` section, which `release-label-check` requires.
6. In one shell call it writes the body to a `mktemp` file outside the
   worktree, runs `gitea_pr.py open-pr --head <branch> --base <rig
   default_branch> --title ... [--label <name> ...] --body-file ...`, and
   removes the file. Without a description the script refuses with `body_empty`
   before any request, and the step tries once more. The script lists open PRs
   (paginated) and reuses one that matches head, base and repo
   (`created=false`). Otherwise it creates the PR (`created=true`). A 409 or 422
   on create is resolved by listing again, so a re-run never makes a duplicate.
   A reused PR whose description is empty gets this one (`body_set=true`). Then
   it adds each label.
7. It records the result and closes the step, naming the PR URL and state.

A description that has text is never changed, so a `## Changelog` section
missing from a reused PR's description has to be added there by hand. Only an
empty description is filled in.

When `push` and `open_pr` are both off, the step records the same `noop`
result gascity does, and never reads the token.

### Labels

Repos whose CI checks for a release label (`release:major`, `release:minor`,
`release:patch`) fail every PR that lacks one. Build runs name the label in
their final report, on a line such as ``Label: `release:minor` ``. The publish
prompt passes each label the report or body names as `--label`, and none when
it names none; it never guesses one.

After the PR is opened or reused, the script lists the repo's labels
(paginated), resolves each name to its id (exact, case-sensitive match), and
adds the ones the PR doesn't already carry with
`POST /api/v1/repos/{owner}/{repo}/issues/{number}/labels`. A label already on
the PR costs no request, so a re-run is idempotent. The success JSON lists
them under `labels`. Only repo labels are looked up, not organization labels.

A name the repo doesn't define fails with `label_missing`, but only after the
PR exists and after the labels that do exist were added. Any other error while
labelling is `label_failed` (its `cause` is the underlying code). Both error
lines also carry `pr_url`, `pr_number` and `created`, and the publish step
still records the PR as published, plus
`gc.build.publish_label_error=<code>` on the workflow root, so an operator
adds the label by hand.

### Base branch

The prompt passes `--base` from the rig's `default_branch`, which it reads with
`gc rig list --json` for `$GC_RIG`. Only when that is empty does the script
fall back to `refs/remotes/origin/HEAD`. A checkout made with `git fetch`
rather than `git clone` often lacks that ref, and then the script fails with
`base_unresolved`.

### How the prompt finds the script

gc 1.5 composes a rig import's commands but does not register them as `gc`
subcommands, so `gc gitea open-pr` is not available to a rig-imported pack.
The prompt therefore finds the script through the layer that supplied it: the
highest `search_paths` entry of `gc formula show build-basic --rig "$GC_RIG"
--json` whose sibling `assets/scripts/gitea_pr.py` exists. The pack commands
still work wherever gc registers them, for example with a city-scope import,
or by hand.

### Metadata

The publish step writes `gc.outcome`, `gc.publish_outcome`, `gc.publish_mode`,
`gc.build_outcome`, `gc.final_report` and `gc.artifact_root`. The workflow root
gets `gc.build.publish_status`, `gc.build.publish_action`,
`gc.build.publish_recorded_at`, `gc.build.publish_artifact_path`,
`gc.build.publish_reason` and `gc.build.publish_remote_status`, with the same
values and meanings as on the gh path.

When a PR is opened or reused, the root also gets the PR identity, under the
same keys GitHub run roots carry, so tools that read a run's PR (such as a
run-finished notifier) need no forge-specific code:

| Key | Value |
| --- | --- |
| `gc.build.pr_url` | The PR's web URL (`html_url`) |
| `gc.build.pr_number` | The PR number |

This pack also writes keys of its own, with the same PR identity plus what
`build-basic`'s CI gate and merge read:

| Key | Value |
| --- | --- |
| `gc.build.publish_pr_url` | The PR's web URL (`html_url`) |
| `gc.build.publish_pr_number` | The PR number |
| `gc.build.publish_forge` | `gitea` |
| `gc.build.publish_label_error` | Only when the PR was opened but a label wasn't applied: `label_missing` or `label_failed` |
| `gc.build.publish_api_base`, `gc.build.publish_owner`, `gc.build.publish_repo` | The script's `api_base`, `owner` and `repo` |
| `gc.build.pr_head_branch`, `gc.build.pr_head_worktree` | The PR's head branch and the worktree holding it |

Push-only, no-op and failed publishes write none of these. They record
`gc.build.merge_status=skipped:no_pr` instead.

## CI gate and merge

With `open_pr=true`, gascity's `build-basic` waits for the PR's CI after
publish, sends red CI back to the builder for fix rounds on the same branch,
and squash-merges on green. The gascity README's "CI gate and merge
(build-basic)" section has the full description. On a rig that imports this
pack:

| Variable | Default | Effect |
| --- | --- | --- |
| `merge` | `true` | `false` leaves the PR open after green CI (`skipped:merge_false`). |
| `ci_fix_rounds` | `3` | Red-CI fix rounds before the run fails (`ci_red`); clamped to 0..10. |
| `ci_timeout_minutes` | `90` | The wait per gate round; clamped to 1..240. |

- **The gate** (gascity's `checks/ci-gate.sh`, an exec check with no model)
  finds this pack's `gitea_pr.py` through `search_paths` and runs `ci-status`:
  the PR's head sha, then `GET
  /api/v1/repos/{owner}/{repo}/commits/{sha}/status`, paged. Per context,
  `pending` waits; `success`, `warning` and `skipped` pass; `failure` and
  `error` are red. Before a context counts as red, the gate reads all its
  statuses (`.../commits/{sha}/statuses`) and takes the newest Actions run: a
  workflow that is started again, for example because the PR's text was edited,
  cancels its older run, which can report that after the new one has started. A
  check that was cancelled and not started again waits 5 minutes and is red
  then. Only-skipped is green even when the combined state says
  `pending`. No status within 5 minutes of the first round means no CI, and
  the PR merges. A repo declared in `no_ci` doesn't wait those 5 minutes.
- **Read token for the gate.** gc runs checks without the publisher's
  environment, so the gate never sees `GC_GITEA_TOKEN_FILE`. Give it a
  read-only token (`read:repository`) in the city's `.gc/ci-gate.json`, keyed
  by the API base's `host:port`, for example
  `{"token_files": {"gitea.example:3001": "/home/ops/.config/gitea/ci-read.token"}}`.
  Without it, every PR-opening run fails with `ci_unreadable` and does not
  merge. The same file takes two optional keys, `ask_once` and `no_ci` (keyed by
  the same `host:port`); see "Ask once, and repos without CI" in the gascity
  pack's README before setting either.
- **Write token for the merge.** `ci-merge` runs in the publisher's session.
  `gitea_pr.py merge` reads `GC_GITEA_TOKEN_FILE` there, and nothing else
  does. It sends `POST /api/v1/repos/{owner}/{repo}/pulls/{n}/merge` with
  `{"Do": "squash", "delete_branch_after_merge": true, "head_commit_id":
  "<sha CI judged>"}`. Its API base comes only from the checkout's origin and
  `GC_GITEA_BASE_URL`. It refuses (`failed:repo_mismatch`) when that differs
  from the repo the publish recorded.
- A refused merge (branch protection, conflict, permission) records
  `gc.build.merge_status=failed:http_<code>`, leaves the PR open and fails the
  run. Nothing retries it.
- By default the gate holds the rig's serial control lane while it waits, so
  other runs in the rig pause at their next check until it returns. With
  `ask_once` it looks once per call and frees the lane in between. That needs a
  gc that knows exit 118: an older gc reads it as red CI and starts a fix round.
- **Rollout:** create `.gc/ci-gate.json` first. Then import gascity from a
  version that has the steps, and bump this pack to the same version.

## Configuration

Each setting resolves in this order: a flag, then an environment variable, then
a default.

| Setting | Flag | Environment | Default |
| --- | --- | --- | --- |
| Gitea web base URL | `--base-url` | `GC_GITEA_BASE_URL` | `scheme://host[:port]` of an `http(s)` origin |
| Token file | `--token-file` | `GC_GITEA_TOKEN_FILE` | `~/.config/gitea/gc-bot.token` |

Set per-rig values on the publisher's environment, as in the examples above.
Pack commands and the script inherit the agent's environment.

**SSH origins need the base URL.** From
`ssh://git@192.0.2.10:2222/acme/demo-app.git`, the script can tell the owner
and repo, but not the web port: SSH (2222) and HTTP (3000) differ. It won't
guess. Without `GC_GITEA_BASE_URL` it fails with `origin_unsupported`. The same
goes for scp-style `git@host:owner/repo.git` origins. For an `http(s)` origin,
the base comes from the origin unless you override it.

The script talks to the forge directly. It ignores `*_proxy` environment
variables, so the token is never handed to a proxy. It refuses HTTP redirects,
so the `Authorization` header is never forwarded to another host or downgraded
from `https` to `http`.

## The token file

```sh
mkdir -p ~/.config/gitea
umask 077
printf '%s\n' '<token>' > ~/.config/gitea/gc-bot.token
chmod 600 ~/.config/gitea/gc-bot.token
```

- The token is read only from this file. There is no `--token` flag, and the
  script ignores `GITEA_TOKEN`-style environment variables. It is stripped of
  surrounding whitespace and sent only in the `Authorization: token ...` header.
- Every message the script prints passes through a redaction filter, and no
  traceback is printed (unless `GC_GITEA_DEBUG=1`, which is redacted too).
- If the file is readable by group or other, the script prints a warning and
  carries on. Run `chmod 600` on it.
- A missing, empty or unreadable file fails closed (see below). The branch
  stays pushed.

### The `gc-bot` account

Create a dedicated, restricted Gitea user for the token, for example `gc-bot`:

- Not a site admin, and not an organization owner.
- A collaborator on only the repos it publishes to, with **write** access: what
  is needed to push a branch and open a PR. Give no admin access to the repo.
- It must not push to the protected default branch or bypass required
  reviews. To let `build-basic` merge green PRs, allow `gc-bot` to merge into
  the base branch (the branch protection's merge allowlist). Without that, a
  merge is refused with `failed:http_<code>` (for example `http_405`), the PR
  stays open, and a person merges it. Granting the permission is an operator
  task.
- Scope its access token to repositories only (`write:repository`), with no
  admin, organization or user scopes.
- Give the CI gate a second, read-only token (`read:repository`). Never put the
  write token in `.gc/ci-gate.json`.

Pushes go over SSH with the publisher's own key. The write token is used only
for the pull-request API: opening PRs and the `ci-merge` step's merge.

## Errors and the manual fallback

The script exits 2 and prints one JSON line on stderr,
`{"error": "<code>", "message": "<text>"}`, that never contains the token. The
publish step records it as `gc.outcome=fail`, with
`gc.failure_class=<code>` and `gc.build.publish_status=failed`. It never falls
back to `gh` or GitHub.

| Code | Meaning |
| --- | --- |
| `token_missing` | The token file doesn't exist (the message names the path). |
| `token_empty` | The token file is empty after stripping whitespace. |
| `token_unreadable` | The token file can't be read (permissions, a directory, not UTF-8). |
| `origin_missing` | `git remote get-url origin` failed. |
| `origin_unsupported` | The origin isn't `http(s)`, `ssh` or scp-style `<owner>/<repo>`, or it is SSH and no base URL is set. |
| `base_url_invalid` | The base URL override isn't a plain `http(s)` URL. |
| `base_unresolved` | No `--base`, and `origin/HEAD` is unset. |
| `head_unresolved` / `head_is_base` | Detached HEAD with no `--head`, or the head is the base. |
| `title_empty` / `body_unreadable` | Bad title or body input. |
| `body_empty` | No description: no `--body-file`, an empty path, an empty file, or a file of only white space. Checked before the token is read. |
| `label_empty` | A `--label` is blank. Checked before the token is read. |
| `label_missing` | The PR is open, but the repo has no label by that name (`missing` lists them). The error line carries `pr_url`, `pr_number`, `created`. |
| `label_failed` | The PR is open, but labelling it failed (`cause` is the HTTP or API code). Same PR fields. |
| `http_<status>` | Gitea answered with an error (`http_401` is a bad token, `http_404` a wrong repo or no access, `http_302` a refused redirect). If filling in a reused PR's empty description failed, the line carries `pr_url`, `pr_number`, `created`. |
| `api_error` | The server couldn't be reached, or the reply wasn't JSON. Same PR fields when it happened while filling in a description. |

To finish by hand after a failure, the pushed branch is still on the remote.
Open the repo in the Gitea web UI, choose **New Pull Request**, select the rig's
default branch as the base and the pushed branch as the head, and create it.
Then fix the cause (usually the token file or `GC_GITEA_BASE_URL`) before the
next run. A re-run finds the PR you opened and reuses it, and fills in its
description if that is empty.

Check the configuration without touching the token:

```sh
python3 <pack>/assets/scripts/gitea_pr.py parse-origin
```

## Tests

```sh
python3 -m pytest gitea/tests -q
GC_TEST_BIN="$(command -v gc)" python3 -m pytest gitea/tests/test_composition_live_gc.py -q
```

The unit tests run the script against a local fake Gitea (`http.server` on
127.0.0.1). They cover create, reuse, the 409/422 race, pagination, a missing
description, filling in an empty one on a reused PR (and leaving any other
alone), labels (created and reused PRs, already present, missing, label
pagination), HTTP errors, refused redirects, and a sentinel token that must
never appear outside the `Authorization` header. The live test stands up scratch cities with a real
`gc` and checks which pack supplies the publish prompts.
