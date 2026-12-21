#!/usr/bin/env bash
set -euo pipefail

# Called only by the explicit release workflow; take raw inputs through environment variables.
: "${RELEASE_TAG:?missing release tag}" "${REVIEWED_COMMIT:?missing reviewed SHA}" "${GITHUB_SHA:?missing checkout SHA}"
if [[ ! "$RELEASE_TAG" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ || ! "$REVIEWED_COMMIT" =~ ^[0-9a-f]{40}$ ]]; then
    printf '%s\n' 'Supply a vX.Y.Z tag and a full lowercase Git SHA.' >&2
    exit 1
fi
version=$(python3 -c 'import tomllib; print(tomllib.load(open("pyproject.toml", "rb"))["project"]["version"])')
if [[ "$RELEASE_TAG" != "v$version" ]]; then
    printf '%s\n' 'Release tag must match the package version.' >&2
    exit 1
fi
if [[ "$REVIEWED_COMMIT" != "$GITHUB_SHA" \
      || $(git rev-parse HEAD) != "$REVIEWED_COMMIT" \
      || $(git rev-parse --verify "refs/tags/${RELEASE_TAG}^{commit}") != "$REVIEWED_COMMIT" ]]; then
    printf '%s\n' 'Reviewed SHA, workflow checkout, and existing release tag must agree.' >&2
    exit 1
fi
