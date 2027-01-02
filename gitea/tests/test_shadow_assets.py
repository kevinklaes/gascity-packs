"""The gitea pack's shadow prompts stay aligned with the gascity assets they shadow.

Shadowing works by relative path (REQ-002): gc picks the highest formula layer
that ships `assets/<rel>`. If gascity renames one of these files, the shadow
silently stops applying, so the paths are pinned against both packs here. The
metadata contract is pinned too (REQ-010, AC6): every `gc.*` key a gascity
asset asks for must appear in its shadow. The build-basic shadow is checked
against the union of build-basic and build-base, because build-basic's publish
step loads only that one file (plan amendment A1). The `gc.build.pr_url` and
`gc.build.pr_number` keys are pinned too, because run-finished notifiers read
them to find a run's PR.
"""

from __future__ import annotations

import os
from pathlib import Path
import re
import sys

import pytest

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover - CI runs 3.12
    tomllib = None


PACK_DIR = Path(__file__).resolve().parents[1]
REPO_ROOT = PACK_DIR.parent
GASCITY_ASSETS = REPO_ROOT / "gascity" / "assets"
GITEA_ASSETS = PACK_DIR / "assets"

SHADOWED = (
    "workflows/build-basic/publish.md",
    "workflows/build-base/publish.md",
    "workflows/publish/preflight.md",
    "workflows/publish/push.md",
    "workflows/publish/open-pr.md",
)

# `gc.build.publish_status`, `gc.outcome`, ... but not `gc.publisher` agent
# names or `gc.var.*`, which are read, not written.
METADATA_KEY = re.compile(r"\bgc\.[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)*")
NOT_WRITTEN = re.compile(r"^gc\.(var|publisher|run-operator)\b")

GITEA_ADDITIONS = ("gc.build.publish_pr_url", "gc.build.publish_pr_number", "gc.build.publish_forge")

# The PR keys GitHub run roots carry and run-finished notifiers read.
CANONICAL_PR_KEYS = ("gc.build.pr_url", "gc.build.pr_number")

PR_RECORDING_SHADOWS = (
    "workflows/build-basic/publish.md",
    "workflows/build-base/publish.md",
    "workflows/publish/open-pr.md",
)

NOOP_BLOCK = """\
gc bd update "$CLAIMED_BEAD_ID" \\
  --set-metadata 'gc.outcome=pass' \\
  --set-metadata 'gc.publish_outcome=noop' \\
  --set-metadata 'gc.publish_mode=disabled' \\
  --set-metadata 'gc.build_outcome=pass' \\
  --set-metadata 'gc.final_report=<final report path>' \\
  --set-metadata 'gc.artifact_root=<artifact root>'
gc bd close "$CLAIMED_BEAD_ID" --reason 'Publishing disabled; build-basic result approved.'
"""

FORBIDDEN = (
    (re.compile(r"\bgh\s+pr\b"), "gh pr"),
    (re.compile(r"\bgh\s+api\b"), "gh api"),
    (re.compile(r"\bcurl\b"), "curl"),
    (re.compile(r"^\s*(?:\$\s*)?gh\s", re.MULTILINE), "a bare gh command line"),
    (re.compile(r"\bwget\b"), "wget"),
)


def read(root: Path, rel: str) -> str:
    return root.joinpath(rel).read_text(encoding="utf-8")


def keys(text: str) -> set[str]:
    return {key for key in METADATA_KEY.findall(text) if not NOT_WRITTEN.match(key)}


def section(text: str, heading: str) -> str:
    """Return one `## ` section, from its heading up to the next `## ` heading."""
    start = text.index(f"\n## {heading}")
    end = text.find("\n## ", start + 1)
    return text[start : end if end != -1 else len(text)]


def flat(text: str) -> str:
    """Collapse whitespace, so a phrase matches however its paragraph is wrapped."""
    return " ".join(text.split())


