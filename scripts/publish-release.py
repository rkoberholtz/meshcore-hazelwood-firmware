#!/usr/bin/env python3
"""Turn a ci-build.sh output folder into a Gitea release.

For every nRF52 .uf2 it writes the matching .hex delta base (trimmed to the
EndF trailer, as LoRa OTA deltas need) and records its base_hash. All
artifacts and a manifest.json describing them are attached to one release.

Releases are ordered by firmware version (v1.19.0.1-hz.111.1: version, upstream
commits since its tag, local commits), not publish date, so a bridge release
built later from an older upstream commit sorts between the releases it
bridges. "Previous release" below means the highest version under this one.

Before publishing it builds, with motatool, the in-place delta from the previous
release's image of the same target and variant to each new .hex, and records
in the manifest and the release notes whether it fits LoRa OTA. A node can
only reach a release over LoRa through a chain of deltas that fit, so one that
doesn't means nodes on the previous release need Bluetooth DFU. It is reported
as a warning; the release is still published.

A release is published only when it is complete: it stays a draft until every asset is
uploaded. A draft doesn't count as a release here (or in MeshCore Collector), so after a
failure the next run deletes it and starts that release again.

Usage:
  publish-release.py OUT_DIR --manifest-only     write manifest.json and .hex files
  publish-release.py OUT_DIR --publish           also create the release
  publish-release.py --exists TAG                exit 0 if the release exists, 1 if not
  publish-release.py --unchanged FINGERPRINT     exit 0 if the newest (highest version) release has this
                                                 code fingerprint (ci-build.sh), 1 if not
  publish-release.py --behind SRC COMMIT         exit 0 if COMMIT would move upstream backwards
                                                 (the newest release's upstream commit isn't
                                                 an ancestor of it), 1 if not

Publishes to Gitea or GitHub releases (RELEASE_FORGE=gitea|github; default gitea
when any GITEA_* variable is set, since Gitea Actions also sets GITHUB_*):
  Gitea:  GITEA_SERVER_URL, GITEA_REPOSITORY, GITEA_TOKEN
  GitHub: GITHUB_REPOSITORY, GITHUB_TOKEN, GITHUB_API_URL (default https://api.github.com)
and MOTATOOL (default: motatool on PATH).
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import struct
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
MAX_CHANGES = 100     # commits listed per section of the release notes
UF2_MAGIC = (0x0A324655, 0x9E5D5157)
UF2_NOT_MAIN_FLASH = 0x00000001
ENDF_TRAILER = 56
# motatool's error when an in-place delta doesn't fit the node's flash (the same
# string MeshCore Collector (meshcore-collector) looks for).
TOO_BIG = "exceeds the authenticated staging span"
# -<label>.U.L: the label is site.toml's (hz here), 1-8 lowercase letters.
VERSION = re.compile(r"v?(\d+(?:\.\d+)*)(?:-[a-z]{1,8}\.(\d+)(?:\.(\d+))?)?")


def version_key(label: str) -> tuple | None:
    """Sort key for a firmware version label, or None if it isn't one."""
    m = VERSION.match(label or "")
    if not m:
        return None
    nums = tuple(int(x) for x in m[1].split("."))
    return (nums + (0,) * (6 - len(nums)))[:6] + (int(m[2] or 0), int(m[3] or 0))


def release_order(rel: dict) -> tuple:
    """Sort key, oldest first: the firmware version publish() puts first in the release
    name, then publish time and id. Releases without a readable version sort first.
    Not created_at alone: releases from one tag push can share it; the id breaks ties."""
    key = version_key((rel.get("name") or "").split(" ")[0])
    return ((1, key) if key else (0, ()), rel.get("published_at") or rel.get("created_at", ""), rel.get("id", 0))


def target_id(env: str) -> str:
    # Same as build.sh / motatool: sha256(env name), first 4 bytes little-endian.
    return "0x%08X" % int.from_bytes(hashlib.sha256(env.encode()).digest()[:4], "little")


