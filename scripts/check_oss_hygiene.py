#!/usr/bin/env python3
"""Check Git-tracked files for private paths, build artifacts, and sensitive text."""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import re
import subprocess


FORBIDDEN_PREFIXES = ("boards/local/", "work/", "out/", ".tbusos-board/")
LOCAL_README = "boards/local/README.md"
ALLOWED_BINARY = "scripts/other/running_display.png"
BINARY_NAMES = {"zimage", "vmlinux"}
BINARY_SUFFIXES = (
    ".cpio.gz", ".ext4", ".img", ".bin", ".ko", ".so", ".a", ".o", ".tar.xz", ".dtb",
)
EXECUTABLE_MAGIC = (
    b"\x7fELF", b"MZ",
    b"\xfe\xed\xfa\xce", b"\xce\xfa\xed\xfe",
    b"\xfe\xed\xfa\xcf", b"\xcf\xfa\xed\xfe",
    b"\xca\xfe\xba\xbe", b"\xbe\xba\xfe\xca",
    b"\xca\xfe\xba\xbf", b"\xbf\xba\xfe\xca",
)
USER_PATH = re.compile(r"/(?:home|Users)/[A-Za-z0-9._-]+/|(?i:C:\\Users\\)")
USER_PATH_FIXTURES = {"scripts/check_oss_hygiene.py", "tests/test_hygiene.py"}
MESSAGES = {
    "private-path": "private board or build output is tracked",
    "binary-file": "binary file is tracked",
    "user-path": "hard-coded user home path",
    "blocklist": "matched a blocklisted term",
}


def load_blocklist(paths: list[Path]) -> set[str]:
    terms = set()
    for path in paths:
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            term = line.strip()
            if term and not term.startswith("#"):
                terms.add(term.casefold())
    return terms


def tracked_paths(repo_root: Path) -> list[str]:
    result = subprocess.run(
        ["git", "-C", str(repo_root), "ls-files", "--cached", "-z"],
        check=True,
        capture_output=True,
    )
    return sorted({os.fsdecode(path) for path in result.stdout.split(b"\0") if path})


def scan_file(repo_root: Path, name: str, terms: set[str]):
    if name != LOCAL_README and (
        name == ".tbusos-board" or name.startswith(FORBIDDEN_PREFIXES)
    ):
        yield {"path": name, "rule": "private-path"}

    path = repo_root / name
    if name != ALLOWED_BINARY and (
        path.name.casefold() in BINARY_NAMES or name.casefold().endswith(BINARY_SUFFIXES)
    ):
        yield {"path": name, "rule": "binary-file"}
        return

    # Read the tracked link itself, never the file it points to.
    parent = path.parent.resolve()
    if parent != repo_root and repo_root not in parent.parents:
        raise ValueError(f"parent directory resolves outside the repository: {name!r}")
    content = os.fsencode(os.readlink(path)) if path.is_symlink() else path.read_bytes()
    if content.startswith(EXECUTABLE_MAGIC) or b"\0" in content:
        if name != ALLOWED_BINARY:
            yield {"path": name, "rule": "binary-file"}
        return

    for lineno, line in enumerate(content.decode("utf-8", errors="replace").splitlines(), 1):
        if name not in USER_PATH_FIXTURES and USER_PATH.search(line):
            yield {"path": name, "line": lineno, "rule": "user-path"}

        if name == LOCAL_README and line.startswith("| `hygiene-blocklist.txt` |"):
            line = line.replace("`hygiene-blocklist.txt`", "")
        folded = line.casefold()
        if any(term in folded for term in terms):
            yield {"path": name, "line": lineno, "rule": "blocklist"}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--blocklist", type=Path, action="append", default=[])
    parser.add_argument("--strict", action="store_true", help="enforce all checks (the default)")
    parser.add_argument("--json", action="store_true", help="emit a JSON report")
    args = parser.parse_args(argv)

    repo_root = args.repo_root.resolve()
    violations = []
    errors = []
    try:
        paths = tracked_paths(repo_root)
        local_lists = sorted((repo_root / "boards" / "local").glob("*/hygiene-blocklist.txt"))
        terms = load_blocklist(args.blocklist + local_lists)
    except subprocess.CalledProcessError as exc:
        errors.append(exc.stderr.decode(errors="replace").strip() or str(exc))
    except (OSError, UnicodeError) as exc:
        errors.append(str(exc))
    else:
        for name in paths:
            try:
                violations.extend(scan_file(repo_root, name, terms))
            except (OSError, ValueError) as exc:
                errors.append(str(exc))

    ok = not violations and not errors
    if args.json:
        print(json.dumps({"ok": ok, "violations": violations, "errors": errors}))
    else:
        for item in violations:
            location = repr(item["path"])
            if "line" in item:
                location += f":{item['line']}"
            print(f"{location}: {MESSAGES[item['rule']]}")
        for error in errors:
            print(f"Scan error: {error}")
        print(f"OSS hygiene: {len(violations)} violation(s), {len(errors)} scan error(s).")
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
