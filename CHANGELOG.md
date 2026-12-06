# Changelog

Changes to the build and release tooling. Each firmware release's own notes
list the upstream commits and patch changes it contains.

## Unreleased

### Added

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

### Changed

- Releases are ordered by firmware version instead of publish date, so a
  bridge published later sorts between the releases it bridges. The skip
  checks compare with the highest version; the release notes and the delta
  check compare with the release just below the new one.