def uf2_to_hex(uf2: Path, hex_path: Path) -> tuple[int, str]:
    """Write a trimmed Intel HEX image; return (body_len, base_hash)."""
    from intelhex import IntelHex

    data = uf2.read_bytes()
    ih = IntelHex()
    for off in range(0, len(data), 512):
        block = data[off:off + 512]
        m0, m1, flags, addr, size = struct.unpack("<IIIII", block[:20])
        if (m0, m1) != UF2_MAGIC:
            raise ValueError(f"{uf2}: bad UF2 block at {off}")
        if not flags & UF2_NOT_MAIN_FLASH:
            ih.puts(addr, block[32:32 + size])
    image = ih.tobinstr()
    endf = image.rfind(b"EndF")
    if endf < 0:
        raise ValueError(f"{uf2}: no EndF trailer")
    out = IntelHex()
    out.puts(ih.minaddr(), image[:endf + ENDF_TRAILER])
    out.write_hex_file(str(hex_path))
    return endf, hashlib.sha256(image[:endf]).hexdigest()[:16].upper()


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def read_env(path: Path) -> dict[str, str]:
    values = {}
    for line in path.read_text().splitlines():
        if "=" in line:
            key, value = line.split("=", 1)
            values[key] = value
    return values


def build_manifest(out_dir: Path) -> tuple[dict, list[Path]]:
    env = read_env(out_dir / "build.env")
    manifest = {
        "schema": 1,
        "release_tag": env["RELEASE_TAG"],
        "firmware_version": env.get("FIRMWARE_VERSION", ""),
        "upstream_commit": env["UPSTREAM_COMMIT"],
        "source_commit": env["SOURCE_COMMIT"],
        "code_fingerprint": env.get("CODE_FINGERPRINT", ""),
        # So the next release can say which patches changed.
        "patches": {p.name: sha256_file(p) for p in sorted((HERE / "patches").glob("*.patch"))},
        "built_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "targets": {},
    }
    assets: list[Path] = []
    for target in env["TARGETS"].split():
        folder = out_dir / target
        bases = {uf2.with_suffix(".hex").name: uf2_to_hex(uf2, uf2.with_suffix(".hex"))
                 for uf2 in sorted(folder.glob("*.uf2"))}
        artifacts = []
        for path in sorted(p for p in folder.iterdir() if p.is_file()):
            entry = {"file": path.name, "size": path.stat().st_size, "sha256": sha256_file(path)}
            for variant in ("full-ota", "reduced-ota"):
                if f"-{variant}-" in path.name:
                    entry["variant"] = variant
            if path.name in bases:
                body_len, base_hash = bases[path.name]
                entry.update(body_len=body_len, base_hash=base_hash)
            artifacts.append(entry)
            assets.append(path)
        manifest["targets"][target] = {"target_id": target_id(target), "artifacts": artifacts}
    path = out_dir / "manifest.json"
    path.write_text(json.dumps(manifest, indent=2) + "\n")
    return manifest, [path] + assets


def forge() -> str:
    name = os.environ.get("RELEASE_FORGE") or (
        "gitea" if any(k.startswith("GITEA_") for k in os.environ) else "github")
    if name not in ("gitea", "github"):
        raise SystemExit(f"RELEASE_FORGE={name}: use gitea or github")
    return name


def repo() -> str:
    return os.environ["GITEA_REPOSITORY" if forge() == "gitea" else "GITHUB_REPOSITORY"]


def _authorize(req: urllib.request.Request) -> None:
    if forge() == "gitea":
        req.add_header("Authorization", "token " + os.environ["GITEA_TOKEN"])
    else:
        # Unredirected: GitHub sends asset downloads to a signed storage URL on another
        # host, which refuses a second form of authentication and mustn't get the token.
        req.add_unredirected_header("Authorization", "Bearer " + os.environ["GITHUB_TOKEN"])
        req.add_header("X-GitHub-Api-Version", "2022-11-28")


def api(method: str, path: str, body: bytes | None = None, content_type: str = "application/json"):
    """A forge API call; `path` is relative to the API root, or a full URL."""
    if path.startswith("https://") or path.startswith("http://"):
        url = path
    elif forge() == "gitea":
        url = os.environ["GITEA_SERVER_URL"].rstrip("/") + "/api/v1" + path
    else:
        url = os.environ.get("GITHUB_API_URL", "https://api.github.com").rstrip("/") + path
    req = urllib.request.Request(url, data=body, method=method)
    _authorize(req)
    req.add_header("Accept", "application/json")
    if body is not None:
        req.add_header("Content-Type", content_type)
    with urllib.request.urlopen(req, timeout=300) as resp:
        raw = resp.read()
        return json.loads(raw) if raw else None


def get_release(tag: str) -> dict | None:
    try:
        return api("GET", f"/repos/{repo()}/releases/tags/{urllib.parse.quote(tag)}")
    except urllib.error.HTTPError as err:
        if err.code == 404:
            return None
        raise


def release_exists(tag: str) -> bool:
    """Whether the release is published. A draft isn't: Gitea finds those by tag too."""
    release = get_release(tag)
    return release is not None and not release.get("draft")


