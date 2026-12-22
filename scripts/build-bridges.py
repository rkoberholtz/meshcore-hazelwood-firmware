#!/usr/bin/env python3
"""Build bridge releases when a release's LoRa OTA delta is too big.

Nodes reach a release over LoRa only through a chain of in-place deltas that each fit.
When the delta from the previous release doesn't, this builds upstream commits in
between until such a chain exists, and leaves the ones it needs for publish-release.py.

What it guarantees:
- Every hop of a finished chain was built with motatool from the images that get
  published, and fits. An unfinished chain is never handed over: it helps no node.
- It publishes nothing. ORDER lists the folders to publish, oldest first, so a node never
  sees a release whose way there is still missing, and a run that stops half-way
  continues from the last bridge published.
- It ends: at most BRIDGE_MAX_BUILDS builds, none past BRIDGE_MAX_MINUTES.
- Not finding a chain doesn't hold back the release itself: it warns and exits 0
  (with --release, where the bridges are all that was asked for, it exits 1).

Every bridge contains the upstream commit of the one before it, so a node never loses a
change on the way and the versions go up. The search bisects the first-parent commits that
change firmware code; where none is left, it tries the other commits in between, which are
inside a merge. After a build that fails it goes on in the middle of the longest untried
stretch: what breaks a build usually breaks its neighbours too. If two neighbouring commits
still don't fit, no bridge can help and it names them. An image variant that is stuck this
way is dropped (with a warning) while another can still go on.

Usage:
  build-bridges.py OUT_DIR         bridges to the release ci-build.sh just built in OUT_DIR
  build-bridges.py --release TAG   bridges to a release that is already published

Environment: publish-release.py's (forge, token, MOTATOOL) and ci-build.sh's, and
  BRIDGE_DIR          default ./bridges: a folder per build, and ORDER
  BRIDGE_MAX_BUILDS   default 16
  BRIDGE_MAX_MINUTES  default 90
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location("publish_release", HERE / "scripts" / "publish-release.py")
pr = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(pr)

Key = tuple[str, str]       # (target, variant)


class NoChain(Exception):
    """No chain of LoRa-sized deltas; the message says why."""


class BuildFailed(Exception):
    """One commit didn't give a usable build; its neighbours still may."""


def pick(tried: list[bool]) -> int | None:
    """Index of the middle of the longest untried stretch (the most central of equal ones),
    or None when all are tried."""
    marks = [-1, *(i for i, t in enumerate(tried) if t), len(tried)]
    stretches = [(a, b) for a, b in zip(marks, marks[1:]) if b - a > 1]
    if not stretches:
        return None
    a, b = max(stretches, key=lambda s: (s[1] - s[0], -abs(s[0] + s[1] + 1 - len(tried))))
    return (a + b) // 2


def search(first: int, last: int, required: set[Key], fitting, build, between, name=str, warn=print) -> list[int]:
    """The points to publish between `first` (the previous release) and `last` (the new
    one), in order: the fewest of those it built that link the two.

    fitting(i, j) -> the keys whose delta from point i to point j fits.
    build(i, lo, hi) makes the images of point i, between lo and hi; raises BuildFailed when
        it can't, NoChain to give up.
    between(lo, hi, inside_merges) -> the points that can go between lo and hi, in order.
    """
    required = set(required)
    line, broken, cache = [first, last], set(), {}      # line: the points with images, in order

    def fits(i: int, j: int) -> bool:
        if (i, j) not in cache:
            cache[i, j] = set(fitting(i, j))
        return required <= cache[i, j]

    todo = [(first, last)]
    while todo:
        lo, hi = todo.pop()
        if fits(lo, hi):
            continue
        for inside_merges in (False, True):
            options = between(lo, hi, inside_merges)
            at = pick([o in broken for o in options])
            if at is not None:
                break
        else:
            stuck = required - cache[lo, hi]
            why = (f"the delta from {name(lo)} to {name(hi)} is too big for "
                   + ", ".join(" ".join(k) for k in sorted(stuck)))
            why += (f" and none of the {len(options)} commit(s) in between could be built" if options
                    else ", with no commit in between to build")
            if stuck == required:
                raise NoChain(why)
            warn(f"{why}; going on without")
            required -= stuck
            continue
        mid = options[at]
        try:
            build(mid, lo, hi)
        except BuildFailed as err:
            warn(f"{name(mid)} can't be a bridge: {err}")
            broken.add(mid)
            todo.append((lo, hi))
            continue
        line.insert(line.index(hi), mid)
        todo += [(mid, hi), (lo, mid)]

    # Fewest hops. The collector goes to the farthest release that fits each time; in a
    # shortest chain only the next one does, so it takes exactly this chain.
    back, queue = {first: None}, [first]
    while last not in back:
        i = queue.pop(0)
        for j in reversed(line[line.index(i) + 1:]):
            if j not in back and fits(i, j):
                back[j] = i
                queue.append(j)
    chain, at = [], back[last]
    while at != first:
        chain.insert(0, at)
        at = back[at]
    return chain


