#!/usr/bin/env bash
# Build the firmware: upstream's latest full release + patches/*.patch, then
# ./local_build.sh for each target with site.toml's settings (scripts/site.py). Writes everything to $OUT_DIR and a
# build.env with the identifiers publish-release.py and the workflow need.
#
# Usage: scripts/ci-build.sh [--check-only]
#   --check-only  apply the patches and write build.env, but don't build
#
# Environment (all optional):
#   UPSTREAM_URL   default: site.toml's upstream
#   UPSTREAM_REF   default latest-release: the newest GitHub release of the
#                  upstream repo that isn't a pre-release or draft. Or a
#                  branch, tag or commit (keymindCascade = the branch tip,
#                  pre-release commits included).
#   TARGETS        space-separated PlatformIO envs (default: site.toml's targets)
#   WORK_DIR       default ./work      OUT_DIR  default ./out
set -euo pipefail

here=$(cd "$(dirname "$0")/.." && pwd)
site="python3 $here/scripts/site.py"
$site check
UPSTREAM_URL=${UPSTREAM_URL:-$($site upstream)}
UPSTREAM_URL=${UPSTREAM_URL:-https://github.com/mikecarper/MeshCore.git}
UPSTREAM_REF=${UPSTREAM_REF:-latest-release}
TARGETS=${TARGETS:-$($site targets)}
WORK_DIR=${WORK_DIR:-$here/work}
OUT_DIR=${OUT_DIR:-$here/out}
check_only=0
[ "${1:-}" = "--check-only" ] && check_only=1

src=$WORK_DIR/MeshCore
rm -rf "$src" "$OUT_DIR"
mkdir -p "$WORK_DIR" "$OUT_DIR"

# Blobless clone keeps history and tags (local_build.sh needs both) without
# downloading every historical file.
git clone --quiet --filter=blob:none --no-checkout "$UPSTREAM_URL" "$src"
upstream_tag=
fetch_ref=$UPSTREAM_REF
if [ "$UPSTREAM_REF" = latest-release ]; then
  # GitHub's releases/latest skips pre-releases and drafts.
  repo_path=${UPSTREAM_URL#https://github.com/}
  repo_path=${repo_path%.git}
  # On GitHub runners the shared IPs exhaust the anonymous rate limit, so send the
  # workflow token there; never another forge's token.
  auth=()
  if [ "${RELEASE_FORGE:-}" = github ] && [ -n "${GITHUB_TOKEN:-}" ]; then
    auth=(-H "Authorization: Bearer $GITHUB_TOKEN")
  fi
  upstream_tag=$(curl -fsSL --max-time 30 "${auth[@]}" "https://api.github.com/repos/$repo_path/releases/latest" \
    | python3 -c 'import json, sys; print(json.load(sys.stdin)["tag_name"])')
  fetch_ref=refs/tags/$upstream_tag
  echo "latest upstream release: $upstream_tag"
fi
git -C "$src" fetch --quiet --tags origin "$fetch_ref"
upstream_commit=$(git -C "$src" rev-parse "FETCH_HEAD^{commit}")
git -C "$src" checkout --quiet --detach "$upstream_commit"

# Fixed committer identity and dates make the patched commit ids depend only
# on the upstream commit and the patch contents, so the same inputs always
# produce the same source commit (and the same release tag).
export GIT_COMMITTER_NAME="Hazelwood CI" GIT_COMMITTER_EMAIL="ci@hazelwood.invalid"
git -C "$src" am --quiet --committer-date-is-author-date "$here"/patches/*.patch
source_commit=$(git -C "$src" rev-parse HEAD)

# Fingerprint of everything that can change the binaries: the patched source
# tree minus files no build reads, plus the targets, site.toml and this script. Upstream
# commits that touch only docs, tests or CI keep it, and the workflow then
# skips the build (publish-release.py --unchanged). The version label can't be
# compared instead: -<label>.U counts every upstream commit, so it changes anyway.
# publish-release.py uses the same pattern to sort the release notes' changes.
noncode_re='(.*\.md|(docs|test|\.github|\.cursor|\.devcontainer|\.meshlog-review)(/.*)?)'
code_fingerprint=$(
  {
    # ls-tree takes no exclude pathspecs; lines are "<mode> <type> <id>\t<path>".
    git -C "$src" ls-tree -r "$source_commit" | grep -vE $'\t'"$noncode_re\$"
    echo "TARGETS=$TARGETS"
    for target in $TARGETS; do $site env "$target"; done
    cat "$here/scripts/ci-build.sh"
  } | sha256sum | cut -c1-16
)

{
  echo "UPSTREAM_URL=$UPSTREAM_URL"
  echo "UPSTREAM_TAG=$upstream_tag"
  echo "UPSTREAM_COMMIT=$upstream_commit"
  echo "SOURCE_COMMIT=$source_commit"
  echo "CODE_FINGERPRINT=$code_fingerprint"
  echo "RELEASE_TAG=build-${source_commit:0:8}"
  echo "TARGETS=$TARGETS"
  echo "SOURCE_DIR=$src"
  echo "NONCODE_RE=$noncode_re"
} > "$OUT_DIR/build.env"
cat "$OUT_DIR/build.env"
[ "$check_only" -eq 1 ] && exit 0

# local_build.sh counts -<label>.U.L against this ref; the clone has no upstream remote.
export LOCAL_FW_UPSTREAM_REF=$upstream_commit
for target in $TARGETS; do
  echo "::group::build $target"
  (
    eval "$($site env "$target")"
    OUTPUT_DIR="$OUT_DIR/$target" "$src/local_build.sh" build-firmware "$target"
  ) 2>&1 | tee "$OUT_DIR/$target.log"
  echo "::endgroup::"
done

version=$(sed -n 's/^Local firmware version: \([^ ]*\).*/\1/p' "$OUT_DIR"/*.log | head -n 1)
echo "FIRMWARE_VERSION=$version" >> "$OUT_DIR/build.env"
