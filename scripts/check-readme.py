#!/usr/bin/env python3
"""Fail when README.md's "Changes to upstream" section is out of date with patches/.

The section ends with a comment listing each patch and a fingerprint of its
added and removed lines. Re-exporting a patch after a rebase keeps its
fingerprint; changing what it does doesn't.
"""
import hashlib
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent


def fingerprint(patch):
    diff = patch.read_bytes().partition(b"\ndiff --git ")[2]
    changed = [line for line in diff.splitlines() if line[:1] in (b"+", b"-")]
    return hashlib.sha256(b"\n".join(changed)).hexdigest()[:12]


expected = {p.name: fingerprint(p) for p in sorted((HERE / "patches").glob("*.patch"))}
block = re.search(r"<!-- documented patches.*?\n(.*?)-->", (HERE / "README.md").read_text(), re.S)
documented = dict(line.split() for line in block[1].splitlines() if line.strip()) if block else {}

if documented != expected:
    for name in sorted(expected.keys() | documented.keys()):
        if expected.get(name) != documented.get(name):
            state = "removed" if name not in expected else "changed" if name in documented else "not documented"
            print(f"{name}: {state}", file=sys.stderr)
    print('\nUpdate "Changes to upstream" in README.md, then set its patch list to:\n', file=sys.stderr)
    for name, value in expected.items():
        print(f"{name} {value}", file=sys.stderr)
    sys.exit(1)