def recent_releases() -> list[dict]:
    """The 50 most recent releases and drafts."""
    per_page = "limit" if forge() == "gitea" else "per_page"
    return api("GET", f"/repos/{repo()}/releases?{per_page}=50")


def list_releases() -> list[dict]:
    """The 50 most recent releases, drafts left out."""
    return [r for r in recent_releases() if not r.get("draft")]


def delete_drafts(tag: str) -> None:
    """Remove what a failed publish of this release left behind. Published releases stay."""
    for r in recent_releases():
        if r.get("draft") and r["tag_name"] == tag:
            print(f"deleting the unfinished draft of {tag}")
            api("DELETE", f"/repos/{repo()}/releases/{r['id']}")


def newest_manifest(below: str = "") -> dict | None:
    """manifest.json of the highest-version release, or of the highest below version
    `below` when that is a readable version. None if there is none."""
    releases = list_releases()
    if (limit := version_key(below)) is not None:
        releases = [r for r in releases if (k := release_order(r)[0])[0] and k[1] < limit]
    if not releases:
        return None
    newest = max(releases, key=release_order)
    if not any(a["name"] == "manifest.json" for a in newest.get("assets", [])):
        return None
    return json.loads(download(newest["tag_name"], "manifest.json"))


def download(tag: str, name: str) -> bytes:
    """A release asset's bytes."""
    if forge() == "gitea":
        url = (os.environ["GITEA_SERVER_URL"].rstrip("/") + f"/{repo()}/releases/download/"
               + urllib.parse.quote(tag) + "/" + urllib.parse.quote(name))
        req = urllib.request.Request(url)
    else:
        # The API asset URL works for private repositories too; it redirects to storage.
        release = get_release(tag)
        asset = next((a for a in (release or {}).get("assets", []) if a["name"] == name), None)
        if asset is None:
            raise FileNotFoundError(f"release {tag} has no asset {name}")
        req = urllib.request.Request(asset["url"])
        req.add_header("Accept", "application/octet-stream")
    _authorize(req)
    with urllib.request.urlopen(req, timeout=300) as resp:
        return resp.read()


def delta_check(manifest: dict, out_dir: Path, prev: dict | None, motatool: str) -> list[str]:
    """Record on each new .hex artifact whether the in-place delta from the previous
    release's image of the same target and variant fits LoRa OTA. Returns warnings.

    Sets artifact["delta_from_previous"] = {tag, base_hash, status, ...}, status one of
    fits (with bytes), too_big, same (identical image) or error (with message). Artifacts
    the previous release has no image for get nothing."""
    warnings: list[str] = []
    if prev is None:
        return warnings
    prev_tag = prev.get("release_tag", "")
    with tempfile.TemporaryDirectory() as tmp:
        for target, info in manifest["targets"].items():
            old_info = prev.get("targets", {}).get(target, {})
            for a in info["artifacts"]:
                if "base_hash" not in a:
                    continue
                old = next((o for o in old_info.get("artifacts", [])
                            if "base_hash" in o and o.get("variant") == a.get("variant")), None)
                if old is None:
                    continue
                res: dict = {"tag": prev_tag, "base_hash": old["base_hash"]}
                a["delta_from_previous"] = res
                if old["base_hash"] == a["base_hash"]:
                    res["status"] = "same"
                    continue
                label = f"{target} {a.get('variant') or a['file']}"
                try:
                    base = Path(tmp) / f"{old['base_hash']}.hex"
                    base.write_bytes(download(prev_tag, old["file"]))
                    out = Path(tmp) / f"{old['base_hash']}_to_{a['base_hash']}.mota"
                    proc = subprocess.run(
                        [motatool, "build", "--base", str(base), "--fw", str(out_dir / target / a["file"]),
                         "--patch-type", "in-place", "--out", str(out)],
                        capture_output=True, text=True, timeout=600)
                except (OSError, urllib.error.URLError, subprocess.TimeoutExpired) as err:
                    res.update(status="error", message=str(err) or type(err).__name__)
                    warnings.append(f"{label}: can't check the delta from {prev_tag}: {res['message']}")
                    continue
                text = (proc.stdout + proc.stderr).strip()
                if proc.returncode == 0:
                    res.update(status="fits", bytes=out.stat().st_size)
                    print(f"{label}: LoRa delta from {prev_tag} is {res['bytes']} B")
                elif TOO_BIG in text:
                    res.update(status="too_big", message=text.splitlines()[-1])
                    warnings.append(f"{label}: the delta from {prev_tag} is too big for LoRa OTA; nodes "
                                    f"on {prev_tag} need Bluetooth DFU (or a release in between): {res['message']}")
                else:
                    res.update(status="error",
                               message=text.splitlines()[-1] if text else f"motatool exit {proc.returncode}")
                    warnings.append(f"{label}: can't check the delta from {prev_tag}: {res['message']}")
    return warnings


