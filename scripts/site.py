#!/usr/bin/env python3
"""Read site.toml: the settings specific to one mesh (see that file).

Usage:
  site.py check              exit 1 with the problems if site.toml is invalid
  site.py targets            print the targets to build, space-separated
  site.py upstream           print the upstream repository URL
  site.py env TARGET         print shell export lines for local_build.sh building TARGET
  site.py label              print the build label (e.g. hz)

SITE_TOML overrides the path (default: site.toml next to scripts/).
"""
from __future__ import annotations

import os
import re
import shlex
import sys
from pathlib import Path

try:
    import tomllib
except ModuleNotFoundError:            # Python < 3.11
    try:
        import tomli as tomllib        # type: ignore[no-redef]
    except ModuleNotFoundError:
        sys.exit("site.py needs Python 3.11+ (or the tomli package) to read site.toml")

HERE = Path(__file__).resolve().parent.parent
NAME = re.compile(r"[a-z][a-z0-9_]*")
LABEL = re.compile(r"[a-z]{1,8}")
FLAG = re.compile(r"-[DU][A-Za-z_][A-Za-z0-9_]*(=\S+)?")
ENV = re.compile(r"[A-Za-z0-9_]+")
CAPABILITY = re.compile(r"[a-z0-9_.]+")
KEYS = {"name", "label", "upstream", "profile", "radio", "companion", "targets"}
RADIO = ("freq", "bw", "sf", "cr")       # build flags LORA_FREQ, LORA_BW, LORA_SF, LORA_CR


class SiteError(ValueError):
    pass


def load(path: Path | None = None) -> dict:
    path = path or Path(os.environ.get("SITE_TOML") or HERE / "site.toml")
    try:
        with open(path, "rb") as f:
            site = tomllib.load(f)
    except OSError as e:
        raise SiteError(f"{path}: {e.strerror or e}") from None
    except tomllib.TOMLDecodeError as e:
        raise SiteError(f"{path}: {e}") from None
    problems = validate(site)
    if problems:
        raise SiteError(f"{path}:\n  " + "\n  ".join(problems))
    return site


def validate(site: dict) -> list[str]:
    p = []
    for key in sorted(set(site) - KEYS):
        p.append(f"unknown setting {key!r}")
    if not isinstance(site.get("name"), str) or not NAME.fullmatch(site["name"]):
        p.append("name: required, lowercase letters, digits and _ (starting with a letter)")
    if not isinstance(site.get("label"), str) or not LABEL.fullmatch(site["label"]):
        p.append("label: required, 1-8 lowercase letters")
    if "upstream" in site and not (isinstance(site["upstream"], str) and site["upstream"]):
        p.append("upstream: a repository URL")
    if "profile" in site and not (isinstance(site["profile"], str) and ENV.fullmatch(site["profile"])):
        p.append("profile: a build.sh profile name")
    radio = site.get("radio")
    if radio is not None:
        if not isinstance(radio, dict) or set(radio) != set(RADIO):
            p.append(f"radio: needs exactly {', '.join(RADIO)}")
        else:
            for k in RADIO:
                v = radio[k]
                if isinstance(v, bool) or not isinstance(v, (int, float)) or v <= 0 \
                        or (k != "freq" and not float(v).is_integer()):
                    p.append(f"radio.{k}: a positive number" + ("" if k == "freq" else ", whole"))
    p += _flags("companion.flags", (site.get("companion") or {}).get("flags", []))
    for key in sorted(set(site.get("companion") or {}) - {"flags"}):
        p.append(f"companion: unknown setting {key!r}")
    targets = site.get("targets")
    if not isinstance(targets, list) or not targets:
        p.append("targets: at least one [[targets]] entry")
        targets = []
    seen = set()
    for i, t in enumerate(targets):
        where = f"targets[{i}]"
        if not isinstance(t, dict):
            p.append(f"{where}: a table")
            continue
        for key in sorted(set(t) - {"env", "flags", "omit_capabilities"}):
            p.append(f"{where}: unknown setting {key!r}")
        env = t.get("env")
        if not isinstance(env, str) or not ENV.fullmatch(env):
            p.append(f"{where}.env: a PlatformIO environment name")
        elif env in seen:
            p.append(f"{where}.env: {env} is listed twice")
        else:
            seen.add(env)
        p += _flags(f"{where}.flags", t.get("flags", []))
        caps = t.get("omit_capabilities", [])
        if not isinstance(caps, list) or not all(isinstance(c, str) and CAPABILITY.fullmatch(c) for c in caps):
            p.append(f"{where}.omit_capabilities: a list of capability names (e.g. sensor.gps)")
    return p


def _flags(where: str, flags) -> list[str]:
    if not isinstance(flags, list) or not all(isinstance(f, str) and FLAG.fullmatch(f) for f in flags):
        return [f"{where}: a list of -DNAME[=value] / -UNAME build flags"]
    return []


def _number(v) -> str:
    return str(int(v)) if float(v).is_integer() else format(v, "g")


def build_env(site: dict, target: str) -> dict[str, str]:
    """local_build.sh's environment for building `target` (see its header)."""
    env = {"LOCAL_FW_NAME": site["name"], "LOCAL_FW_LABEL": site["label"]}
    if radio := site.get("radio"):
        env["LOCAL_RADIO_FLAGS"] = " ".join(f"-DLORA_{k.upper()}={_number(radio[k])}" for k in RADIO)
    if site.get("profile"):
        env["LOCAL_PROFILE"] = site["profile"]
    if flags := (site.get("companion") or {}).get("flags"):
        env["LOCAL_COMPANION_FLAGS"] = " ".join(flags)
    t = next((t for t in site["targets"] if t["env"] == target), None)
    if t is None:
        print(f"site.py: {target} is not in site.toml's targets; building it without target flags",
              file=sys.stderr)
        return env
    if t.get("flags"):
        env["LOCAL_TARGET_FLAGS"] = " ".join(t["flags"])
    if t.get("omit_capabilities"):
        env["MESHCORE_LOCAL_OMIT_CAPABILITIES"] = ",".join(t["omit_capabilities"])
    return env


def main(argv: list[str]) -> int:
    try:
        site = load()
    except SiteError as e:
        print(e, file=sys.stderr)
        return 1
    if argv == ["check"]:
        return 0
    if argv == ["targets"]:
        print(" ".join(t["env"] for t in site["targets"]))
        return 0
    if argv == ["upstream"]:
        print(site.get("upstream", ""))
        return 0
    if argv == ["label"]:
        print(site["label"])
        return 0
    if len(argv) == 2 and argv[0] == "env":
        for k, v in build_env(site, argv[1]).items():
            print(f"export {k}={shlex.quote(v)}")
        return 0
    print(__doc__, file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
