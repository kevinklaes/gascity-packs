This is the `build-base` publish stage. Treat it as a virtual contract that concrete formulas may override.

If `push` or `open_pr` is enabled, publish the finalized build result according to the workflow metadata. If publishing is disabled, record the exact reason and leave the artifacts ready for a later publisher.

Write a publish result artifact under the workflow artifact root when one is
available. Record the same publish outcome on the workflow root bead and this
publish step before closing.

Required workflow root metadata:

- `gc.build.publish_status=published|noop|failed`
- `gc.build.publish_action=push|pr|push_pr|noop|failed`
- `gc.build.publish_recorded_at=<UTC timestamp>`
- `gc.build.publish_artifact_path=<publish result artifact path>`
- `gc.build.publish_reason=<short machine-readable reason>`

For disabled publishing, use `gc.build.publish_status=noop`,
`gc.build.publish_action=noop`, and a reason such as
`push=false_open_pr=false`. Also record whether remotes were present with
`gc.build.publish_remote_status`.

Close this step only after the publish action or explicit no-op is recorded on
both the workflow root and the publish step.

## Gitea forge (this rig imports the `gitea` pack)

On this rig the forge is Gitea. Push with plain `git` over SSH, as above. Open
or reuse the pull request with the pack's script, never with `gh`, GitHub, or a
hand-written HTTP request:

```bash
python3 "$GITEA_PR" open-pr --head "$HEAD_BRANCH" --base "$BASE_BRANCH" \
  --title '<sanitized title>' --body-file "$BODY_FILE" [--label '<name>' ...]
```

Pass one `--label` for each label the final report or PR body names, such as
the release label on a ``Label: `release:minor` `` line, and none when it names
none. A `label_missing` or `label_failed` error means the PR exists but lacks
the label: still record it as published (the error JSON carries `pr_url` and
`pr_number`) and add `gc.build.publish_label_error=<code>` on the workflow
root.

`build-basic/publish.md` in this pack spells out how to locate `$GITEA_PR`
(through `gc formula show ... --json` `search_paths`), resolve `--base` from the
rig `default_branch`, keep the body file outside the worktree, and handle a
nonzero exit (`gc.outcome=fail`, `gc.failure_class=<error code>`,
`gc.build.publish_status=failed`). The token file is read only by the script;
with `open_pr` disabled it is never read.

When a PR is opened or reused, also record on the workflow root, with `<url>`
and `<number>` taken from the script's JSON `url` and `number`:

- `gc.build.pr_url=<url>` (the key GitHub run roots carry)
- `gc.build.pr_number=<number>` (the key GitHub run roots carry)
- `gc.build.publish_pr_url=<url>`
- `gc.build.publish_pr_number=<number>`
- `gc.build.publish_forge=gitea`

Before the push, when push is authorized, the publisher decides from the repo's
workflow files how it releases. Where they call `version-check` with its bullet
rule on, it adds or completes a `## Unreleased` bullet in the root
`CHANGELOG.md`, ending with the workflow root bead id, and commits it as
`changelog: <summary> (<id>)`. Where they call `release-label-check` or
`release-on-merge`, it leaves the file alone and puts a `## Changelog` block in
the PR description instead. Otherwise it does neither. It never edits `VERSION`
or creates a release section. `build-basic/publish.md` steps 2 and 5 have the
full rules.
