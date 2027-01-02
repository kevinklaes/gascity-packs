Find the open Gitea pull request for a pushed branch, or create it.

A description is required. A pull request that is already open with an empty
description gets this one; a description that has text is never changed.

The token is read only from a file, never from a flag or an environment
variable, and is sent only in the Authorization header. Redirects are refused.

Example:
  gc gitea open-pr \
    --head feature/x \
    --base main \
    --title "feat: add widget" \
    --body-file "$BODY_FILE"

Flags:
  --head <branch>       head branch (default: the current branch)
  --base <branch>       base branch; pass the rig default_branch
                        (fallback: refs/remotes/origin/HEAD)
  --title <text>        PR title; whitespace collapsed, capped at 255 chars
  --body-file <path>    file holding the PR description; required, and must not
                        be blank (keep it outside the worktree)
  --label <name>        existing repo label to add to the PR, by name
                        (repeatable); added to a created or reused PR
  --base-url <url>      Gitea web base (default: $GC_GITEA_BASE_URL, else
                        derived from an http(s) origin; required for SSH origins)
  --token-file <path>   token file (default: $GC_GITEA_TOKEN_FILE, else
                        ~/.config/gitea/gc-bot.token)
  --origin <url>        origin URL (default: git remote get-url origin)
  --cwd <dir>           git checkout to inspect (default: current directory)

Output: one JSON object on stdout with url, number, state, created, body_set,
labels, head, base, api_base, owner, repo and forge="gitea". body_set is true
when a reused PR had an empty description and this call filled it in, otherwise
false. On failure: exit 2 and {"error": "<code>", "message": "..."} on stderr.
Codes: token_missing, token_empty, token_unreadable, origin_missing,
origin_unsupported, base_url_invalid, base_unresolved, head_unresolved,
head_is_base, title_empty, body_empty, body_unreadable, label_empty,
api_error, http_<status>, internal_error. body_empty: --body-file is missing
or an empty path, or its file is empty or blank; no request was made.
label_missing and label_failed come after the PR exists; their error line also
carries pr_url, pr_number and created. So does an api_error or http_<status>
from filling in an empty description; run open-pr again to retry that.
