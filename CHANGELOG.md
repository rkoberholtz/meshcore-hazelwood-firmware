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