class History:
    """Which upstream commits can be bridges between two others."""

    def __init__(self, src: str, noncode: re.Pattern):
        self.src, self.noncode, self.changes = src, noncode, {}

    def lines(self, *args: str) -> list[str]:
        out = pr.git(self.src, *args)
        out.check_returncode()
        return out.stdout.splitlines()

    def contains(self, new: str, old: str) -> bool:
        return pr.git(self.src, "merge-base", "--is-ancestor", old, new).returncode == 0

    def changes_code(self, sha: str) -> bool:
        """Whether it changes a file the build reads, compared with its first parent."""
        if sha not in self.changes:
            files = self.lines("diff", "--name-only", "--no-renames", f"{sha}^1", sha)
            self.changes[sha] = any(not self.noncode.fullmatch(f) for f in files)
        return self.changes[sha]

    def between(self, old: str, new: str, inside_merges: bool) -> list[str]:
        """Commits that contain old and are contained in new, oldest first, that change
        firmware code: those on new's first-parent line, or with inside_merges all of them."""
        # Not --first-parent and --ancestry-path in one call: that finds nothing when old was
        # merged in from a side branch, off the first-parent line.
        contain_old = self.lines("rev-list", "--ancestry-path", "--topo-order", "--reverse", f"{old}..{new}")
        inside = set(contain_old)
        line = contain_old if inside_merges else [
            c for c in self.lines("rev-list", "--first-parent", "--reverse", f"{old}..{new}") if c in inside]
        # The merge that brought old in differs from old by its whole first-parent side.
        return [c for c in line if c != new and (
            self.changes_code(c) or not self.lines("rev-list", "--no-walk", f"{c}^1")[0] in inside | {old})]


def images(manifest: dict) -> dict[Key, dict]:
    """The delta bases of a manifest."""
    return {(target, a.get("variant", "")): a for target, info in manifest["targets"].items()
            for a in info["artifacts"] if "base_hash" in a}