@pytest.mark.parametrize("rel", SHADOWED)
def test_shadowed_path_exists_in_both_packs(rel: str) -> None:
    assert GASCITY_ASSETS.joinpath(rel).is_file(), (
        f"gascity no longer ships assets/{rel}; the gitea shadow of it no longer "
        "applies. Move the shadow to the new path."
    )
    assert GITEA_ASSETS.joinpath(rel).is_file(), f"gitea pack is missing its shadow of assets/{rel}"


def test_the_shadow_set_covers_every_gascity_publish_asset() -> None:
    publish_helper = {
        f"workflows/publish/{path.name}" for path in (GASCITY_ASSETS / "workflows" / "publish").glob("*.md")
    }
    assert publish_helper <= set(SHADOWED), f"unshadowed publish helper assets: {publish_helper - set(SHADOWED)}"


@pytest.mark.parametrize("rel", SHADOWED)
def test_shadow_names_every_key_its_gascity_asset_requires(rel: str) -> None:
    required = keys(read(GASCITY_ASSETS, rel))
    if rel == "workflows/build-basic/publish.md":
        required |= keys(read(GASCITY_ASSETS, "workflows/build-base/publish.md"))
        assert required, "the key regex found nothing in gascity's publish assets"
    missing = required - keys(read(GITEA_ASSETS, rel))
    assert not missing, f"gitea assets/{rel} drops gascity metadata keys: {sorted(missing)}"


@pytest.mark.parametrize("rel", PR_RECORDING_SHADOWS)
def test_pr_identity_keys_are_recorded(rel: str) -> None:
    text = read(GITEA_ASSETS, rel)
    for key in GITEA_ADDITIONS:
        assert key in text, f"{rel} does not record {key}"
    assert "gc.build.publish_forge=gitea" in text


@pytest.mark.parametrize("rel", PR_RECORDING_SHADOWS)
def test_canonical_pr_keys_are_recorded(rel: str) -> None:
    text = read(GITEA_ASSETS, rel)
    for key in CANONICAL_PR_KEYS:
        assert key in text, f"{rel} does not record {key}; run-finished notifiers read it"


def test_no_pr_paths_write_no_pr_keys() -> None:
    text = read(GITEA_ASSETS, "workflows/build-basic/publish.md")
    no_pr = {
        "preamble": text[: text.index("\n## Inputs")],
        "changelog": section(text, "2. Changelog"),
        "push only": section(text, "4. Stop here"),
        "failure": section(text, "7. Failure handling"),
    }
    for name, body in no_pr.items():
        for key in CANONICAL_PR_KEYS + GITEA_ADDITIONS:
            assert key not in body, f"the {name} path of build-basic/publish.md writes {key}"


def test_build_basic_pr_block_sets_published_push_pr() -> None:
    record = section(read(GITEA_ASSETS, "workflows/build-basic/publish.md"), "8. Record the result")
    for needle in (
        "gc.build.pr_url=",
        "gc.build.pr_number=",
        "created=false",
        "gc.build.publish_status=published",
        "gc.build.publish_action=push_pr",
        "none of the PR keys",
    ):
        assert needle in record, f"the record step lacks {needle!r}"


def test_build_basic_steps_are_numbered_in_order() -> None:
    text = read(GITEA_ASSETS, "workflows/build-basic/publish.md")
    numbers = [int(n) for n in re.findall(r"^## (\d+)\. ", text, flags=re.MULTILINE)]
    assert numbers == list(range(1, 9)), f"build-basic/publish.md steps are numbered {numbers}"
    # Cross-references must follow the numbering: 7 is failure handling, 8 is record.
    for reference in (
        "workflow root metadata from step 8",
        "A preflight failure is handled by step 7.",
        "If push is not authorized, skip to step 8",
    ):
        assert reference in text, f"build-basic/publish.md lacks the reference {reference!r}"
    assert "If push is not authorized, skip to step 8" in section(text, "2. Changelog")
    assert "If push is not authorized, skip to step 8" in section(text, "3. Push")
    open_pr = flat(section(text, "6. Open or reuse"))
    assert "Go on to step 8 with that URL" in open_pr
    assert "do not treat it as a step 7 failure" in open_pr


