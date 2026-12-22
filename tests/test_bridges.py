"""build-bridges.py: the search for a chain of LoRa-sized deltas, and whole runs with a fake
build and motatool. Run: python3 -m unittest discover tests"""
import importlib.util
import json
import os
import re
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location("build_bridges", HERE / "scripts" / "build-bridges.py")
bb = importlib.util.module_from_spec(spec)
spec.loader.exec_module(bb)

FULL, REDUCED = ("RAK", "full-ota"), ("RAK", "reduced-ota")


class Search(unittest.TestCase):
    """A point's position says how much of the image changed up to it; a hop fits up to 10."""

    def go(self, at, broken=(), reduced=None, limit=99, hidden=()):
        """hidden: points only offered with inside_merges."""
        self.builds, self.warnings = [], []

        def fitting(i, j):
            self.assertTrue({i, j} <= {0, len(at) - 1, *self.builds} - set(broken), "delta of an image not built")
            keys = {FULL} if at[j] - at[i] <= 10 else set()
            if reduced and reduced[j] - reduced[i] <= 10:
                keys.add(REDUCED)
            return keys

        def build(i, lo, hi):
            self.assertTrue(lo < i < hi)
            if len(self.builds) >= limit:
                raise bb.NoChain("limit")
            self.builds.append(i)
            if i in broken:
                raise bb.BuildFailed("broken")

        def between(lo, hi, inside_merges):
            return [i for i in range(lo + 1, hi) if inside_merges or i not in hidden]

        chain = bb.search(0, len(at) - 1, {FULL, REDUCED} if reduced else {FULL}, fitting, build, between,
                          warn=self.warnings.append)
        path = [0, *chain, len(at) - 1]
        self.assertEqual(path, sorted(set(path)))
        self.assertTrue(set(chain) <= set(self.builds) - set(broken))
        for i, j in zip(path, path[1:]):
            self.assertLessEqual(at[j] - at[i], 10)
        return chain

    def test_direct_delta_fits_needs_no_build(self):
        self.assertEqual(self.go([0, 5, 9]), [])
        self.assertEqual(self.builds, [])

    def test_one_bridge(self):
        self.assertEqual(self.go([0, 5, 8, 12, 16]), [2])

    def test_uneven_gap_needs_several(self):
        self.go([0, 1, 2, 3, 4, 5, 6, 15, 24, 33, 35])

    def test_publishes_no_bridge_it_can_do_without(self):
        # Bisecting builds 4, then 6; 0 -> 6 fits, so 4 isn't needed.
        self.assertEqual(self.go([0, 1, 1, 1, 1, 5, 10, 15, 19]), [6])
        self.assertEqual(self.builds, [4, 6])

    def test_broken_commit_is_replaced_by_a_neighbour(self):
        chain = self.go([0, 5, 8, 9, 16], broken={2})
        self.assertNotIn(2, chain)
        self.assertEqual(len(self.warnings), 1)

    def test_broken_stretch_is_left_behind(self):
        # Points 20-60 don't build. Trying neighbours one by one would take 20 builds or more.
        at = [i / 8 for i in range(81)] + [19]
        self.go(at, broken=set(range(20, 61)), limit=6)

    def test_every_commit_is_tried_before_giving_up(self):
        with self.assertRaisesRegex(bb.NoChain, "none of the 7 commit"):
            self.go([0, 1, 2, 3, 4, 5, 6, 7, 15], broken=set(range(1, 8)))
        self.assertEqual(sorted(self.builds), list(range(1, 8)))

    def test_commits_inside_a_merge_only_when_needed(self):
        self.assertEqual(self.go([0, 5, 8, 12], hidden={1}), [2])
        self.assertEqual(self.builds, [2])
        self.assertEqual(self.go([0, 5, 12, 14], hidden={1}), [1])
        self.assertEqual(self.builds, [2, 1])

    def test_one_commit_too_big_is_named(self):
        with self.assertRaisesRegex(bb.NoChain, "from 2 to 3 is too big.*no commit in between"):
            self.go([0, 3, 6, 30, 33])

    def test_all_between_broken(self):
        with self.assertRaisesRegex(bb.NoChain, "none of the 2 commit"):
            self.go([0, 6, 9, 15], broken={1, 2})

    def test_stuck_variant_does_not_stop_the_other(self):
        chain = self.go([0, 5, 8, 12, 16], reduced=[0, 1, 2, 30, 31])
        self.assertTrue(chain)
        self.assertRegex(self.warnings[0], "reduced-ota.*going on without")

    def test_build_limit_ends_it(self):
        with self.assertRaisesRegex(bb.NoChain, "limit"):
            self.go(list(range(0, 1000, 9)), limit=3)
        self.assertEqual(len(self.builds), 3)


