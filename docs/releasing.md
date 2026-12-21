# Maintainer release checks

Normal pushes and pull requests run the required Linux and Windows matrix (Python 3.10–3.14),
check the wheel and sdist, and build and smoke AMD64 and ARM64 containers on native runners
without publishing anything. The container smoke uses an isolated volume and no network: it exercises
MCP stdio, seeds synthetic credentials, checks persistence and confirms the HTTP OAuth gate locally.

The separate Apple Silicon workflow runs the same Python matrix and stdio smoke on `macos-latest`
for pull requests and pushes to `main`. It is not called by the release workflow and should not be
configured as a required check. Report runner delays or cancellations separately from test results.
Do not wait for unavailable macOS runners, but do not merge or publish with a confirmed, unresolved
macOS test failure.

Do not enable image publishing until the destination repository, workflow permissions and release
path have been approved. A maintainer must configure the `ghcr-release` GitHub Actions environment
with required reviewers and restrict deployment to the default branch. The repository variable
`GHCR_RELEASE_ENABLED` should remain unset until those controls are in place. Where organization
policy allows it, prevent the workflow initiator from approving their own deployment.

After an independent review of the exact candidate SHA and a clean CI run, an authorized maintainer
can tag the verified merge, build and test both distributions, then publish the matching stable
GitHub Release with exactly the wheel and sdist. Re-download and check both asset hashes and
installability. Manually dispatch **Publish GHCR image** on the default branch with that already
published tag and its full SHA. There is no tag-triggered publish. The gate checks the
checkout and version, reruns CI at that commit, and builds and smokes the exact local image before
pushing it. Only the publisher job can write packages. It pushes a version tag, not `latest`.
Treat published version tags as immutable; if that tag already exists in GHCR, stop rather than
reusing it.

The publisher retains the exact smoked image, its compressed-archive SHA-256 and its local image
ID as a separate Actions artifact for 30 days. To check a downloaded artifact, run
`sha256sum -c speediance-image.sha256`, then `docker load -i speediance-image.tar.gz` and compare
`docker image inspect --format '{{.Id}}' IMAGE` with `speediance-image.id`. This does not grant
registry access or change package visibility; compare the registry digest independently.

For an approved published version, set `SPEEDIANCE_IMAGE=ghcr.io/OWNER/REPOSITORY:VERSION` and run
`docker compose pull` instead of building from source. Use the same image reference and Compose
project name for subsequent commands, and pin the published digest where immutable deployment
references are required. The initial workflow publishes `linux/amd64` only; build from source on
other architectures and verify the image before deployment. No workflow enables GitHub releases,
registry access or Dependabot settings automatically.