def test_build_basic_changelog_step_sits_between_preflight_and_push() -> None:
    text = read(GITEA_ASSETS, "workflows/build-basic/publish.md")
    preflight = text.index("\n## 1. Preflight")
    changelog = text.index("\n## 2. Changelog")
    push = text.index("\n## 3. Push")
    assert preflight < changelog < push, "the changelog step must run after preflight and before the push"
    step = section(text, "2. Changelog")
    for needle in (
        "push is authorized",
        "CHANGELOG.md",
        "## Unreleased",
        "## [Unreleased]",
        "...HEAD -- CHANGELOG.md",
        "git merge-base",
        "$HEAD_BRANCH",
        "git diff --quiet HEAD -- CHANGELOG.md",
        "VERSION",
        "X.Y.Z",
        "changelog: ",
        "(<workflow root bead id>)",
        "changelog_failed",
    ):
        assert needle in step, f"the changelog step lacks {needle!r}"
    assert "--no-verify" not in step.replace("never `--no-verify`", "")


def test_build_basic_changelog_step_states_the_style_detection() -> None:
    step = flat(section(read(GITEA_ASSETS, "workflows/build-basic/publish.md"), "2. Changelog"))
    for needle in (
        "`.github/workflows/`",
        "`.forgejo/workflows/`",
        "`.gitea/workflows/`",
        "`*.yml` and `*.yaml`",
        "`uses:`",
        "A commented-out line",
        "The first row that matches is the style",
        "`require-unreleased-bullet: false` doesn't count",
    ):
        assert needle in step, f"the style detection lacks {needle!r}"


def style_rows(step: str) -> list[list[str]]:
    """The cells of the numbered rows of step 2's style table, in file order."""
    return [
        [cell.strip() for cell in line.strip("|").split("|")]
        for line in step.splitlines()
        if re.match(r"\| \d+ \|", line)
    ]


def test_build_basic_release_label_style_wins_and_unknown_is_the_default() -> None:
    step = section(read(GITEA_ASSETS, "workflows/build-basic/publish.md"), "2. Changelog")
    rows = style_rows(step)
    assert [(row[0], row[2]) for row in rows] == [("1", "release-label"), ("2", "bullet"), ("3", "unknown")]
    label, bullet, unknown = rows
    assert "`release-label-check.yml` or `release-on-merge.yml`" in label[1]
    assert "even if they also call `version-check.yml`" in label[1]
    assert "Leave `CHANGELOG.md` alone" in label[3]
    assert "Step 5" in label[3] and "`## Changelog`" in label[3]
    assert bullet[1].startswith("`version-check.yml`")
    assert "`require-unreleased-bullet: false`" in bullet[1]
    assert "can't tell" in unknown[1]
    assert "Leave `CHANGELOG.md` alone and write no block" in unknown[3]
    words = flat(step)
    assert "An `## Unreleased` heading never decides the style" in words
    assert "When in doubt, don't touch `CHANGELOG.md`" in words
    assert "In release-label and unknown style this step ends here: no edit, no commit, no failure" in words


def test_build_basic_style_is_decided_before_any_changelog_check() -> None:
    step = section(read(GITEA_ASSETS, "workflows/build-basic/publish.md"), "2. Changelog")
    decision = step.index("**First decide how this repo releases**")
    bullet_only = step.index("**Bullet style only:**")
    assert decision < step.index("| 1 |") < step.index("| 3 |") < bullet_only
    for check in ("**Skip silently**", "git diff --quiet HEAD -- CHANGELOG.md", "git fetch origin", "git commit"):
        assert bullet_only < step.index(check), f"{check!r} must run in bullet style only, after the decision"


