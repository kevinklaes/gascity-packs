This is the `build-from-convoy-base` separate-session implementation drain.

Implement the work in the implementation convoy recorded as `gc.input_convoy_id`.
Use drain policy `separate`, route each item to {{implementation_target}}, and
preserve per-item traceability back to `{{requirements_path}}`,
`{{plan_path}}`, and `{{decomposition_path}}`.

Do not modify requirements, plan, plan-review, or decomposition artifacts from
this step. Keep implementation work isolated from the launcher checkout, run
focused tests as work progresses, and record item evidence so the inherited
review suffix can map changes back to the approved artifacts.

Run only the tests that cover the code you changed, once. In a repository
that holds several packs or projects, that is the changed one's own tests
plus any shared tests the change touches. Never run the repository's whole
test command, an end-to-end suite, or a suite that starts Docker or a
database on this machine when the repository's CI runs it on the pull
request: push, and CI's result on the pull request is the proof. Record as
proof command the focused command you ran and its result. In a repository
with no CI, run its suite once before the pull request and do not repeat it.

Close this step only after every drained implementation item has either passed
with evidence or has an explicit failure artifact.
