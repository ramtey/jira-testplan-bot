#!/usr/bin/env bash
set -euo pipefail

if [[ "${SKIP_PREPUSH:-}" == 1 ]]; then
    echo "Pre-push checks skipped (SKIP_PREPUSH=1)." >&2
    exit 0
fi

if [[ $# == 0 ]]; then
    revision=$(git rev-parse HEAD)
else
    # Git supplies the outgoing refs on stdin. Check the commit Git will push.
    revision=
    while read -r local_ref local_oid remote_ref _; do
        if [[ "$remote_ref" == refs/heads/main && "$local_ref" != '(delete)' ]]; then
            revision=$local_oid
        fi
    done
    [[ -n "$revision" ]] || exit 0
fi

checkout=$(git rev-parse --show-toplevel)
common_git_dir=$(git rev-parse --path-format=absolute --git-common-dir)
python="$checkout/.venv/bin/python"
if [[ ! -x "$python" ]]; then
    # Linked worktrees share the main checkout's Python dependencies.
    python="$(dirname "$common_git_dir")/.venv/bin/python"
fi
if [[ ! -x "$python" ]]; then
    echo 'Pre-push checks need a Python environment. Run uv sync --frozen in the main checkout.' >&2
    exit 1
fi

scratch=$(mktemp -d "${TMPDIR:-/tmp}/testplan-prepush.XXXXXX")
trap 'rm -rf "$scratch"' EXIT
mkdir "$scratch/checkout" "$scratch/home"
git archive "$revision" | tar -xf - -C "$scratch/checkout"
cd "$scratch/checkout"

echo "Pre-push checks for ${revision:0:12}"
# The qa-runner scripts run unattended under launchd; lint every one.
# CI pins the same version (.shellcheck-version): versions disagree on rules.
if command -v shellcheck >/dev/null; then
    want=$(cat .shellcheck-version)
    have=$(shellcheck --version | sed -n 's/^version: //p')
    if [[ "$have" != "$want" ]]; then
        echo "shellcheck $have is installed but CI runs $want (.shellcheck-version); install $want so the lint matches CI." >&2
        exit 1
    fi
    find agents -name '*.sh' -print0 | xargs -0 shellcheck -x -P SCRIPTDIR
else
    echo 'shellcheck is not installed (brew install shellcheck); the qa-runner scripts were not linted.' >&2
    exit 1
fi
# The snapshot excludes local .env and untracked fixtures. Keep any exported
# settings and user config out of the test processes as well.
env -i PATH="$PATH" HOME="$scratch/home" TZ=UTC "$python" -m pytest -q
env -i PATH="$PATH" HOME="$scratch/home" TZ=UTC npm --prefix frontend test