def test_build_basic_changelog_block_rules_live_in_step_5() -> None:
    text = read(GITEA_ASSETS, "workflows/build-basic/publish.md")
    body = flat(section(text, "5. Prepare the title and body"))
    for needle in (
        "In release-label style (step 2), the body must hold exactly one `## Changelog` section",
        "at least one `- ` bullet",
        "outside any HTML comment",
        "add no second one",
        "ends with ` (<workflow root bead id>)`",
        "`release:none`",
        "In bullet and unknown style, add no such section",
    ):
        assert needle in body, f"step 5 lacks {needle!r}"
    assert "exactly one `## Changelog`" not in flat(section(text, "2. Changelog"))


def test_build_base_agrees_on_the_release_styles() -> None:
    forge = flat(section(read(GITEA_ASSETS, "workflows/build-base/publish.md"), "Gitea forge"))
    for needle in (
        "`version-check`",
        "`release-label-check`",
        "`release-on-merge`",
        "`## Changelog`",
        "Otherwise it does neither",
        "steps 2 and 5",
    ):
        assert needle in forge, f"build-base/publish.md's Gitea forge section lacks {needle!r}"


def test_build_base_points_at_the_changelog_step() -> None:
    forge = section(read(GITEA_ASSETS, "workflows/build-base/publish.md"), "Gitea forge")
    for needle in ("CHANGELOG.md", "## Unreleased", "VERSION", "build-basic/publish.md"):
        assert needle in forge, f"build-base/publish.md's Gitea forge section lacks {needle!r}"


def test_build_basic_shadow_keeps_the_noop_contract() -> None:
    gascity = read(GASCITY_ASSETS, "workflows/build-basic/publish.md")
    gitea = read(GITEA_ASSETS, "workflows/build-basic/publish.md")
    assert NOOP_BLOCK in gascity, "gascity's noop block changed; update NOOP_BLOCK and the shadow together"
    assert NOOP_BLOCK in gitea
    assert "Never set\n`gc.outcome=noop`" in gitea or "Never set `gc.outcome=noop`" in gitea
    assert "Close only after the push, PR creation, or no-op publish result is recorded." in gitea


def test_build_basic_shadow_is_self_sufficient() -> None:
    """A1: build-basic's publish step sees only this file."""
    text = read(GITEA_ASSETS, "workflows/build-basic/publish.md")
    for needle in (
        "test -s",  # token existence only
        "parse-origin",
        "--force-with-lease",
        "open-pr",
        "--base",
        "gc rig list --json",  # A2: rig default_branch
        "mktemp",  # A4: body outside the worktree
        'rm -f "$BODY_FILE"',
        "gc.failure_class=",
        "token_missing",
        "search_paths",  # the script locator
    ):
        assert needle in text, f"build-basic shadow lacks {needle!r}"
    # open_pr=false must stop before the token is read (REQ-011).
    stop = text.index("Stop here when open-PR is not authorized")
    assert stop < text.index("python3 \"$GITEA_PR\" open-pr")
    assert "never read" in text[stop : stop + 400]


@pytest.mark.parametrize("rel", ["workflows/publish/preflight.md", "workflows/publish/push.md", "workflows/publish/open-pr.md"])
def test_publish_helper_shadows_keep_gascity_text_and_templating(rel: str) -> None:
    gascity = read(GASCITY_ASSETS, rel)
    gitea = read(GITEA_ASSETS, rel)
    assert gitea.startswith(gascity), f"{rel} must start with gascity's text verbatim"
    for var in re.findall(r"\{\{\s*\w+\s*\}\}", gascity):
        assert var in gitea


def test_build_base_shadow_keeps_gascity_text() -> None:
    rel = "workflows/build-base/publish.md"
    assert read(GITEA_ASSETS, rel).startswith(read(GASCITY_ASSETS, rel))


