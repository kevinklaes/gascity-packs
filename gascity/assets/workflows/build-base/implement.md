This is the `build-base` implement stage. Treat it as a virtual contract that concrete formulas may override.

Implement the decomposed work using the selected drain policy and implementation target {{implementation_target}}. Keep implementation work isolated from the launcher checkout, run focused tests as work progresses, and record the implementation summary path.

Run only the tests that cover the code you changed, once. In a repository
that holds several packs or projects, that is the changed one's own tests
plus any shared tests the change touches. Never run the repository's whole
test command, an end-to-end suite, or a suite that starts Docker or a
database on this machine when the repository's CI runs it on the pull
request: push, and CI's result on the pull request is the proof. Record as
proof command the focused command you ran and its result. In a repository
with no CI, run its suite once before the pull request and do not repeat it.

Close this step only after all assigned implementation work has either passed or has an explicit failure artifact.
