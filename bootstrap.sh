#!/usr/bin/env bash
set -euo pipefail

# Bay: install the `bay` command on this machine.
#
#   git clone https://github.com/AltanS/bay ~/.local/share/bay/framework
#   ~/.local/share/bay/framework/bootstrap.sh
#
# Or, from nothing, run this file with curl:
#
#   curl -fsSL https://raw.githubusercontent.com/AltanS/bay/main/bootstrap.sh | bash
#   curl -fsSL https://raw.githubusercontent.com/AltanS/bay/main/bootstrap.sh | bash -s -- --version v2.29.1
#   curl -fsSL https://raw.githubusercontent.com/AltanS/bay/main/bootstrap.sh | bash -s -- --edge
#
# What it does (it is safe to run again):
#   1. Clones Bay into $BAY_FRAMEWORK_DIR if it is not there yet, checking out
#      the latest v* release tag (or --version <tag>, or default branch with
#      --edge). An existing checkout is fetched and never reset unless
#      --version is explicitly given.
#   2. Syncs the locked production Python and Ansible dependencies (--no-dev --locked).
#   3. Installs pinned Galaxy roles and collections into vendor/.
#   4. Runs `uv tool install --editable` on the checkout, putting `bay` on PATH.
#
# Later, `bay self update` moves to a newer release. See docs/install.md.
#
# Options:
#   --version <tag>    Check out a specific release tag/ref (e.g. v2.29.1).
#   --edge             Stay on the default branch (main) instead of the latest tag.
#   -h, --help         Show usage and exit.
#
# Variables:
#   BAY_REPO           Where to clone from. Default: https://github.com/AltanS/bay.git
#   BAY_FRAMEWORK_DIR  Where the checkout lives. Default: ~/.local/share/bay/framework
#   BAY_VERSION        Same as --version <tag>.
#   BAY_EDGE           Set to 1 for --edge.

die()  { echo "Error: $*" >&2; exit 1; }
info() { echo "==> $*"; }

usage() {
    cat <<'EOF'
Usage: bootstrap.sh [--version <tag>] [--edge] [-h|--help]

Install the `bay` CLI and its Ansible dependencies into $BAY_FRAMEWORK_DIR.

Options:
  --version <tag>  Check out a specific release tag/ref (e.g. --version v2.29.1).
  --edge           Track the default branch (main) instead of the latest v* tag.
  -h, --help       Show this help message and exit.
EOF
}

BAY_REPO="${BAY_REPO:-https://github.com/AltanS/bay.git}"
BAY_FRAMEWORK_DIR="${BAY_FRAMEWORK_DIR:-${XDG_DATA_HOME:-$HOME/.local/share}/bay/framework}"
BAY_VERSION="${BAY_VERSION:-}"
BAY_EDGE="${BAY_EDGE:-0}"

while [ "$#" -gt 0 ]; do
    case "$1" in
        --version)
            [ "$#" -ge 2 ] || die "--version requires a tag argument (e.g. --version v2.29.1)"
            BAY_VERSION="$2"
            shift 2
            ;;
        --version=*)
            BAY_VERSION="${1#*=}"
            [ -n "$BAY_VERSION" ] || die "--version requires a non-empty tag argument"
            shift
            ;;
        --edge)
            BAY_EDGE=1
            shift
            ;;
        -h|--help)
            usage
            exit 0
            ;;
        *)
            die "Unknown option: $1 (see --help)"
            ;;
    esac
done

if [ -n "$BAY_VERSION" ] && [ "$BAY_EDGE" = "1" ]; then
    die "--version and --edge cannot be used together"
fi

command -v git >/dev/null 2>&1 || die "git not found"
command -v uv  >/dev/null 2>&1 || die "uv not found. Install it from https://docs.astral.sh/uv/getting-started/installation/"

# ── Checkout ─────────────────────────────────────────────────────────────

if [ -d "$BAY_FRAMEWORK_DIR/.git" ]; then
    info "Bay is already cloned at $BAY_FRAMEWORK_DIR, fetching tags"
    git -C "$BAY_FRAMEWORK_DIR" fetch --tags --prune --quiet
    if [ -n "$BAY_VERSION" ]; then
        if ! git -C "$BAY_FRAMEWORK_DIR" diff --quiet || ! git -C "$BAY_FRAMEWORK_DIR" diff --cached --quiet; then
            die "$BAY_FRAMEWORK_DIR has uncommitted changes; commit or stash before --version $BAY_VERSION"
        fi
        info "Checking out $BAY_VERSION"
        git -C "$BAY_FRAMEWORK_DIR" checkout --quiet "$BAY_VERSION" \
            || die "Ref '$BAY_VERSION' not found in $BAY_FRAMEWORK_DIR"
    fi
elif [ -e "$BAY_FRAMEWORK_DIR" ]; then
    die "$BAY_FRAMEWORK_DIR exists and is not a Bay checkout"
else
    info "Cloning Bay into $BAY_FRAMEWORK_DIR"
    mkdir -p "$(dirname "$BAY_FRAMEWORK_DIR")"
    git clone --quiet "$BAY_REPO" "$BAY_FRAMEWORK_DIR"
    if [ -n "$BAY_VERSION" ]; then
        info "Checking out $BAY_VERSION"
        git -C "$BAY_FRAMEWORK_DIR" checkout --quiet "$BAY_VERSION" \
            || die "Ref '$BAY_VERSION' not found in $BAY_REPO"
    elif [ "$BAY_EDGE" = "1" ]; then
        info "Staying on default branch (--edge)"
    else
        latest_tag="$(git -C "$BAY_FRAMEWORK_DIR" tag -l 'v*' --sort=-v:refname | head -n 1 || true)"
        if [ -n "$latest_tag" ]; then
            info "Checking out latest release $latest_tag"
            git -C "$BAY_FRAMEWORK_DIR" checkout --quiet "$latest_tag"
        else
            info "No release tags found; staying on default branch"
        fi
    fi
fi

# ── Dependencies ─────────────────────────────────────────────────────────

unset VIRTUAL_ENV 2>/dev/null || true

info "Installing Python and Ansible dependencies"
uv sync --project "$BAY_FRAMEWORK_DIR" --no-dev --locked

# --force on both, so a stale copy in ~/.ansible never hides a missing file in vendor/.
info "Installing Galaxy roles"
uv run --project "$BAY_FRAMEWORK_DIR" --no-dev --frozen ansible-galaxy install \
    -r "$BAY_FRAMEWORK_DIR/requirements.yml" -p "$BAY_FRAMEWORK_DIR/vendor/roles" --force

info "Installing Galaxy collections"
uv run --project "$BAY_FRAMEWORK_DIR" --no-dev --frozen ansible-galaxy collection install \
    -r "$BAY_FRAMEWORK_DIR/requirements.yml" -p "$BAY_FRAMEWORK_DIR/vendor/collections" --force

# ── The command ──────────────────────────────────────────────────────────

info "Installing the bay command"
uv tool install --editable --force "$BAY_FRAMEWORK_DIR"

echo ""
echo "  Bay is installed."
echo ""
echo "  If 'bay' is not found, run:  uv tool update-shell"
echo "  Next:                        bay fleet init <name> --scaffold"
echo ""
