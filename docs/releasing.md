# Maintainer release checks

Normal pushes and pull requests run the Python matrix and build and smoke an AMD64 container without
publishing anything. The container smoke uses an isolated volume and no network: it exercises MCP
stdio, seeds synthetic credentials, checks persistence and confirms the HTTP OAuth gate locally.

Do not enable image publishing until the destination repository, workflow permissions and release
path have been approved. A maintainer must configure the `ghcr-release` GitHub Actions environment
with required reviewers and restrict deployment to the default branch. The repository variable
`GHCR_RELEASE_ENABLED` should remain unset until those controls are in place. Where organization
policy allows it, prevent the workflow initiator from approving their own deployment.

After an independent review of the exact candidate SHA and a clean CI run, an authorized maintainer
can create the matching `vX.Y.Z` Git tag and manually dispatch **Publish GHCR image** on the default
branch with the tag and reviewed full SHA. There is no tag-triggered publish. The gate checks the
checkout and version, reruns CI at that commit, and builds and smokes the exact local image before
pushing it. Only the publisher job can write packages. It pushes a version tag, not `latest`.
Treat published version tags as immutable; if that tag already exists in GHCR, stop rather than
reusing it.

For an approved published version, set `SPEEDIANCE_IMAGE=ghcr.io/OWNER/REPOSITORY:VERSION` and run
`docker compose pull` instead of building from source. Use the same image reference and Compose
project name for subsequent commands, and pin the published digest where immutable deployment
references are required. The initial workflow publishes `linux/amd64` only; build from source on
other architectures and verify the image before deployment. No workflow enables GitHub releases,
registry access or Dependabot settings automatically.
