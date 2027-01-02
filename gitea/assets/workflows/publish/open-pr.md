
If open_pr is {{open_pr}}, create a PR only after push succeeds and sanitized
title/body from final report {{final_report}} pass policy.

Gitea forge (this rig imports the `gitea` pack): open or reuse the PR with the
pack script, located as in preflight (`$GITEA_PR`), never with `gh`, GitHub, or
a hand-written HTTP request. Run this whole block as one shell call. A variable
set in one call may be gone in the next, and then the script gets an empty path
instead of the body:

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

Pass one `--label` line for each label the final report or body names, such as
the release label on a ``Label: `release:minor` `` line; remove that line when
it names none. Keep `--body-file` last, with no backslash after it.

`--base` is the rig `default_branch` from `gc rig list --json`. The script
prints JSON with `url`, `number`, `state`, `created` and `body_set`;
`created=false` means an existing open PR was reused, and `body_set=true` that
its description was empty and this call filled it in. Record
`gc.build.pr_url` and `gc.build.pr_number` (the script's `url` and `number`;
the keys GitHub run roots carry and run-finished notifiers read), plus
`gc.build.publish_pr_url`, `gc.build.publish_pr_number` and
`gc.build.publish_forge=gitea`, on the workflow root, and name the PR URL and
state in the close reason.

A `body_empty` error means the script got no description; it made no request.
Write the body again and run the whole block again, exactly once. A second
`body_empty` is a failure like any other, with `gc.failure_class=body_empty`.

On a nonzero exit the script prints `{"error": "<code>", "message": "..."}` on
stderr. Record `gc.outcome=fail` and `gc.failure_class=<code>` (for example
`token_missing`), set `gc.build.publish_status=failed`, and leave the pushed
branch in place for a manual PR. Never fall back to `gh` or GitHub. The
exception is `label_missing` or `label_failed`: the PR exists (the error JSON
carries `pr_url`, `pr_number` and `created`), so record it as published as
above, add `gc.build.publish_label_error=<code>` on the workflow root, and
leave the label for an operator. Any other error is a failure, even one that
carries `pr_url`: that one means the PR is open but its description is still
empty, because filling it in failed.
