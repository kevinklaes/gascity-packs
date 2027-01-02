Use the built-in Gas City publish flow, retargeted at Gitea by the `gitea` pack.

This rig imports the `gitea` pack, so its forge is a Gitea server, not GitHub.
The push is a plain `git push` to `origin` over SSH. The pull request is opened
through the Gitea REST API by the pack's `gitea_pr.py` script. Never fall back
to the GitHub CLI (`gh`), GitHub, or a hand-written HTTP request, even when a
step below fails.

This prompt is self-sufficient: this step does not expand the `publish` helper
formula. Run every part below yourself.

If publishing is enabled, publish the finalized build-basic result. If
publishing is disabled, record a no-op publish outcome with the final artifact
paths.

For build-basic, a finalized result can be an approved source anchor/worktree.
Do not mark publish failed or downgrade the workflow merely because the launcher
rig root was not mutated. When publishing is disabled, record a `noop` publish
result while preserving the approved build outcome.

`gc.outcome` is the workflow step outcome, not the publish mode. Never set
`gc.outcome=noop`. A disabled/no-op publish is a successful publish step:

```bash
gc bd update "$CLAIMED_BEAD_ID" \
  --set-metadata 'gc.outcome=pass' \
  --set-metadata 'gc.publish_outcome=noop' \
  --set-metadata 'gc.publish_mode=disabled' \
  --set-metadata 'gc.build_outcome=pass' \
  --set-metadata 'gc.final_report=<final report path>' \
  --set-metadata 'gc.artifact_root=<artifact root>'
gc bd close "$CLAIMED_BEAD_ID" --reason 'Publishing disabled; build-basic result approved.'
```

For that disabled case, also record the workflow root metadata from step 8
with `gc.build.publish_status=noop`, `gc.build.publish_action=noop` and a reason
such as `push=false_open_pr=false`, plus `gc.build.merge_status=skipped:no_pr`
(no PR, so build-basic's CI gate and merge have nothing to do). Do not read the
token file and do not call the Gitea API.

## Inputs

- Push authorization: `{{push}}`. Open-PR authorization: `{{open_pr}}`. If a
  value is not rendered here, read `gc.var.push` and `gc.var.open_pr` from the
  workflow root bead (`gc.root_bead_id` on this step).
- Artifact root: `{{artifact_root}}`. The final report is the finalize stage's
  report under that root.
- Head branch: the branch holding the finalized result's worktree. If that
  worktree is on a detached HEAD, create the local branch
  `build/<workflow-root-id>` at its HEAD and use that.
- Base branch: the rig's `default_branch`, read from gc's rig config:

  ```bash
  BASE_BRANCH=$(gc rig list --json | python3 -c 'import json,os,sys
  rig = os.environ["GC_RIG"]
  print(next((r.get("default_branch", "") for r in json.load(sys.stdin)["rigs"] if r["name"] == rig), ""))')
  ```

  If it comes back empty, omit `--base` below; the script then falls back to
  `refs/remotes/origin/HEAD` and fails with `base_unresolved` if that is unset.

## 1. Preflight

Run these from the head branch's worktree before pushing.

- `git remote get-url origin` succeeds and the head branch is not the base
  branch.
- Locate the pack's script through the formula layer that supplied this
  prompt. Rig-imported pack commands are not registered as `gc` subcommands,
  so find the script from `gc formula show` instead:

  ```bash
  GITEA_PR=$(gc formula show build-basic --rig "$GC_RIG" --json | python3 -c 'import json,os,sys
  for layer in reversed(json.load(sys.stdin)["search_paths"]):
      script = os.path.join(os.path.dirname(layer), "assets", "scripts", "gitea_pr.py")
      if os.path.isfile(script):
          print(script)
          break')
  test -n "$GITEA_PR"
  ```

- `python3 "$GITEA_PR" parse-origin` exits 0. It reads no token and prints the
  API base, owner and repo. An SSH origin needs `GC_GITEA_BASE_URL` in this
  agent's environment (or `--base-url`); without it the script fails with
  `origin_unsupported`.
- Only when open-PR is authorized: the token file exists and is non-empty.
  Check existence only, never print or `cat` it:

  ```bash
  TOKEN_FILE="${GC_GITEA_TOKEN_FILE:-$HOME/.config/gitea/gc-bot.token}"
  test -s "$TOKEN_FILE"
  ```

A preflight failure is handled by step 7. A missing token is
`gc.failure_class=token_missing`.

## 2. Changelog (if push is authorized)

Run this only when push is authorized, after preflight passes, from the head
branch's worktree with `$HEAD_BRANCH` checked out (after the Inputs rule above
has created `build/<workflow-root-id>` for a detached worktree), so the commit
lands on `$HEAD_BRANCH`. If push is not authorized, skip to step 8 with `noop`
or the disabled reason; this step makes no commit then.

