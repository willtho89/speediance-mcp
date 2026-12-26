#!/usr/bin/env bash
set -euo pipefail

# Called only by the explicit release workflow; take raw inputs through environment variables.
: "${RELEASE_TAG:?missing release tag}" "${REVIEWED_COMMIT:?missing reviewed SHA}" "${GITHUB_SHA:?missing checkout SHA}"
if [[ ! "$RELEASE_TAG" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ || ! "$REVIEWED_COMMIT" =~ ^[0-9a-f]{40}$ ]]; then
    printf '%s\n' 'Supply a vX.Y.Z tag and a full lowercase Git SHA.' >&2
    exit 1
fi
version=$(git show "refs/tags/${RELEASE_TAG}:pyproject.toml" \
    | python3 -c 'import sys, tomllib; print(tomllib.load(sys.stdin.buffer)["project"]["version"])')
if [[ "$RELEASE_TAG" != "v$version" ]]; then
    printf '%s\n' 'Release tag must match the package version.' >&2
    exit 1
fi
tag_commit=$(git rev-parse --verify "refs/tags/${RELEASE_TAG}^{commit}")
if [[ "$tag_commit" != "$REVIEWED_COMMIT" ]] || ! git merge-base --is-ancestor "$REVIEWED_COMMIT" "$GITHUB_SHA"; then
    printf '%s\n' 'The release tag must point at the reviewed commit, and that commit must be within the checked-out default-branch history.' >&2
    exit 1
fi