# ci-build.sh's stand-in: an "image" is the number in the commit's `code` file.
FAKE_BUILD = """#!/usr/bin/env python3
import os, pathlib, subprocess, sys, time
ref, out, work = os.environ["UPSTREAM_REF"], pathlib.Path(os.environ["OUT_DIR"]), pathlib.Path(os.environ["WORK_DIR"])
src = work / "MeshCore"
subprocess.run(["rm", "-rf", str(src)], check=True)
subprocess.run(["git", "clone", "-q", os.environ["UPSTREAM_URL"], str(src)], check=True)
subprocess.run(["git", "-C", str(src), "checkout", "-q", ref], check=True)
code = (src / "code").read_text().strip()
with open(os.environ["BUILD_LOG"], "a") as f: f.write(code + "\\n")
if code in os.environ.get("BROKEN", "").split(): sys.exit(1)
version = os.environ.get("VERSION_" + code, code)
if os.environ.get("HANG"): time.sleep(60)
out.mkdir(parents=True, exist_ok=True)
(out / "build.env").write_text(f"RELEASE_TAG=build-{code}\\nUPSTREAM_COMMIT={ref}\\nSOURCE_COMMIT={ref}\\n"
    f"SOURCE_DIR={src}\\nNONCODE_RE=.*\\\\.md\\nTARGETS=RAK\\nFIRMWARE_VERSION=v1-hz.{version}.1\\n")
if "--check-only" not in sys.argv:
    (out / "RAK").mkdir(exist_ok=True)
    (out / "RAK" / f"RAK-full-ota-{code}.uf2").write_text(code)
"""
FAKE_MOTATOOL = """#!/usr/bin/env python3
import os, sys
a = sys.argv
base, fw = (int(open(a[a.index(o) + 1]).read()) for o in ("--base", "--fw"))
if os.environ.get("MOTA_BROKEN"): sys.exit("Error: no EndF trailer")
if fw - base > 10: sys.exit("error: exceeds the authenticated staging span")
open(a[a.index("--out") + 1], "w").write("x" * (fw - base))
"""


def fake_hex(uf2, path):
    path.write_text(uf2.read_text())
    return 1, uf2.read_text().zfill(16)


