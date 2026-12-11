#!/usr/bin/env bash
set -euo pipefail

# Bay framework release script
# Usage: make release VERSION=0.38.1

VERSION="${1:-}"

# --- Validation ---

if [[ -z "$VERSION" ]]; then
  echo "error: VERSION is required"
  echo "usage: make release VERSION=0.38.1"
  exit 1
fi

# Strip leading 'v' if provided, normalize to bare version
VERSION="${VERSION#v}"

# Validate semver format
if ! [[ "$VERSION" =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]; then
  echo "error: VERSION must be semver (e.g. 0.38.1), got: $VERSION"
  exit 1
fi

TAG="v${VERSION}"

# Must be on main branch
BRANCH=$(git rev-parse --abbrev-ref HEAD)
if [[ "$BRANCH" != "main" ]]; then
  echo "error: must be on main branch (currently on '$BRANCH')"
  exit 1
fi

# Working tree must be clean (except version.yml which we'll modify)
if ! git diff --quiet || ! git diff --cached --quiet; then
  echo "error: working tree is dirty — commit or stash changes first"
  exit 1
fi

# Ensure local main is not behind origin/main (and fetch remote tags before checking TAG)
echo "Fetching origin..."
git fetch origin --tags --quiet
if git rev-parse --verify origin/main >/dev/null 2>&1; then
  BEHIND=$(git rev-list --count HEAD..origin/main)
  if [[ "$BEHIND" -gt 0 ]]; then
    echo "error: local main is ${BEHIND} commit(s) behind origin/main — pull or rebase before releasing"
    exit 1
  fi
fi

# Tag must not already exist
if git rev-parse "$TAG" >/dev/null 2>&1; then
  echo "error: tag $TAG already exists"
  exit 1
fi

# The changelog is how consumers find out what a framework bump changed. A
# release without an entry is invisible to them, so refuse to tag one.
if ! grep -qE "^##[[:space:]]*\[${VERSION//./\\.}\]" CHANGELOG.md; then
  echo "error: CHANGELOG.md has no entry for ${VERSION}"
  echo ""
  echo "Add a section before releasing, then commit it:"
  echo ""
  echo "    ## [${VERSION}] — $(date -u +%Y-%m-%d)"
  echo ""
  echo "    ### Added / Changed / Fixed"
  echo "    - ..."
  echo ""
  echo "Include an 'Upgrade notes' subsection for anything a consumer must do"
  echo "by hand (a provision run, a renamed variable, a manual migration)."
  exit 1
fi

# --- Pre-release gates ---
#
# Nine consecutive releases (v1.1.0 through v1.4.1) were tagged and pushed
# while the `leak-scan` CI job was red on main. Each one shipped a real
# production hostname and IP. The guard was working the whole time; nothing
# stopped a release from ignoring it, because this script never looked.
#
# So it looks now. These run locally and block the tag. Set
# BAY_RELEASE_SKIP_CHECKS=1 to override, which should mean "I have already
# run them", not "they are inconvenient".

if [[ "${BAY_RELEASE_SKIP_CHECKS:-0}" == "1" ]]; then
  echo "warning: pre-release checks skipped (BAY_RELEASE_SKIP_CHECKS=1)"
else
  echo "Running pre-release checks..."

  echo "  → identity leak scan"
  if ! bash scripts/leak-scan.sh; then
    echo ""
    echo "error: leak-scan failed — refusing to tag a release that leaks identity"
    echo "This is the check that nine releases shipped past. Fix it, don't skip it."
    exit 1
  fi

  TMP_LOG=$(mktemp)
  trap 'rm -f "$TMP_LOG"' EXIT

  echo "  → lint"
  if ! make lint >"$TMP_LOG" 2>&1; then
    cat "$TMP_LOG" >&2
    echo "error: 'make lint' failed — see findings above" >&2
    exit 1
  fi

  echo "  → tests"
  if ! make test >"$TMP_LOG" 2>&1; then
    tail -n 100 "$TMP_LOG" >&2
    echo "error: 'make test' failed — showing last 100 lines above" >&2
    exit 1
  fi

  # If HEAD is already on the remote, ask GitHub what it thought of it. This
  # catches anything CI checks that the local targets do not. Absent gh, or an
  # unpushed HEAD, this is a warning: the local gates above are the real floor.
  if command -v gh >/dev/null 2>&1; then
    HEAD_SHA=$(git rev-parse HEAD)
    CI_STATUS=$(gh run list --commit "$HEAD_SHA" --limit 1 --json conclusion \
                  --jq '.[0].conclusion // empty' 2>/dev/null || true)
    case "$CI_STATUS" in
      failure|cancelled|timed_out)
        echo "error: CI concluded '$CI_STATUS' for $HEAD_SHA"
        echo "Inspect with: gh run list --commit $HEAD_SHA"
        exit 1
        ;;
      success)
        echo "  → CI green for $HEAD_SHA"
        ;;
      *)
        echo "  → CI status unknown for $HEAD_SHA (not pushed yet, or still running)"
        ;;
    esac
  fi

  echo "Pre-release checks passed."
  echo ""