class Bridges:
    def __init__(self, folder: Path, motatool: str, max_builds: int, max_seconds: float):
        self.folder, self.motatool, self.max_builds = folder, motatool, max_builds
        self.deadline = time.monotonic() + max_seconds
        # {name, upstream}, and once there are images version, images {Key: hex path} and folder
        self.points: list[dict] = []
        self.builds = 0
        self.targets = ""
        self.source = ""

    def remaining(self) -> float:
        left = self.deadline - time.monotonic()
        if left <= 0:
            raise NoChain(f"out of time after {self.builds} build(s) (BRIDGE_MAX_MINUTES)")
        return left

    def released(self, manifest: dict) -> dict:
        """A published release as a point; its images are downloaded."""
        paths = {}
        for key, a in images(manifest).items():
            path = self.folder / "images" / f"{a['base_hash']}.hex"
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(pr.download(manifest["release_tag"], a["file"]))
            paths[key] = path
        return self.point(manifest, paths, None)

    def built(self, folder: Path) -> dict:
        """A ci-build.sh output folder as a point."""
        manifest, _ = pr.build_manifest(folder)
        return self.point(manifest, {k: folder / k[0] / a["file"] for k, a in images(manifest).items()}, folder)

    @staticmethod
    def point(manifest: dict, paths: dict, folder: Path | None) -> dict:
        return {"name": f"{manifest['firmware_version']} ({manifest['release_tag']})",
                "version": manifest["firmware_version"], "upstream": manifest["upstream_commit"],
                "images": paths, "folder": folder}

    def fitting(self, i: int, j: int) -> set[Key]:
        base, new = self.points[i], self.points[j]
        fits = set()
        for key in self.required:
            out = self.folder / "delta.mota"
            try:
                proc = subprocess.run(
                    [self.motatool, "build", "--base", str(base["images"][key]), "--fw", str(new["images"][key]),
                     "--patch-type", "in-place", "--out", str(out)],
                    capture_output=True, text=True, timeout=min(600, self.remaining()))
            except (OSError, subprocess.TimeoutExpired) as err:
                raise NoChain(f"motatool: {err}") from err
            text = (proc.stdout + proc.stderr).strip()
            if proc.returncode == 0:
                fits.add(key)
                result = f"fits, {out.stat().st_size} B"
            elif pr.TOO_BIG in text:
                result = "too big"
            else:
                raise NoChain("motatool: " + (text.splitlines()[-1] if text else f"exit {proc.returncode}"))
            print(f"{' '.join(key)}: {base['name']} -> {new['name']}: {result}", flush=True)
        return fits

    def build(self, i: int, lo: int, hi: int) -> None:
        if self.builds >= self.max_builds:
            raise NoChain(f"no chain after {self.builds} build(s) (BRIDGE_MAX_BUILDS)")
        left = self.remaining()
        self.builds += 1
        point = self.points[i]
        sha = point["upstream"]
        folder = self.folder / sha[:12]
        print(f"bridge build {self.builds}: upstream {sha[:9]}", flush=True)
        # The same WORK_DIR as the release's own build: its path ends up in the images.
        code = run([str(HERE / "scripts" / "ci-build.sh")], left,
                   {"UPSTREAM_REF": sha, "TARGETS": self.targets, "OUT_DIR": str(folder)})
        if code is None:
            raise NoChain(f"out of time in build {self.builds} (BRIDGE_MAX_MINUTES)")
        if code != 0:
            raise BuildFailed(f"the build failed (exit {code})")
        # ci-build.sh's own clone is gone after the next build; the release's has all its commits.
        set_env(folder / "build.env", "SOURCE_DIR", self.source)
        try:
            done = self.built(folder)
        except (OSError, ValueError, KeyError) as err:
            raise BuildFailed(f"unusable build: {err}") from err
        if missing := self.required - done["images"].keys():
            raise BuildFailed("no image for " + ", ".join(" ".join(k) for k in sorted(missing)))
        low, key, high = (pr.version_key(v) for v in (self.points[lo]["version"], done["version"],
                                                      self.points[hi]["version"]))
        if key is None or not low < key < high:
            # Releases are ordered by version: it wouldn't sort in between.
            raise BuildFailed(f"its version {done['version'] or '(none)'} isn't between "
                              f"{self.points[lo]['version']} and {self.points[hi]['version']}")
        if pr.release_exists(pr.read_env(folder / "build.env")["RELEASE_TAG"]):
            raise BuildFailed("that release already exists")
        point.update(done)

    def find(self, previous: dict, target: dict, source: str, noncode: str) -> list[Path]:
        """Folders of the bridges from release `previous` to `target`, oldest first."""
        self.points = [previous, target]
        self.required = previous["images"].keys() & target["images"].keys()
        self.required = self.required - self.fitting(0, 1)
        if not self.required:
            return []
        self.source, self.targets = source, " ".join(sorted({t for t, _ in self.required}))
        history = History(source, re.compile(noncode))
        old, new = previous["upstream"], target["upstream"]
        if not history.contains(new, old):
            raise NoChain(f"the previous release's upstream {old[:9]} is not an ancestor of {new[:9]}")
        numbers: dict[str, int] = {}

        def between(lo: int, hi: int, inside_merges: bool) -> list[int]:
            found = history.between(self.points[lo]["upstream"], self.points[hi]["upstream"], inside_merges)
            for sha in found:
                if sha not in numbers:
                    numbers[sha] = len(self.points)
                    self.points.append({"name": f"upstream {sha[:9]}", "upstream": sha})
            return [numbers[sha] for sha in found]

        print(f"{len(between(0, 1, False))} upstream commits to choose bridges from, "
              f"{len(between(0, 1, True))} with those inside merges", flush=True)
        chain = search(0, 1, self.required, self.fitting, self.build, between,
                       lambda i: self.points[i]["name"], warning)
        return [self.points[i]["folder"] for i in chain]