class Run(unittest.TestCase):
    """main() over a real git history, up to ORDER."""

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.tmp = Path(tmp.name).resolve()
        self.up = self.tmp / "up"
        self.git("init", "-q", str(self.up), at=self.tmp)
        self.commits = {}
        scripts = self.tmp / "scripts"
        scripts.mkdir()
        self.motatool = self.tmp / "motatool"
        for path, text in ((scripts / "ci-build.sh", FAKE_BUILD), (self.motatool, FAKE_MOTATOOL)):
            path.write_text(text)
            path.chmod(0o755)
        env = {"UPSTREAM_URL": str(self.up), "WORK_DIR": str(self.tmp / "work"), "MOTATOOL": str(self.motatool),
               "BRIDGE_DIR": str(self.tmp / "bridges"), "BUILD_LOG": str(self.tmp / "log")}
        self.releases = {}
        for p in (mock.patch.dict(os.environ, env), mock.patch.object(bb, "HERE", self.tmp),
                  mock.patch.object(bb.pr, "uf2_to_hex", fake_hex),
                  mock.patch.object(bb.pr, "download", self.download),
                  mock.patch.object(bb.pr, "release_exists", lambda tag: tag in self.releases),
                  mock.patch.object(bb.pr, "newest_manifest", self.newest)):
            p.start()
            self.addCleanup(p.stop)

    def git(self, *args, at=None):
        return subprocess.run(["git", "-C", str(at or self.up), "-c", "user.name=t", "-c", "user.email=t@t", *args],
                              check=True, capture_output=True, text=True).stdout.strip()

    def history(self, *codes):
        for code in codes:
            (self.up / "code").write_text(f"{code}\n")
            self.git("add", ".")
            self.git("commit", "-qm", f"code {code}")
            self.commits[code] = self.git("rev-parse", "HEAD")

    def release(self, code):
        art = {"file": f"{code}.hex", "variant": "full-ota", "base_hash": str(code).zfill(16)}
        self.releases[f"build-{code}"] = {
            "release_tag": f"build-{code}", "firmware_version": f"v1-hz.{code}.1",
            "upstream_commit": self.commits[code], "targets": {"RAK": {"artifacts": [art]}}}

    def download(self, tag, name):
        return (json.dumps(self.releases[tag]) if name == "manifest.json" else name.split(".")[0]).encode()

    def newest(self, below=""):
        key = lambda m: bb.pr.version_key(m["firmware_version"])
        return max((m for m in self.releases.values() if key(m) < bb.pr.version_key(below)), key=key, default=None)

    def build_release(self, code):
        out = self.tmp / "out"
        subprocess.run([str(self.tmp / "scripts" / "ci-build.sh")], check=True,
                       env={**os.environ, "UPSTREAM_REF": self.commits[code], "OUT_DIR": str(out)})
        (self.tmp / "log").write_text("")
        return out

    def main(self, *args):
        with mock.patch("sys.argv", ["build-bridges.py", *map(str, args)]):
            code = bb.main()
        order = (self.tmp / "bridges" / "ORDER").read_text().splitlines()
        return code, [bb.pr.read_env(Path(d) / "build.env")["RELEASE_TAG"] for d in order]

    def builds(self):
        return (self.tmp / "log").read_text().split()

    def test_bridges_before_a_new_release(self):
        self.history(0, 6, 9, 14, 18, 24)
        self.release(0)
        out = self.build_release(24)
        code, order = self.main(out)
        self.assertEqual(code, 0)
        path = [0, *(int(t.split("-")[1]) for t in order), 24]
        self.assertTrue(all(0 < b - a <= 10 for a, b in zip(path, path[1:])), path)
        # The release notes list commits from SOURCE_DIR: it must outlive the bridge builds.
        for d in (out, *map(Path, (self.tmp / "bridges" / "ORDER").read_text().splitlines())):
            src = bb.pr.read_env(d / "build.env")["SOURCE_DIR"]
            self.assertEqual(self.git("rev-parse", "HEAD", at=src), self.commits[24])

    def test_nothing_to_do_when_the_delta_fits(self):
        self.history(0, 5, 9)
        self.release(0)
        self.assertEqual(self.main(self.build_release(9)), (0, []))
        self.assertEqual(self.builds(), [])

    def test_first_release(self):
        self.history(0)
        self.assertEqual(self.main(self.build_release(0)), (0, []))

    def test_published_release(self):
        self.history(0, 8, 16)
        self.release(0)
        self.release(16)
        self.assertEqual(self.main("--release", "build-16"), (0, ["build-8"]))

    def test_continues_after_a_bridge_already_published(self):
        self.history(0, 8, 16, 24)
        for c in (0, 8, 24):
            self.release(c)
        self.assertEqual(self.main("--release", "build-24"), (0, ["build-16"]))

    def test_no_chain_publishes_no_part_of_one(self):
        self.history(0, 8, 16, 50, 58)
        self.release(0)
        self.assertEqual(self.main(self.build_release(58)), (0, []))
        self.release(58)
        self.assertEqual(self.main("--release", "build-58"), (1, []))

    def test_failed_build_uses_a_neighbour(self):
        self.history(0, 6, 8, 9, 16)
        self.release(0)
        with mock.patch.dict(os.environ, BROKEN="8"):
            code, order = self.main(self.build_release(16))
        self.assertEqual((code, len(order)), (0, 1))
        self.assertNotEqual(order, ["build-8"])

    def test_docs_only_commits_are_not_built(self):
        self.history(0)
        for n in range(6):
            (self.up / "a.md").write_text(str(n))
            self.git("add", ".")
            self.git("commit", "-qm", "docs")
        self.history(8, 16)
        self.release(0)
        self.assertEqual(self.main(self.build_release(16)), (0, ["build-8"]))
        self.assertEqual(self.builds(), ["8"])

    def test_previous_release_merged_in_from_a_side_branch(self):
        # As upstream does: the release's commit is behind a merge's second parent, not on
        # the first-parent line itself.
        self.history(0)
        side = self.git("branch", "--show-current")
        self.git("checkout", "-qb", "main-line")
        (self.up / "other").write_text("x")
        self.git("add", ".")
        self.git("commit", "-qm", "not in the release")
        self.git("checkout", "-q", side)
        self.history(1, 2)
        self.git("checkout", "-q", "main-line")
        self.git("merge", "-q", "--no-ff", "-m", "merge", side)
        self.history(10, 18)
        self.release(1)
        self.assertEqual(self.main(self.build_release(18)), (0, ["build-10"]))
        line = bb.History(str(self.up), re.compile("none")).between(self.commits[1], self.commits[18], False)
        self.assertEqual(line[1:], [self.commits[10]])      # after the merge itself

    def test_commit_inside_a_merge(self):
        """The first hop is a merge that is too big; the release's own side branch has a
        commit half-way. The other side doesn't contain the release: never a bridge."""
        self.history(0)
        side = self.git("branch", "--show-current")
        self.git("checkout", "-qb", "main-line")
        (self.up / "code").write_text("3\n")
        self.git("commit", "-qam", "not in the release")
        self.git("checkout", "-q", side)
        self.history(1, 9)
        self.git("checkout", "-q", "main-line")
        self.git("merge", "-q", "--no-ff", "--no-commit", "-X", "theirs", side)
        self.history(18)
        self.history(24)
        self.release(1)
        self.assertEqual(self.main(self.build_release(24)), (0, ["build-9", "build-18"]))
        self.assertNotIn("3", self.builds())

    def test_version_outside_the_two_releases_is_refused(self):
        self.history(0, 8, 16)
        self.release(0)
        out = self.build_release(16)
        for version in ("99", "16", "0"):       # sorts after the release, or ties with either
            with self.subTest(version), mock.patch.dict(os.environ, VERSION_8=version):
                self.assertEqual(self.main(out), (0, []))

    def test_motatool_failure_is_not_too_big(self):
        self.history(0, 8, 16)
        self.release(0)
        out = self.build_release(16)
        with mock.patch.dict(os.environ, MOTA_BROKEN="1"):
            self.assertEqual(self.main(out), (0, []))
        self.assertEqual(self.builds(), [])

    def test_build_limit(self):
        self.history(*range(0, 100, 9))
        self.release(0)
        out = self.build_release(99)
        with mock.patch.dict(os.environ, BRIDGE_MAX_BUILDS="2"):
            self.assertEqual(self.main(out), (0, []))
        self.assertEqual(len(self.builds()), 2)

    def test_time_limit_stops_a_running_build(self):
        self.history(0, 8, 16)
        self.release(0)
        out = self.build_release(16)
        start = time.monotonic()
        with mock.patch.dict(os.environ, HANG="1", BRIDGE_MAX_MINUTES="0.025"):
            self.assertEqual(self.main(out), (0, []))
        self.assertLess(time.monotonic() - start, 20)


class Workflows(unittest.TestCase):
    def test_bridges_are_published_before_the_release_in_both(self):
        for forge in (".gitea", ".github"):
            text = (HERE / forge / "workflows" / "build.yml").read_text()
            at = [text.index(s) for s in ("run: scripts/ci-build.sh\n", "build-bridges.py out", "< bridges/ORDER",
                                          "publish-release.py out --publish")]
            self.assertEqual(at, sorted(at), forge)
            limit = int(re.search(r"timeout-minutes: (\d+)", text)[1])
            self.assertGreater(limit, int(re.search(r'BRIDGE_MAX_MINUTES: "(\d+)"', text)[1]))


if __name__ == "__main__":
    unittest.main()
