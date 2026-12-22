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

The search bisects the first-parent upstream commits that contain the previous release's
and change firmware code. If two
neighbouring commits still don't fit, no bridge can help and it names the commit. An image
variant that is stuck this way is dropped (with a warning) while another can still go on.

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


def search(last: int, required: set[Key], fitting, build, name=str, warn=print) -> list[int]:
    """The points to publish between point 0 (the previous release) and `last` (the new
    one), in order: the fewest of those it built that link the two.

    fitting(i, j) -> the keys whose delta from point i to point j fits.
    build(i) makes point i's images; raises BuildFailed when it can't, NoChain to give up.
    """
    required = set(required)
    built, broken, cache = {0, last}, set(), {}

    def fits(i: int, j: int) -> bool:
        if (i, j) not in cache:
            cache[i, j] = set(fitting(i, j))
        return required <= cache[i, j]

    todo = [(0, last)]
    while todo:
        lo, hi = todo.pop()
        if fits(lo, hi):
            continue
        between = [i for i in range(lo + 1, hi) if i not in broken]
        if not between:
            stuck = required - cache[lo, hi]
            why = (f"the delta from {name(lo)} to {name(hi)} is too big for "
                   + ", ".join(" ".join(k) for k in sorted(stuck)))
            why += (f" and none of the {hi - lo - 1} commit(s) in between could be built" if hi - lo > 1
                    else ", with no commit in between to build")
            if stuck == required:
                raise NoChain(why)
            warn(f"{why}; going on without")
            required -= stuck
            continue
        mid = min(between, key=lambda i: abs(2 * i - lo - hi))
        try:
            build(mid)
        except BuildFailed as err:
            warn(f"{name(mid)} can't be a bridge: {err}")
            broken.add(mid)
            todo.append((lo, hi))
            continue
        built.add(mid)
        todo += [(mid, hi), (lo, mid)]

    # Fewest hops. The collector goes to the farthest release that fits each time; in a
    # shortest chain only the next one does, so it takes exactly this chain.
    points, back, queue = sorted(built), {0: None}, [0]
    while last not in back:
        i = queue.pop(0)
        for j in reversed([p for p in points if p > i and p not in back]):
            if fits(i, j):
                back[j] = i
                queue.append(j)
    chain, at = [], back[last]
    while at:
        chain.insert(0, at)
        at = back[at]
    return chain


def candidates(src: str, old: str, new: str, noncode: re.Pattern) -> list[str]:
    """Upstream commits strictly between old and new, oldest first, that change firmware code."""
    if pr.git(src, "merge-base", "--is-ancestor", old, new).returncode != 0:
        raise NoChain(f"the previous release's upstream {old[:9]} is not an ancestor of {new[:9]}")
    # The first-parent line, from where it contains old. Not both options in one call: that
    # finds nothing when old was merged in from a side branch, off the first-parent line.
    line = pr.git(src, "rev-list", "--first-parent", "--reverse", f"{old}..{new}")
    after = pr.git(src, "rev-list", "--ancestry-path", f"{old}..{new}")
    line.check_returncode()
    after.check_returncode()
    contain_old = set(after.stdout.split())
    commits, before = [], old
    for sha in (c for c in line.stdout.split() if c in contain_old):
        diff = pr.git(src, "diff", "--name-only", "--no-renames", before, sha)
        diff.check_returncode()
        before = sha
        if sha != new and any(not noncode.fullmatch(f) for f in diff.stdout.splitlines()):
            commits.append(sha)
    return commits


def images(manifest: dict) -> dict[Key, dict]:
    """The delta bases of a manifest."""
    return {(target, a.get("variant", "")): a for target, info in manifest["targets"].items()
            for a in info["artifacts"] if "base_hash" in a}


class Bridges:
    def __init__(self, folder: Path, motatool: str, max_builds: int, max_seconds: float):
        self.folder, self.motatool, self.max_builds = folder, motatool, max_builds
        self.deadline = time.monotonic() + max_seconds
        self.points: list[dict] = []    # {name, version, upstream, images: {Key: hex path}, folder}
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

    def build(self, i: int) -> None:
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
        low, key, high = (pr.version_key(v) for v in (self.points[0]["version"], done["version"],
                                                      self.points[-1]["version"]))
        if key is None or not low < key < high:
            # Releases are ordered by version: it wouldn't sort in between.
            raise BuildFailed(f"its version {done['version'] or '(none)'} isn't between the two releases'")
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
        between = candidates(source, previous["upstream"], target["upstream"], re.compile(noncode))
        self.points = [previous, *({"name": f"upstream {c[:9]}", "upstream": c} for c in between), target]
        print(f"{len(between)} upstream commits to choose bridges from", flush=True)
        chain = search(len(self.points) - 1, self.required, self.fitting, self.build,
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