@pytest.mark.parametrize("rel", SHADOWED)
def test_shadow_never_reaches_for_github_or_raw_http(rel: str) -> None:
    text = read(GITEA_ASSETS, rel)
    for pattern, label in FORBIDDEN:
        match = pattern.search(text)
        assert match is None, f"{rel} contains {label}: {match.group(0)!r}"


@pytest.mark.parametrize("rel", SHADOWED)
def test_shadow_never_prints_the_token(rel: str) -> None:
    text = read(GITEA_ASSETS, rel)
    assert not re.search(r"\bcat\s+[^\n`]*token", text), f"{rel} cats the token file"
    assert "--token " not in text
    assert not re.search(r"(?<![A-Z_])GITEA_TOKEN(?![A-Z_])", text), f"{rel} names a token env var"


def test_formulas_layer_exists_with_no_formula() -> None:
    formulas = PACK_DIR / "formulas"
    assert formulas.is_dir(), "gc adds a formula layer only for a pack with a formulas/ dir"
    assert list(formulas.glob("*.formula.toml")) == []
    assert formulas.joinpath(".gitkeep").is_file()


@pytest.mark.skipif(tomllib is None, reason="tomllib needs Python 3.11")
def test_pack_manifest_is_schema_2_with_no_agents_or_services() -> None:
    manifest = tomllib.loads(PACK_DIR.joinpath("pack.toml").read_text(encoding="utf-8"))
    assert manifest["pack"]["name"] == "gitea"
    assert manifest["pack"]["schema"] == 2
    assert set(manifest) == {"pack"}, f"pack.toml declares more than [pack]: {sorted(manifest)}"
    assert not (PACK_DIR / "agents").exists(), "agents would collide with gascity's gc.* agents"


@pytest.mark.skipif(tomllib is None, reason="tomllib needs Python 3.11")
def test_every_command_points_at_an_executable_wrapper() -> None:
    commands = sorted((PACK_DIR / "commands").glob("*/command.toml"))
    assert {path.parent.name for path in commands} == {"open-pr", "parse-origin"}
    for command in commands:
        spec = tomllib.loads(command.read_text(encoding="utf-8"))
        assert spec.get("description")
        wrapper = (command.parent / spec["run"]).resolve()
        assert wrapper.is_file(), f"{command} runs missing {spec['run']}"
        assert os.access(wrapper, os.X_OK), f"{wrapper} is not executable"
        assert command.parent.joinpath("help.md").is_file()
        text = wrapper.read_text(encoding="utf-8")
        assert 'GC_PACK_DIR' in text and "assets/scripts/gitea_pr.py" in text
        assert f"gitea_pr.py\" {command.parent.name}" in text


@pytest.mark.parametrize("rel", PR_RECORDING_SHADOWS)
def test_release_labels_are_passed_and_label_errors_stay_published(rel: str) -> None:
    text = read(GITEA_ASSETS, rel)
    for needle in ("--label", "Label: `release:minor`", "label_missing", "gc.build.publish_label_error="):
        assert needle in text, f"{rel} lacks {needle!r}"


def test_build_basic_label_errors_are_not_step_7_failures() -> None:
    text = read(GITEA_ASSETS, "workflows/build-basic/publish.md")
    assert "never guess" in section(text, "5. Prepare the title and body")
    step6 = section(text, "6. Open or reuse the pull request")
    assert "no `--label` when step 5" in step6
    assert "still\ncounts as published" in step6 or "still counts as published" in step6
    assert "label errors in step 6" in flat(section(text, "7. Failure handling"))


# The prompts that open the pull request themselves. Each shell call is a new
# shell, so a body file made in one call is lost in the next.
OPEN_PR_PROMPTS = ("workflows/build-basic/publish.md", "workflows/publish/open-pr.md")


def body_file_block(text: str) -> str:
    """The one fenced block that names `BODY_FILE`."""
    blocks = [block for block in re.findall(r"^```[a-z]*\n(.*?)^```$", text, re.MULTILINE | re.DOTALL) if "BODY_FILE" in block]
    assert len(blocks) == 1, f"{len(blocks)} code blocks name BODY_FILE; one block must make, use and remove the file"
    return blocks[0]


