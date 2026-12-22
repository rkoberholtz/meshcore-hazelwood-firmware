# Changelog

Changes to the build and release tooling. Each firmware release's own notes
list the upstream commits and patch changes it contains.

## Unreleased

### Added

- When the LoRa OTA delta from the previous release is too big, CI now builds
  and publishes the bridge releases in between by itself, before the release.
  If no chain of deltas fits, it warns why and the release still comes out.
- Manual runs take a `bridge_to` input: build the bridges to a release that is
  already published.
- MIT licence (`LICENSE`) for this repository's own files; the firmware keeps
  upstream's licences.
- README: fuller "Build for your own mesh" guide (bootloader, release notes,
  following upstream) and "Adding a trim profile"; the intro no longer reads as
  Hazelwood-only.
- README: "Release manifest" documents `manifest.json` schema 1, the format
  MeshCore Collector reads.
- GitHub Actions workflow (`.github/workflows/build.yml`) and GitHub release
  publishing, so a fork on GitHub builds and publishes its own releases.
  `publish-release.py` picks Gitea or GitHub from the environment
  (`RELEASE_FORGE`); the Gitea build is unchanged. README: "Build for your own
  mesh".
- `site.toml` holds everything specific to this mesh: name and build label,
  upstream repository, settings profile, radio defaults, companion flags,
  targets and their feature trims. `scripts/site.py` checks it and passes it to
  `local_build.sh`; patch 0006 makes the wrapper read these settings instead of
  building them in. The builds are unchanged: the same flags reach `build.sh`.
  A change to `site.toml` changes the code fingerprint, so it starts a release.
- CI installs `tomli` when the runner's Python is older than 3.11.

- Each release checks whether the LoRa OTA delta from the previous release
  fits, for every nRF52 image. The result goes in `manifest.json`
  (`delta_from_previous`) and the release notes. When the delta doesn't fit,
  the CI job warns that nodes on the previous release need Bluetooth DFU or a
  release in between. The release is still published.
- CI runs the release scripts' tests (`python3 -m unittest discover tests`).
- Manual runs take an `upstream_ref` input that builds a chosen upstream
  commit, for bridge releases between two releases whose LoRa OTA delta is
  too big. Such a build is published unless that release already exists, and
  its notes say it was built from a chosen commit.

### Fixed

- A failed upload no longer leaves an incomplete release that counts as
  published and is never finished. A release stays a draft until all its files
  are uploaded; the next run replaces a draft that was left behind.

### Changed

- A change to `site.toml` alone now starts a build (it was missing from the
  push paths).
- Release ordering accepts any build label (`-<label>.U.L`), not only `-hz`.
- Releases are ordered by firmware version instead of publish date, so a
  bridge published later sorts between the releases it bridges. The skip
  checks compare with the highest version; the release notes and the delta
  check compare with the release just below the new one.
