# No workflows run on Forgejo

Forgejo uses only one workflow directory per commit, and `.forgejo/workflows` comes before
`.github/workflows`. This directory has no workflow in it, so our Forgejo server runs nothing
for this repository: no pull request, no push and no schedule. Keep this file, or the runs
come back.

The tests run on GitHub, from `.github/workflows/ci.yml`, for `main` and for branches named
`forgejo/**`.
