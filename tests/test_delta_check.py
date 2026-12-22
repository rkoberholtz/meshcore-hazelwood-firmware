"""Tests for publish-release.py's LoRa delta-fit check. Run: python3 -m unittest discover tests"""
import importlib.util
import json
import os
import stat
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("publish_release", HERE / "scripts" / "publish-release.py")
pr = importlib.util.module_from_spec(spec)
spec.loader.exec_module(pr)

# Stands in for motatool: FAKE_MOTA=fits writes a 1234-byte .mota, too_big and broken
# fail the way motatool does. It also records the arguments it got.
FAKE_MOTATOOL = """#!/usr/bin/env python3
import os, sys
args = sys.argv[1:]
with open(os.environ["FAKE_MOTA_LOG"], "a") as f:
    f.write(" ".join(args) + "\\n")
mode = os.environ["FAKE_MOTA"]
if mode == "fits":
    open(args[args.index("--out") + 1], "wb").write(b"x" * 1234)
elif mode == "too_big":
    print("building in-place delta", flush=True)
    print("Error: patch exceeds the authenticated staging span (0x6a000 > 0x5c000)", file=sys.stderr)
    sys.exit(1)
else:
    print("Error: base image has no EndF trailer", file=sys.stderr)
    sys.exit(1)
"""


def manifest(tag, images):
    """images: {(target, variant): base_hash}"""
    m = {"release_tag": tag, "targets": {}}
    for (target, variant), base_hash in images.items():
        arts = m["targets"].setdefault(target, {"target_id": "0x1", "artifacts": []})["artifacts"]
        arts.append({"file": f"{target}-{variant}-{tag}.hex", "variant": variant, "base_hash": base_hash})
        arts.append({"file": f"{target}-{variant}-{tag}.uf2", "variant": variant})
    return m