def delta_note(a: dict) -> str:
    """Release-notes text for an artifact's delta_from_previous, or ""."""
    d = a.get("delta_from_previous")
    if not d:
        return ""
    if d["status"] == "fits":
        return f"; LoRa delta from {d['tag']}: {d['bytes']} B"
    if d["status"] == "same":
        return f"; same image as {d['tag']}"
    if d["status"] == "too_big":
        return f"; **delta from {d['tag']} too big for LoRa OTA: Bluetooth DFU needed**"
    return f"; delta from {d['tag']} not checked ({d['message']})"


def newest_fingerprint() -> str | None:
    """code_fingerprint of the newest release, or None if it has none."""
    manifest = newest_manifest()
    if manifest is None:
        return None
    print(f"newest release {manifest.get('release_tag')}: code fingerprint "
          f"{manifest.get('code_fingerprint') or 'none'}")
    return manifest.get("code_fingerprint") or None


def git(src: str, *args: str) -> subprocess.CompletedProcess:
    return subprocess.run(["git", "-C", src, *args], capture_output=True, text=True)


def upstream_behind(src: str, new: str) -> bool:
    """True if building upstream `new` would go back past the newest release's upstream.

    Keeps -hz.U increasing when the upstream ref moves to an older commit, e.g.
    the latest full release while the newest build came from a pre-release.
    """
    manifest = newest_manifest()
    old = (manifest or {}).get("upstream_commit")
    if not old:
        return False
    result = git(src, "merge-base", "--is-ancestor", old, new)
    if result.returncode == 0:
        return False
    if result.returncode == 1:
        print(f"newest release {manifest.get('release_tag')} is built on upstream {old[:9]}, "
              f"which {new[:9]} doesn't contain")
        return True
    # The old commit is missing from the clone (history rewritten?): don't block.
    print(f"warning: can't compare upstream {old[:9]} with {new[:9]}: {result.stderr.strip()}")
    return False


def upstream_commits(src: str, old: str, new: str, noncode: re.Pattern) -> list[tuple[str, str, bool]]:
    """(commit, subject, touches firmware code) for each non-merge commit old..new, newest first."""
    out = git(src, "log", "--no-merges", "--name-only", "--format=%x00%H%x09%s", f"{old}..{new}")
    out.check_returncode()
    commits = []
    for record in out.stdout.split("\0")[1:]:
        head, _, files = record.partition("\n")
        sha, _, subject = head.partition("\t")
        paths = [f for f in files.splitlines() if f]
        commits.append((sha, subject, any(not noncode.fullmatch(f) for f in paths)))
    return commits


def changes_section(manifest: dict, env: dict[str, str], prev: dict | None) -> list[str]:
    """Release-notes lines: upstream commits and patch changes since the previous release."""
    if prev is None:
        return ["### Changes", "", "First release.", ""]
    lines = [f"### Changes since {prev.get('firmware_version', '')} ({prev.get('release_tag', '')})", ""]
    web = env.get("UPSTREAM_URL", "").removesuffix(".git")
    old, new = prev.get("upstream_commit", ""), manifest["upstream_commit"]
    src = env.get("SOURCE_DIR", "")

    def link(sha: str) -> str:
        return f"[`{sha[:9]}`]({web}/commit/{sha})" if web.startswith("https://") else f"`{sha[:9]}`"

    if old == new:
        lines += ["No upstream changes.", ""]
    elif not (src and old and git(src, "merge-base", "--is-ancestor", old, new).returncode == 0):
        lines += [f"Upstream `{old[:9]}` is not an ancestor of `{new[:9]}` (history rewritten?); "
                  "commits can't be listed.", ""]
    else:
        commits = upstream_commits(src, old, new, re.compile(env["NONCODE_RE"]))
        for title, code in (("Code and build files", True), ("Docs, tests and CI only", False)):
            group = [c for c in commits if c[2] == code]
            if not group:
                continue
            lines.append(f"**{title}** ({len(group)})")
            lines += [f"- {link(sha)} {subject}" for sha, subject, _ in group[:MAX_CHANGES]]
            if len(group) > MAX_CHANGES:
                lines.append(f"- … and {len(group) - MAX_CHANGES} more")
            lines.append("")
    if web.startswith("https://") and old and old != new:
        lines += [f"[Full upstream diff]({web}/compare/{old}...{new})", ""]

    if "patches" in prev:
        before, after = prev["patches"], manifest["patches"]
        notes = ([f"added `{n}`" for n in after if n not in before]
                 + [f"changed `{n}`" for n in after if n in before and before[n] != after[n]]
                 + [f"removed `{n}`" for n in before if n not in after])
        lines += ["**Hazelwood patches:** " + ("; ".join(notes) if notes else "unchanged"), ""]
    return lines