def warning(text: str) -> None:
    print(f"::warning::{text}", flush=True)


def run(cmd: list[str], timeout: float, env: dict[str, str]) -> int | None:
    """Exit code, or None when it was stopped (with everything it started) after `timeout`."""
    proc = subprocess.Popen(cmd, env={**os.environ, **env}, start_new_session=True)
    try:
        return proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        return None
    finally:
        if proc.returncode is None:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait()


def set_env(path: Path, key: str, value: str) -> None:
    lines = [line for line in path.read_text().splitlines() if not line.startswith(key + "=")]
    path.write_text("\n".join([*lines, f"{key}={value}"]) + "\n")


def keep_source(out_dir: Path) -> dict[str, str]:
    """Move the release's source clone aside, where bridge builds don't delete it; its build.env."""
    env = pr.read_env(out_dir / "build.env")
    src = Path(env["SOURCE_DIR"])
    kept = src.with_name("release-source")
    if src != kept:
        shutil.rmtree(kept, ignore_errors=True)
        src.rename(kept)
        set_env(out_dir / "build.env", "SOURCE_DIR", str(kept))
    return pr.read_env(out_dir / "build.env")


def main() -> int:
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("out_dir", nargs="?", type=Path)
    group.add_argument("--release", metavar="TAG")
    args = parser.parse_args()
    folder = Path(os.environ.get("BRIDGE_DIR") or "bridges").resolve()
    shutil.rmtree(folder, ignore_errors=True)
    folder.mkdir(parents=True)
    order = folder / "ORDER"
    order.write_text("")
    motatool = os.environ.get("MOTATOOL", "motatool")
    if shutil.which(motatool) is None:
        raise SystemExit(f"{motatool} not found; bridges need it")
    bridges = Bridges(folder, motatool, int(os.environ.get("BRIDGE_MAX_BUILDS") or 16),
                      60 * float(os.environ.get("BRIDGE_MAX_MINUTES") or 90))
    try:
        if args.release:
            manifest = json.loads(pr.download(args.release, "manifest.json"))
            target, out_dir = bridges.released(manifest), folder / "release"
            subprocess.run([str(HERE / "scripts" / "ci-build.sh"), "--check-only"], check=True,
                           env={**os.environ, "UPSTREAM_REF": target["upstream"], "OUT_DIR": str(out_dir)})
        else:
            target, out_dir = bridges.built(args.out_dir), args.out_dir
        previous = pr.newest_manifest(below=target["version"])
        if previous is None:
            print("no previous release to bridge from")
            return 0
        env = keep_source(out_dir)
        found = bridges.find(bridges.released(previous), target, env["SOURCE_DIR"], env["NONCODE_RE"])
    except (NoChain, OSError, ValueError, KeyError, subprocess.SubprocessError) as err:
        warning(f"no bridge releases: {err}. Nodes on the previous release need Bluetooth DFU")
        return 1 if args.release else 0
    order.write_text("".join(f"{p}\n" for p in found))
    print(f"{len(found)} bridge release(s) to publish after {bridges.builds} build(s)" if found
          else "every delta from the previous release fits; no bridges needed")
    return 0


if __name__ == "__main__":
    sys.exit(main())