class DeltaCheck(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.motatool = self.tmp / "motatool"
        self.motatool.write_text(FAKE_MOTATOOL)
        self.motatool.chmod(self.motatool.stat().st_mode | stat.S_IEXEC)
        self.log = self.tmp / "log"
        os.environ["FAKE_MOTA_LOG"] = str(self.log)
        self.out = self.tmp / "out"
        (self.out / "RAK").mkdir(parents=True)
        self.downloads = []

    def tearDown(self):
        os.environ.pop("FAKE_MOTA", None)

    def fake_download(self, tag, name):
        self.downloads.append((tag, name))
        return b"old image"

    def run_check(self, mode, new, prev, download=None):
        os.environ["FAKE_MOTA"] = mode
        with mock.patch.object(pr, "download", download or self.fake_download):
            return pr.delta_check(new, self.out, prev, str(self.motatool))

    def test_fits_records_size_and_uses_same_variant(self):
        new = manifest("build-new", {("RAK", "full-ota"): "BBBB", ("RAK", "reduced-ota"): "DDDD"})
        prev = manifest("build-old", {("RAK", "full-ota"): "AAAA", ("RAK", "reduced-ota"): "CCCC"})
        self.assertEqual(self.run_check("fits", new, prev), [])
        full, _, reduced, _ = new["targets"]["RAK"]["artifacts"]
        self.assertEqual(full["delta_from_previous"],
                         {"tag": "build-old", "base_hash": "AAAA", "status": "fits", "bytes": 1234})
        self.assertEqual(reduced["delta_from_previous"]["base_hash"], "CCCC")
        self.assertEqual(self.downloads, [("build-old", "RAK-full-ota-build-old.hex"),
                                          ("build-old", "RAK-reduced-ota-build-old.hex")])
        calls = self.log.read_text().splitlines()
        self.assertIn("--patch-type in-place", calls[0])
        self.assertIn(str(self.out / "RAK" / "RAK-full-ota-build-new.hex"), calls[0])
        self.assertEqual(pr.delta_note(full), "; LoRa delta from build-old: 1234 B")

    def test_too_big_warns_and_marks_release_notes(self):
        new = manifest("build-new", {("RAK", "full-ota"): "BBBB"})
        prev = manifest("build-old", {("RAK", "full-ota"): "AAAA"})
        warnings = self.run_check("too_big", new, prev)
        a = new["targets"]["RAK"]["artifacts"][0]
        self.assertEqual(a["delta_from_previous"]["status"], "too_big")
        self.assertIn("staging span", a["delta_from_previous"]["message"])
        self.assertEqual(len(warnings), 1)
        self.assertIn("too big for LoRa OTA", warnings[0])
        self.assertIn("Bluetooth DFU needed", pr.delta_note(a))

    def test_other_motatool_failure_is_an_error_not_too_big(self):
        new = manifest("build-new", {("RAK", "full-ota"): "BBBB"})
        prev = manifest("build-old", {("RAK", "full-ota"): "AAAA"})
        warnings = self.run_check("broken", new, prev)
        d = new["targets"]["RAK"]["artifacts"][0]["delta_from_previous"]
        self.assertEqual(d["status"], "error")
        self.assertIn("no EndF", d["message"])
        self.assertIn("can't check", warnings[0])
        self.assertIn("not checked", pr.delta_note(new["targets"]["RAK"]["artifacts"][0]))

    def test_download_failure_is_an_error(self):
        def fail(tag, name):
            raise urllib.error.HTTPError("u", 404, "Not Found", {}, None)
        new = manifest("build-new", {("RAK", "full-ota"): "BBBB"})
        prev = manifest("build-old", {("RAK", "full-ota"): "AAAA"})
        warnings = self.run_check("fits", new, prev, download=fail)
        self.assertEqual(new["targets"]["RAK"]["artifacts"][0]["delta_from_previous"]["status"], "error")
        self.assertEqual(len(warnings), 1)
        self.assertFalse(self.log.exists())

    def test_same_image_skips_motatool(self):
        new = manifest("build-new", {("RAK", "full-ota"): "AAAA"})
        prev = manifest("build-old", {("RAK", "full-ota"): "AAAA"})
        self.assertEqual(self.run_check("fits", new, prev), [])
        self.assertEqual(new["targets"]["RAK"]["artifacts"][0]["delta_from_previous"]["status"], "same")
        self.assertFalse(self.log.exists())
        self.assertEqual(self.downloads, [])

    def test_no_previous_image_records_nothing(self):
        new = manifest("build-new", {("RAK", "full-ota"): "BBBB", ("NEW", "full-ota"): "EEEE"})
        prev = manifest("build-old", {("RAK", "reduced-ota"): "AAAA"})   # other variant only
        self.assertEqual(self.run_check("fits", new, prev), [])
        for info in new["targets"].values():
            for a in info["artifacts"]:
                self.assertNotIn("delta_from_previous", a)
                self.assertEqual(pr.delta_note(a), "")
        self.assertEqual(self.run_check("fits", new, None), [])

    def test_publish_fails_without_motatool(self):
        env = {"GITEA_REPOSITORY": "o/r", "MOTATOOL": str(self.tmp / "missing")}
        with mock.patch.dict(os.environ, env), mock.patch.object(pr, "release_exists", return_value=False), \
                mock.patch.object(pr, "api") as api:
            with self.assertRaises(SystemExit) as ctx:
                pr.publish(manifest("build-new", {}), [], {}, self.out)
        self.assertIn("not found", str(ctx.exception))
        api.assert_not_called()

    def test_publish_writes_result_to_manifest_and_notes(self):
        (self.out / "manifest.json").write_text("{}")
        new = manifest("build-new", {("RAK", "full-ota"): "BBBB"})
        new.update(firmware_version="v1", upstream_commit="u" * 40, source_commit="s" * 40,
                   code_fingerprint="f", patches={})
        new["targets"]["RAK"]["artifacts"][0]["body_len"] = 100
        prev = manifest("build-old", {("RAK", "full-ota"): "AAAA"})
        posted = []

        def api(method, path, body=None, content_type=None):
            if method == "GET":
                return []
            posted.append(json.loads(body))
            return {"id": 1}

        os.environ["FAKE_MOTA"] = "too_big"
        env = {"GITEA_REPOSITORY": "o/r", "MOTATOOL": str(self.motatool)}
        with mock.patch.dict(os.environ, env), mock.patch.object(pr, "release_exists", return_value=False), \
                mock.patch.object(pr, "newest_manifest", return_value=prev), \
                mock.patch.object(pr, "download", self.fake_download), mock.patch.object(pr, "api", api):
            pr.publish(new, [], {}, self.out)
        written = json.loads((self.out / "manifest.json").read_text())
        self.assertEqual(written["targets"]["RAK"]["artifacts"][0]["delta_from_previous"]["status"], "too_big")
        self.assertIn("Bluetooth DFU needed", posted[0]["body"])
        self.assertIn("Changes since", posted[0]["body"])


if __name__ == "__main__":
    unittest.main()