**First decide how this repo releases**, before any other check, fetch or edit
in this step. Read every `*.yml` and `*.yaml` file directly inside
`.github/workflows/`, `.forgejo/workflows/` and `.gitea/workflows/` of this
worktree; a folder that doesn't exist counts as empty. A *call* is a job's
`uses:` value whose workflow file name is one of those below, whatever the
owner, the path before it or the `@ref` after it. A commented-out line, a
`run:` script, a name or any other mention is not a call. The first row that
matches is the style:

| Order | The workflow files call | Style | What to do |
| --- | --- | --- | --- |
| 1 | `release-label-check.yml` or `release-on-merge.yml`, even if they also call `version-check.yml` | release-label | Leave `CHANGELOG.md` alone; CI writes it at merge. Step 5 puts a `## Changelog` block in the PR description. |
| 2 | `version-check.yml`, in at least one job that leaves `require-unreleased-bullet` out or sets it to `true` (a job with `require-unreleased-bullet: false` doesn't count) | bullet | Do the numbered list below. |
| 3 | anything else, or you can't tell | unknown | Leave `CHANGELOG.md` alone and write no block. |

An `## Unreleased` heading never decides the style: release-label repos have
one too. If a file can't be read, or `require-unreleased-bullet` is set to an
expression instead of `true` or `false`, and no other call settles the style,
it is unknown. When in doubt, don't touch `CHANGELOG.md`.

In release-label and unknown style this step ends here: no edit, no commit, no
failure, even if `CHANGELOG.md` has uncommitted changes. If the file has an
`## Unreleased` or `## [Unreleased]` heading, write one line in the publish
result artifact (step 8) naming the style and what decided it. Then continue to
step 3.

**Bullet style only:**

1. **Skip silently** when the worktree root has no `CHANGELOG.md`, or the file
   has no line that is exactly `## Unreleased` or `## [Unreleased]` (trailing
   whitespace ignored). Skipping makes no commit, adds nothing to the close
   reason or the publish result, and sets no metadata. Never create the file
   or the section.
2. **Require a clean file.** `CHANGELOG.md` must have no uncommitted changes:

   ```bash
   git diff --quiet HEAD -- CHANGELOG.md
   ```

   If it has some, do not commit someone else's edit under this step's
   message: this is a failure, handled by step 7 with
   `gc.failure_class=changelog_failed`.
3. **Resolve the base and the id.** Take `ROOT_ID` from this step's
   `gc.root_bead_id`. Fetch the base branch, then resolve the base ref:

   ```bash
   if [ -n "$BASE_BRANCH" ]; then
     git fetch origin "$BASE_BRANCH"
     BASE_REF="origin/$BASE_BRANCH"
   else
     BASE_REF=origin/HEAD
   fi
   git rev-parse --verify --quiet "$BASE_REF^{commit}" >/dev/null
   ```

   These two cases differ. A failing `git fetch` fails the publish: it is
   handled by step 7 with `gc.failure_class=changelog_failed`, before anything
   is pushed. A `BASE_REF` that does not resolve (the `rev-parse` above fails)
   is not a failure: skip the rest of this step, make no commit, and write one
   line in the publish result artifact (step 8) saying the changelog step was
   skipped because the base ref was unresolved.
4. **Find the bullets the branch added.** Run
   `git diff "$BASE_REF"...HEAD -- CHANGELOG.md`. An empty diff means the
   branch added no bullet. Otherwise compare the Unreleased section (the lines
   from the Unreleased heading to the next `## ` heading, including any `### `
   subsections) of the file at the merge base,
   `git show "$(git merge-base "$BASE_REF" HEAD):CHANGELOG.md"` (empty if the
   file did not exist there), with the same section at `HEAD`. A bullet is a
   line starting with `- ` or `* `, plus its indented continuation lines.
   Bullets present at `HEAD` and not at the merge base are the added ones.
   Edits elsewhere in the file, such as a typo fix under a release section,
   add none.
5. **No added bullet:** add exactly one. It is one sentence in plain words
   saying what the change does for the repo or its users, taken from the final
   report, ending with ` (<workflow root bead id>)`, for example
   `- The publisher now retries a dropped push once (<workflow root bead id>)`.
   Use the file's bullet marker (default `- `). Put it first in the Unreleased
   section or, when the section uses `### ` subsections, first under the one
   that fits (Added, Changed, Fixed, ...) if it exists, else first in the
   section. The bullet follows the same rule as PR text: no host names, IPs,
   tokens, absolute paths, bead dumps or private notes.
6. **Added bullets without the id:** keep their wording and append
   ` (<ROOT_ID>)` to the last line of each added bullet that does not already
   contain `ROOT_ID`. Add no new bullet.
7. **Commit only `CHANGELOG.md`, only when it changed**, with the worktree's
   existing git identity and never `--no-verify`:

   ```bash
   if ! git diff --quiet -- CHANGELOG.md; then
     git commit -m 'changelog: <short summary> (<workflow root bead id>)' -- CHANGELOG.md
   fi
   ```

   A re-run where every added bullet already carries the id changes nothing
   and makes no commit. A failing commit is handled by step 7 with
   `gc.failure_class=changelog_failed`. Then continue to step 3 as usual; the
   new commit sits on top of the builder's, so create-if-absent and
   `--force-with-lease` work unchanged.
8. **Releases are the owner's.** Never edit `VERSION`, never create or rename
   a `## X.Y.Z` section or move bullets into one, and touch no line outside the
   Unreleased section.

## 3. Push (if push is authorized)

Push over SSH with plain git. No token is used for the push. Use
create-if-absent or expected-object-id update only:

- New remote branch: `git push origin "refs/heads/$HEAD_BRANCH:refs/heads/$HEAD_BRANCH"`.
- Existing remote branch: `git push --force-with-lease="$HEAD_BRANCH:<expected remote sha>" origin "$HEAD_BRANCH"`.

Fail closed if the remote cannot enforce atomic or lease-checked semantics.
If push is not authorized, skip to step 8 with `noop` or the disabled reason.

## 4. Stop here when open-PR is not authorized

If `open_pr` is false, stop after the push. Record
`gc.build.publish_action=push`, `gc.build.publish_status=published`,
`gc.publish_outcome=pushed` and `gc.publish_mode=push`. Do not run the script's
`open-pr` subcommand, so the token is never read. Write no PR keys on the
workflow root; record `gc.build.merge_status=skipped:no_pr` there instead.

## 5. Prepare the title and body

Create a PR only after the push succeeds and the sanitized title and body pass
policy. Derive both from the final report: one plain-text title line, and a
body with no secrets, no absolute home or city paths, and no bead dumps. Step 6
writes the body to a temp file outside every worktree, uses it and removes it;
don't create that file here.

Collect the PR's labels from the final report and the body: each release label
on a `Label:` line (for example ``Label: `release:minor` ``, so
`release:minor`; likewise `release:patch` or `release:major`), plus any label
the report explicitly says to apply. Use the names exactly as written. If none
is named, there are no labels; never guess one.

In release-label style (step 2), the body must hold exactly one `## Changelog`
section with at least one `- ` bullet, outside any HTML comment, whether or not
the repo has a `CHANGELOG.md`:

- If the final report supplies a valid section, use it as it is and add no
  second one. If it supplies an empty one, fill it in; if it supplies several,
  merge them into one.
- Otherwise write the section as the last one in the body. Each bullet says in
  plain words what the change does for the repo or its users, follows the same
  rules as the rest of the body, and ends with ` (<workflow root bead id>)`,
  for example
  `- The publisher now retries a dropped push once (<workflow root bead id>)`.
- With the label `release:none` and no section in the report, you may leave it
  out.

In bullet and unknown style, add no such section.

## 6. Open or reuse the pull request

Run this whole block as one shell call. A variable set in one call may be gone
in the next, and then the script gets an empty path instead of the body:

```bash
BODY_FILE=$(mktemp "${TMPDIR:-/tmp}/gitea-pr-body.XXXXXX")
cat > "$BODY_FILE" <<'GITEA_PR_BODY_END'
<sanitized body>
GITEA_PR_BODY_END
python3 "$GITEA_PR" open-pr \
  --head "$HEAD_BRANCH" \
  --base "$BASE_BRANCH" \
  --title '<sanitized title>' \
  --label '<label>' \
  --body-file "$BODY_FILE"
STATUS=$?
rm -f "$BODY_FILE"
test "$STATUS" -eq 0
```

Pass one `--label '<name>'` line per label, and no `--label` when step 5 found
none: remove that line then. Keep `--body-file` last, with no backslash after
it. The script adds existing repo labels by name to the PR, whether it created
or reused it.

On success it prints one JSON object: `url`, `number`, `state`, `created`,
`body_set`, `labels`, `head`, `base`, `api_base`, `owner`, `repo`, `forge`.
`created=false` means an open PR for this head and base already existed and was
reused; that is a success. `body_set=true` means the reused PR had an empty
description and this call filled it in; a description with text is never
changed.

A `body_empty` error means the script got no description; it made no request.
Write the body again and run the whole block again, exactly once. A second
`body_empty` is a step 7 failure with `gc.failure_class=body_empty`.

A `label_missing` or `label_failed` error comes after the PR exists: its error
JSON also carries `pr_url`, `pr_number` and `created`. The publish still
counts as published. Go on to step 8 with that URL and number as the PR, add
`gc.build.publish_label_error=<code>` to the workflow root metadata, and name
the label that wasn't applied in the close reason so an operator can add it by
hand. Do not retry, and do not treat it as a step 7 failure.

Any other error is a step 7 failure, even one that carries `pr_url`. That one
means the PR is open but its description is still empty, because filling it in
failed. The message names the PR, so `gc.failure_reason` does too.

The token is read from the token file only. Never pass it on the command line,
never export it, and never echo it.

## 7. Failure handling

If any step fails (preflight, changelog, push, or a nonzero exit from the
script other than the label errors in step 6 and the single `body_empty` retry
there), do not retry through another tool. The script prints
`{"error": "<code>", "message": "<text>"}` on stderr. Leave any pushed branch
in place so an operator can open the PR by hand, and record:

```bash
gc bd update "$CLAIMED_BEAD_ID" \
  --set-metadata 'gc.outcome=fail' \
  --set-metadata 'gc.failure_class=<error code, e.g. token_missing or changelog_failed>' \
  --set-metadata 'gc.failure_reason=<token-free message>' \
  --set-metadata 'gc.publish_outcome=failed' \
  --set-metadata 'gc.publish_mode=<push|push_pr>' \
  --set-metadata 'gc.build_outcome=pass' \
  --set-metadata 'gc.final_report=<final report path>' \
  --set-metadata 'gc.artifact_root=<artifact root>'
```

and on the workflow root `gc.build.publish_status=failed`,
`gc.build.publish_action=failed`, `gc.build.merge_status=skipped:no_pr`, and
the error code plus token-free message as `gc.build.publish_reason`. Never fall
back to `gh` or GitHub.

## 8. Record the result

Write a publish result artifact under the artifact root (for example
`<artifact root>/publish-result.md`) holding the PR URL, number, state,
`created`, head, base, and the publish action. Then record on this step:

```bash
gc bd update "$CLAIMED_BEAD_ID" \
  --set-metadata 'gc.outcome=pass' \
  --set-metadata 'gc.publish_outcome=<published|pushed|noop>' \
  --set-metadata 'gc.publish_mode=<push_pr|push|disabled>' \
  --set-metadata 'gc.build_outcome=pass' \
  --set-metadata 'gc.final_report=<final report path>' \
  --set-metadata 'gc.artifact_root=<artifact root>'
```

and on the workflow root bead:

- `gc.build.publish_status=published|noop|failed`
- `gc.build.publish_action=push|pr|push_pr|noop|failed`
- `gc.build.publish_recorded_at=<UTC timestamp>`
- `gc.build.publish_artifact_path=<publish result artifact path>`
- `gc.build.publish_reason=<short machine-readable reason>`
- `gc.build.publish_remote_status=<whether origin was present and reachable>`

When the script's `open-pr` succeeded, whether it opened a PR
(`created=true`) or reused an open one (`created=false`), the root also gets
these, with `gc.build.publish_status=published` and
`gc.build.publish_action=push_pr`:

- `gc.build.pr_url=<url from the script>` (the key GitHub run roots carry and
  run-finished notifiers read)
- `gc.build.pr_number=<number from the script>` (the same key as on GitHub run
  roots; the bare integer, e.g. `4`)
- `gc.build.publish_pr_url=<url from the script>` (gitea pack addition)
- `gc.build.publish_pr_number=<number from the script>` (gitea pack addition)
- `gc.build.publish_forge=gitea` (gitea pack addition)
- `gc.build.pr_head_branch=<head branch>` and
  `gc.build.pr_head_worktree=<absolute path of the head branch's worktree>`
  (build-basic's CI fix rounds push there)
- `gc.build.publish_api_base=<api_base>`, `gc.build.publish_owner=<owner>` and
  `gc.build.publish_repo=<repo>`, from the script's JSON (build-basic's CI gate
  reads the PR's statuses there; its merge checks the checkout's origin still
  names this repo)

For example, with the root id from this step's `gc.root_bead_id`:

```bash
gc bd update "<workflow-root-id>" \
  --set-metadata 'gc.build.pr_url=<url>' \
  --set-metadata 'gc.build.pr_number=<number>' \
  --set-metadata 'gc.build.publish_pr_url=<url>' \
  --set-metadata 'gc.build.publish_pr_number=<number>' \
  --set-metadata 'gc.build.publish_forge=gitea' \
  --set-metadata 'gc.build.pr_head_branch=<head branch>' \
  --set-metadata 'gc.build.pr_head_worktree=<worktree path>' \
  --set-metadata 'gc.build.publish_api_base=<api_base>' \
  --set-metadata 'gc.build.publish_owner=<owner>' \
  --set-metadata 'gc.build.publish_repo=<repo>' \
  --set-metadata 'gc.build.publish_status=published' \
  --set-metadata 'gc.build.publish_action=push_pr'
```

Push-only, no-op and failed publishes write none of the PR keys; they record
`gc.build.merge_status=skipped:no_pr` instead.

The final report's publish fields use the same names as the gascity flow. When
a PR was opened or reused, close with its URL and state:

```bash
gc bd close "$CLAIMED_BEAD_ID" --reason 'Published to Gitea: <url> (<state>, created=<true|false>).'
```

Close only after the push, PR creation, or no-op publish result is recorded.