def upload(release: dict, path: Path) -> None:
    name = urllib.parse.quote(path.name)
    if forge() == "github":
        # GitHub takes the raw bytes at the release's upload_url ("...assets{?name,label}").
        url = release["upload_url"].split("{", 1)[0] + f"?name={name}"
        api("POST", url, path.read_bytes(), "application/octet-stream")
        return
    boundary = uuid.uuid4().hex
    body = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"attachment\"; "
            f"filename=\"{path.name}\"\r\nContent-Type: application/octet-stream\r\n\r\n").encode()
    body += path.read_bytes() + f"\r\n--{boundary}--\r\n".encode()
    api("POST", f"/repos/{repo()}/releases/{release['id']}/assets?name={name}", body,
        f"multipart/form-data; boundary={boundary}")


def publish(manifest: dict, assets: list[Path], env: dict[str, str], out_dir: Path) -> None:
    tag = manifest["release_tag"]
    if release_exists(tag):
        print(f"release {tag} already exists; nothing to do")
        return
    motatool = os.environ.get("MOTATOOL", "motatool")
    if shutil.which(motatool) is None:   # a broken install must not pass as "not checked"
        raise SystemExit(f"{motatool} not found; the delta-fit check needs it")
    prev = newest_manifest(below=manifest["firmware_version"])
    for warning in delta_check(manifest, out_dir, prev, motatool):
        print(f"::warning::{warning}")
    (out_dir / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    lines = [f"Firmware **{manifest['firmware_version']}**", "",
             f"- upstream: `{manifest['upstream_commit']}`",
             f"- source (upstream + patches): `{manifest['source_commit']}`",
             f"- code fingerprint: `{manifest['code_fingerprint'] or 'none'}`", ""]
    if not env.get("UPSTREAM_TAG"):
        lines[-1:-1] = ["- built from a chosen upstream commit, not an upstream release "
                        "(e.g. a bridge between two releases for LoRa OTA)"]
    for target, info in manifest["targets"].items():
        lines.append(f"**{target}** (OTA target {info['target_id']})")
        for a in info["artifacts"]:
            if "base_hash" in a:
                lines.append(f"- {a.get('variant', '')} base_hash `{a['base_hash']}` ({a['body_len']} B)"
                             + delta_note(a))
        lines.append("")
    lines += changes_section(manifest, env, prev)
    payload = {
        "tag_name": tag,
        "name": f"{manifest['firmware_version']} ({tag})",
        "body": "\n".join(lines),
        "draft": True,      # until every asset is there
        "prerelease": False,
    }
    if os.environ.get("GITHUB_SHA"):
        payload["target_commitish"] = os.environ["GITHUB_SHA"]
    delete_drafts(tag)
    release = api("POST", f"/repos/{repo()}/releases", json.dumps(payload).encode())
    for path in assets:
        print(f"uploading {path.name}")
        upload(release, path)
    api("PATCH", f"/repos/{repo()}/releases/{release['id']}", json.dumps({"draft": False}).encode())
    print(f"published {tag}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("out_dir", nargs="?", type=Path)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--manifest-only", action="store_true")
    mode.add_argument("--publish", action="store_true")
    mode.add_argument("--exists", metavar="TAG")
    mode.add_argument("--unchanged", metavar="FINGERPRINT")
    mode.add_argument("--behind", nargs=2, metavar=("SRC", "COMMIT"))
    args = parser.parse_args()
    if args.exists:
        return 0 if release_exists(args.exists) else 1
    if args.behind:
        return 0 if upstream_behind(*args.behind) else 1
    if args.unchanged is not None:
        return 0 if args.unchanged and newest_fingerprint() == args.unchanged else 1
    if args.out_dir is None:
        parser.error("OUT_DIR is required")
    manifest, assets = build_manifest(args.out_dir)
    print(json.dumps({t: [a for a in i["artifacts"] if "base_hash" in a]
                      for t, i in manifest["targets"].items()}, indent=2))
    if args.publish:
        publish(manifest, assets, read_env(args.out_dir / "build.env"), args.out_dir)
    return 0


if __name__ == "__main__":
    sys.exit(main())