fi

# --- Release ---

echo "Releasing $TAG..."

# Bump version.yml and pyproject.toml in lockstep using portable Python
# (avoids GNU-only `sed -i` / `0,/pat/` syntax that fails on macOS/BSD).
# tests/test_pyproject_metadata.py fails the build if these drift, and uv.lock
# records the package version too — a stale lock breaks CI's `uv sync --locked`.
if ! python3 - "$VERSION" <<'PY'
import re
import sys
from pathlib import Path

version = sys.argv[1]

ver_path = Path("version.yml")
ver_text = ver_path.read_text()
new_ver, n = re.subn(
    r"^bay_version: .*",
    f'bay_version: "{version}"',
    ver_text,
    count=1,
    flags=re.MULTILINE,
)
if n != 1:
    sys.exit("error: failed to update version.yml")
ver_path.write_text(new_ver)

py_path = Path("pyproject.toml")
py_text = py_path.read_text()
new_py, n = re.subn(
    r"^version = .*",
    f'version = "{version}"',
    py_text,
    count=1,
    flags=re.MULTILINE,
)
if n != 1:
    sys.exit("error: failed to update pyproject.toml")
py_path.write_text(new_py)
PY
then
  git checkout version.yml pyproject.toml
  exit 1
fi

if ! uv lock --no-upgrade; then
  echo "error: uv lock --no-upgrade failed"
  git checkout version.yml pyproject.toml uv.lock
  exit 1
fi

# Commit + tag + push
git add version.yml pyproject.toml uv.lock
git commit -m "chore: release ${TAG}"
git tag "$TAG"
git push origin main --tags

# A GitHub Release per tag, with the changelog section as its notes and pinned
# bay.toml / bay.fleet.toml JSON Schemas attached as release assets. The tag
# is already pushed, so a failure here only warns: rerun the printed command.
SCHEMA_ASSETS=(
  "src/bay_cli/schemas/bay_toml.schema.json#bay_toml.schema.json"
  "src/bay_cli/schemas/bay_fleet.schema.json#bay_fleet.schema.json"
)
NOTES_CMD="gh release create $TAG --title $TAG --verify-tag --notes-file <(bash scripts/release-notes.sh $VERSION) ${SCHEMA_ASSETS[*]}"
if ! command -v gh >/dev/null 2>&1; then
  echo "warning: gh not found, no GitHub Release made. Run: $NOTES_CMD"
elif ! gh release create "$TAG" --title "$TAG" --verify-tag \
       --notes-file <(bash scripts/release-notes.sh "$VERSION") \
       "${SCHEMA_ASSETS[@]}"; then
  echo "warning: GitHub Release for $TAG failed. Run: $NOTES_CMD"
fi

echo ""
echo "Released $TAG"