@pytest.mark.parametrize("rel", OPEN_PR_PROMPTS)
def test_one_block_makes_uses_and_removes_the_body_file(rel: str) -> None:
    block = body_file_block(read(GITEA_ASSETS, rel))
    steps = (
        "BODY_FILE=$(mktemp ",
        "cat > \"$BODY_FILE\" <<'GITEA_PR_BODY_END'\n",
        "\nGITEA_PR_BODY_END\n",
        'python3 "$GITEA_PR" open-pr',
        '--body-file "$BODY_FILE"',
        "STATUS=$?",
        'rm -f "$BODY_FILE"',
        'test "$STATUS" -eq 0',
    )
    places = [block.find(step) for step in steps]
    assert -1 not in places, f"{rel} lacks {steps[places.index(-1)]!r}"
    assert places == sorted(places), f"{rel} has the steps of the body file out of order"


@pytest.mark.parametrize("rel", OPEN_PR_PROMPTS)
def test_the_label_line_can_be_left_out(rel: str) -> None:
    """A backslash left at the end would pass the next line to the script as an argument."""
    lines = body_file_block(read(GITEA_ASSETS, rel)).splitlines()
    last = lines.index('  --body-file "$BODY_FILE"')
    assert lines[last + 1] == "STATUS=$?"
    label = next(i for i, line in enumerate(lines) if line.startswith("  --label "))
    assert label < last and lines[label].endswith(" \\") and lines[label - 1].endswith(" \\")


@pytest.mark.parametrize("rel", OPEN_PR_PROMPTS)
def test_an_empty_body_is_retried_exactly_once(rel: str) -> None:
    text = flat(read(GITEA_ASSETS, rel))
    for needle in ("one shell call", "`body_empty`", "exactly once", "gc.failure_class=body_empty", "`body_set"):
        assert needle in text, f"{rel} lacks {needle!r}"


def test_build_basic_failure_step_names_the_body_retry() -> None:
    step = flat(section(read(GITEA_ASSETS, "workflows/build-basic/publish.md"), "7. Failure handling"))
    assert "`body_empty` retry there" in step


# build-basic's CI gate prompts are not shadowed: all forge logic lives in
# gascity's ci_gate.py (which calls this pack's gitea_pr.py). If someone adds a
# gh or HTTP command to them, a gitea rig would reach for GitHub, so they must
# stay forge-neutral or gain a shadow here.
CI_PROMPTS = ("workflows/build-basic/ci-gate.md", "workflows/build-basic/ci-merge.md")


@pytest.mark.parametrize("rel", CI_PROMPTS)
def test_ci_prompts_are_forge_neutral(rel: str) -> None:
    text = read(GASCITY_ASSETS, rel)
    for pattern, label in FORBIDDEN:
        match = pattern.search(text)
        assert match is None, f"gascity assets/{rel} contains {label}: {match.group(0)!r}; shadow it in the gitea pack"
    assert not GITEA_ASSETS.joinpath(rel).exists(), f"{rel} is forge-neutral and needs no gitea shadow"


def test_build_basic_shadow_records_the_ci_gate_keys() -> None:
    text = read(GITEA_ASSETS, "workflows/build-basic/publish.md")
    step8 = section(text, "8. Record the result")
    for key in (
        "gc.build.pr_head_branch=",
        "gc.build.pr_head_worktree=",
        "gc.build.publish_api_base=",
        "gc.build.publish_owner=",
        "gc.build.publish_repo=",
    ):
        assert key in step8, f"step 8 lacks {key!r}"
    for name, body in {
        "disabled": text[: text.index("\n## Inputs")],
        "push only": section(text, "4. Stop here"),
        "failure": section(text, "7. Failure handling"),
    }.items():
        assert "gc.build.merge_status=skipped:no_pr" in body, f"the {name} path does not record skipped:no_pr"
