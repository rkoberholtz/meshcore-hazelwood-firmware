# Hazelwood firmware builds

CI builds of [mikecarper/MeshCore](https://github.com/mikecarper/MeshCore)
`keymindCascade` with a small set of local patches and one mesh's settings
([`site.toml`](site.toml)), published as releases that MeshCore Collector can
deploy to nodes over LoRa OTA. The RAK4631 repeater build leaves out features
the mesh doesn't use, which makes its image about 100 KB smaller than
upstream's and leaves room for LoRa OTA deltas.

This copy builds for the Hazelwood mesh and publishes to its Gitea. To build
for your own mesh, see [Build for your own mesh](#build-for-your-own-mesh).

## Changes to upstream

The patches change build settings and tooling only; no upstream firmware source
file is edited. They add `local_build.sh`, `local_version.py` and
`platformio.local.ini`, and edit `scripts/check_firmware_capabilities.py`.

The values specific to this mesh (radio defaults, settings profile, Bluetooth
PIN, targets, feature trims, the `hazelwood` name and `hz` label) live in
[`site.toml`](site.toml), not in the patches (0006). `scripts/site.py` checks it
and passes it to `local_build.sh` for each target.

### Both targets

- **Radio defaults** (`site.toml` `[radio]`): 919.5 MHz, BW500, SF10, CR5 instead of upstream's
  USA Cascadia preset, to match the local mesh. Like all firmware defaults, they
  apply only to a node without saved settings.
- **Settings profile** (`site.toml` `profile`): the target's own defaults instead of the Cascade
  profile.
- **Version label** (0001, 0002, 0005; `name` and `label` in `site.toml`): `hazelwood_repeater v<version> (core
  v<upstream MeshCore version>)`. Companions put the version first because the
  app shows only 19 characters. `-hz.U.L` after the version tells apart builds
  that share an upstream version tag: U counts upstream commits since that
  version was first tagged, L counts Hazelwood commits that change more than the
  three added files. LoRa OTA sees only the plain version number.

### RAK4631 repeater (`RAK_4631_repeater_unified_lora_ota`)

- **Unused features removed** (`site.toml` target `flags`): display, GPS, RS232 bridge, KISS host,
  named radio presets, OTA transfer diagnostics, and every sensor driver except
  SHTC3 (RAK1901), including the INA power monitors. This shrinks the image by
  over 100 KB, leaving more room for LoRa OTA deltas. The OTA target id stays
  the same, so existing nodes can still update.
- **Capability check** (0004): upstream's build check expects those features, so
  it now accepts the ones listed as deliberately removed (`omit_capabilities`), and fails if one is
  still in the image.
- **No Bluetooth PIN** (0003; the PIN is in `site.toml` `[companion]`): the PIN setting makes upstream's RAM check reserve
  Bluetooth memory, which puts the repeater over its limit. Only companions get it.

### Heltec V3 companion (`Heltec_v3_companion_radio_full_nomqtt`)

- **New target without the MQTT bridge** (0001): the stock Full Companion needs
  more RAM than the V3 has (198 KB against 181 KB). USB, BLE, WiFi, WebConfig and
  the LoRa OTA source are kept. Contacts are limited to 100, as in the stock build.
- **Bluetooth PIN 123456** (`site.toml` `[companion]`): on boards with a display, this value means
  a random PIN is shown on screen each session.

<!-- documented patches, checked by scripts/check-readme.py
0001-Add-Hazelwood-local-build-wrapper-and-Heltec-no-MQTT.patch 9e6b21e78a15
0002-Count-only-firmware-code-commits-in-the-hz.N-build-i.patch b36ad02b64d9
0003-Apply-BLE_PIN_CODE-only-to-companion-builds.patch 4ee8f8565c84
0004-Trim-unused-features-from-the-Hazelwood-RAK4631-repe.patch 56797b331c07
0005-Add-upstream-commits-since-the-tag-to-the-hz-build-i.patch fb31176d5a5b
0006-Read-the-site-s-build-settings-from-the-environment.patch 12b461ab821a
-->

## How it works

1. `scripts/ci-build.sh` clones upstream at its latest full GitHub release
   (pre-releases are skipped; set `UPSTREAM_REF=keymindCascade` for the
   branch tip), applies `patches/*.patch` with fixed committer data (so the same upstream
   commit and patches always give the same source commit), and runs
   `./local_build.sh build-firmware <env>` for each target.
2. `scripts/publish-release.py` converts every nRF52 `.uf2` to the `.hex`
   delta base LoRa OTA needs, writes `manifest.json` (version, upstream and
   source commits, OTA target id, each image's `base_hash`, and patch
   hashes), and creates the release `build-<source commit 8>` with all
   artifacts. The release notes list the upstream commits since the previous
   release, linked to GitHub and split into code and build files versus
   docs/tests/CI only (the fingerprint's rule below), plus a full-diff link and
   which Hazelwood patches were added, changed or removed.
   Before publishing it builds, with a pinned
   [motatool](https://github.com/mikecarper/motatool), the in-place delta
   from the previous release's image of the same target and variant to each
   new one. It records the result as `delta_from_previous` in
   `manifest.json` and in the release notes. A node reaches a release over
   LoRa only through a chain of deltas that fit, so when one doesn't, the job
   warns that nodes on the previous release need Bluetooth DFU. The release is
   still published. Tests: `python3 -m unittest discover tests`.
   Releases are ordered by firmware version (`v1.19.0.1-hz.111.1`: version,
   upstream commits since its tag, local commits), not publish date, so the
   "previous" and "newest" release above are by version.
3. `.gitea/workflows/build.yml` runs daily, on manual dispatch and on pushes
   that change patches or scripts. It skips the build when the release for
   that source commit already exists, when the newest release's upstream
   commit isn't an ancestor of this one (so `-hz.U` never goes backwards,
   e.g. when the newest release was built from a pre-release), or when the
   code fingerprint matches
   the newest release's: a hash of the patched source tree without `*.md`,
   `docs/`, `test/`, `.github/` and other files no build reads, plus the
   targets and `ci-build.sh`. Upstream commits touching only those files
   therefore publish nothing. (Comparing the binaries wouldn't work: the
   `-hz.U` in the version label counts every upstream commit.)

Targets: `site.toml`'s `[[targets]]`, here `RAK_4631_repeater_unified_lora_ota`
(trimmed) and `Heltec_v3_companion_radio_full_nomqtt`. Override with `TARGETS=...`.

## Changing the local patches

The patches are the Hazelwood commits on top of upstream. To change them,
edit the commits in a MeshCore checkout and re-export:

```sh
cd ~/MeshCore   # your MeshCore checkout with the local commits
git fetch upstream
# rebase or cherry-pick the local commits onto upstream/keymindCascade, then:
git format-patch --no-signature --zero-commit -o /path/to/meshcore-hazelwood-firmware/patches \
  upstream/keymindCascade..HEAD
```

Then update [Changes to upstream](#changes-to-upstream). `scripts/check-readme.py`
fails, and CI builds nothing, until that section's patch list matches `patches/`;
it prints the new list to paste in.

When upstream changes break a patch, the "Apply patches to upstream" step
fails and no release is published. `scripts/check_firmware_capabilities.py`
(patch 0004) is the most likely to conflict.

## Runner

A self-hosted Gitea runner (Debian VM, Docker), one job at a time.
PlatformIO toolchains persist in a directory on the VM, mounted into every
job as `/root/.platformio`. A manual run with **force**
rebuilds an already released or unchanged source (useful after runner changes); it never
replaces the existing release.

## Build for your own mesh

The build runs on GitHub Actions too (`.github/workflows/build.yml`), publishing
to the repository's GitHub releases. To build for another mesh:

Why bother: upstream's own LoRa OTA images for internal-flash boards like the
RAK4631 leave too little free flash for most update deltas between releases,
so nodes would need Bluetooth DFU for nearly every update. Trimming the
features you don't use is what makes LoRa OTA practical.

1. Fork this repository on GitHub.
2. Edit [`site.toml`](site.toml):
   - `name` and `label`: your own, so your builds can't be mistaken for these.
   - `[radio]`: your mesh's defaults, or remove the table to keep upstream's
     USA Cascadia preset.
   - `[companion]`: your companion flags, such as the Bluetooth PIN.
   - `targets`: the boards you run. The RAK4631 repeater is the only target with
     a trim profile; without one, an image is usually too big for LoRa OTA
     updates, and nodes need Bluetooth DFU.
3. Open the **Actions** tab, enable workflows (forks start with them off), and
   run **build**. It then runs daily and on pushes, and publishes a release when
   upstream's firmware code changes.
4. Flash each node once over USB or Bluetooth: the
   [OTAFix bootloader](https://github.com/mikecarper/Adafruit_nRF52_Bootloader_OTAFIX/releases)
   for its board (LoRa OTA needs it; releases here don't include one), then a
   release from your fork. Releases carry the `.uf2` (USB) and `.zip`
   (Bluetooth DFU) of each image.
5. In MeshCore Collector, set `[updates] repo` to your fork's URL. Its later
   updates then go over LoRa OTA from the collector.

Each release's notes say whether the delta from the previous release fits LoRa
OTA. When it doesn't, CI builds [bridge releases](#bridge-releases) in between;
if it can't, nodes need Bluetooth DFU for that update.

To follow upstream, nothing is needed: the daily run builds each new upstream
release. When a patch stops applying, the run fails; see
[Changing the local patches](#changing-the-local-patches).

### Adding a trim profile

A trim profile is a target's `flags` and `omit_capabilities` in `site.toml`.
To make one for another board:

1. List what the board's environment compiles in: its `build_flags` in upstream's
   `variants/<board>/platformio.ini` and the shared settings it extends. Drivers
   are mostly `ENV_INCLUDE_*` defines.
2. Add `-U<NAME>` to `flags` for each feature or driver your nodes don't use
   (`-UENV_INCLUDE_BME280`, `-UDISPLAY_CLASS`), or `-D<NAME>=0` for switches
   such as `MESH_ENABLE_RADIO_PRESETS`. Keep the environment name: it is the
   node's LoRa OTA target.
3. Build it: `TARGETS=<env> scripts/ci-build.sh` (Linux, or macOS with
   `brew install bash flock coreutils gnu-sed`, and PlatformIO), or push and
   let CI build it.
4. Upstream's capability check fails for each feature the environment promises
   but the image no longer has: `capability check failed: sensor.gps promised
   but ... is absent`. Add those names to `omit_capabilities`. A name listed
   there that is still in the image also fails, so the list can't go stale.
5. Check the result: `<image>.memory.json` gives the flash used, and the
   release notes give the delta from the previous release. To try a delta
   yourself: `motatool build --base old.hex --fw new.hex --patch-type in-place
   --out x.mota`. "exceeds the authenticated staging span" means it is too big.

## Release manifest

Every release carries a `manifest.json`, written by `scripts/publish-release.py`.
MeshCore Collector reads only this file and the `.hex` files it names. The format
is versioned by `schema`: a change that would break a reader gets a new schema
number, and the collector skips (and reports) releases with a schema it doesn't
know. Fields can be added without a new schema; readers ignore ones they don't
know.

Schema 1:

```json
{
  "schema": 1,
  "release_tag": "build-29bab592",
  "firmware_version": "v1.19.0.1-hz.111.1",
  "upstream_commit": "<sha>",
  "source_commit": "<sha of upstream + patches>",
  "code_fingerprint": "<16 hex>",
  "patches": {"0001-....patch": "<sha256>"},
  "built_at": "2026-12-06T20:00:00Z",
  "targets": {
    "RAK_4631_repeater_unified_lora_ota": {
      "target_id": "0x05F5FFAE",
      "artifacts": [
        {"file": "<env>-full-ota-<version>-<commit8>.hex", "size": 1712345, "sha256": "<hex>",
         "variant": "full-ota", "body_len": 610140, "base_hash": "0B78C0AB6F5F34D8",
         "delta_from_previous": {"tag": "build-...", "base_hash": "...", "status": "fits", "bytes": 125255}},
        {"file": "<env>-full-ota-<version>-<commit8>.uf2", "size": 1220608, "sha256": "<hex>", "variant": "full-ota"}
      ]
    }
  }
}
```

- `firmware_version`: `v<upstream version>-<label>.U.L`, as the node reports it.
  The collector orders releases by it.
- `targets`: keyed by PlatformIO environment, which is also the LoRa OTA target
  (`target_id`).
- `artifacts`: every file of the target's build, each a release asset.
  - `variant`: `full-ota` or `reduced-ota`, when the file is one.
  - `base_hash` and `body_len` mark a LoRa OTA delta base. The file is an Intel
    HEX image ending in an `EndF` trailer. `base_hash` is the first 8 bytes of
    the SHA-256 of the image before the trailer, as 16 uppercase hex digits:
    what a node reports in `ota self`. The collector uses only entries with a
    `base_hash`, a `variant` and a plain `.hex` file name.
  - `delta_from_previous` (optional): whether the in-place delta from the
    previous release's image of the same target and variant fits LoRa OTA.
    `status` is `fits` (with `bytes`), `too_big` or `error` (with `message`), or
    `same` (identical image).

## Bridge releases

When the LoRa OTA delta between two releases is too big, nodes can still reach
the newer one over LoRa through bridge releases built from upstream commits in
between. CI makes them (`scripts/build-bridges.py`): it bisects the upstream
commits between the two, builds candidates until every hop's delta fits, and
publishes the fewest bridges that link them, oldest first, before the release
itself. Each bridge contains the commit of the one before it. MeshCore Collector then steps through them.

A bridge holds only the targets that need it. The search stops after
`BRIDGE_MAX_BUILDS` builds or `BRIDGE_MAX_MINUTES` minutes (set in the
workflow). When it finds no chain, it publishes no bridges, the run warns why,
and the release still comes out; nodes then need Bluetooth DFU. One reason
is a single upstream commit that changes too much of the image: the warning
names it, and no bridge can help there.

For a release that is already out, run the workflow by hand with `bridge_to` set
to its tag. This run fails if there is no chain.

To choose a bridge yourself, run the workflow with `upstream_ref` set to the
commit (oldest first for several). To try commits locally, use
`UPSTREAM_REF=<full commit id> TARGETS=<env> scripts/ci-build.sh`. Local builds
aren't byte-identical to CI's (the build path ends up in the image), so a hop
near the limit can come out differently.

## License

The scripts, workflows, `site.toml` and patches in this repository are MIT
licensed; see [LICENSE](LICENSE). The firmware they build is upstream
[MeshCore](https://github.com/mikecarper/MeshCore), under its own licence
(MIT, Copyright (c) 2025 Scott Powell / rippleradios.com), with third-party
components under their own licences; for example, each release carries the
espp-meshtext licence in its `.meshtext-license.txt` files.
