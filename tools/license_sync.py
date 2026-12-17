#!/usr/bin/env python3
"""Keep Rulespec crate and Python-package license/NOTICE files in sync with root texts.

Replaces fragile cross-directory symlinks (which escape Hatchling sdists under
PEP 706 and silently degrade to path-string stubs on Windows core.symlinks=false)
with regular tracked copies verified in CI.

Usage:
  python3 tools/license_sync.py --check
  python3 tools/license_sync.py --write
  python3 tools/license_sync.py --check-wheel <wheel> --expected-expression <spdx> --expected-files <f1,f2>
"""

from __future__ import annotations

import argparse
import sys
import tarfile
import tempfile
import tomllib
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

DUAL_CRATES = frozenset({"rkaf", "rkaf-validate", "rkaf-validate-cli"})
DUAL_EXPRESSION = "Apache-2.0 AND CC-BY-4.0"
CODE_EXPRESSION = "Apache-2.0"

APACHE_ONLY_NOTICE_CRATE = (
    "Rulespec\n"
    "Copyright (c) 2026 Formspec Labs LLC\n\n"
    "Licensed under the Apache License, Version 2.0 (LICENSE).\n"
).encode("utf-8")

APACHE_ONLY_NOTICE_PYTHON = (
    "Rulespec\n"
    "Copyright (c) 2026 Formspec Labs LLC\n\n"
    "Licensed under the Apache License, Version 2.0 (LICENSE-CODE).\n"
).encode("utf-8")


def _root_bytes(name: str) -> bytes:
    path = ROOT / name
    if not path.is_file() or path.is_symlink():
        raise SystemExit(f"setup: root {name} missing or symlinked")
    return path.read_bytes()


def _expected_map() -> dict[Path, bytes]:
    root_license = _root_bytes("LICENSE")
    root_code = _root_bytes("LICENSE-CODE")
    root_spec = _root_bytes("LICENSE-SPEC")
    root_notice = _root_bytes("NOTICE")

    cargo_workspace = tomllib.loads((ROOT / "crates/Cargo.toml").read_text(encoding="utf-8"))
    members = cargo_workspace["workspace"]["members"]

    expected: dict[Path, bytes] = {}
    for member in members:
        cdir = ROOT / "crates" / member
        if member in DUAL_CRATES:
            expected[cdir / "LICENSE"] = root_license
            expected[cdir / "LICENSE-CODE"] = root_code
            expected[cdir / "LICENSE-SPEC"] = root_spec
            expected[cdir / "NOTICE"] = root_notice
        else:
            expected[cdir / "LICENSE"] = root_code
            expected[cdir / "NOTICE"] = APACHE_ONLY_NOTICE_CRATE

    for pkg in ("rulespec-artifacts", "rulespec-extrapolator"):
        pdir = ROOT / "packages" / pkg
        expected[pdir / "LICENSE"] = root_license
        expected[pdir / "LICENSE-CODE"] = root_code
        expected[pdir / "LICENSE-SPEC"] = root_spec
        expected[pdir / "NOTICE"] = root_notice

    proj = ROOT / "packages" / "rulespec-projection"
    expected[proj / "LICENSE-CODE"] = root_code
    expected[proj / "NOTICE"] = APACHE_ONLY_NOTICE_PYTHON
    return expected


def check_manifests() -> list[str]:
    errors: list[str] = []
    ws = tomllib.loads((ROOT / "crates/Cargo.toml").read_text(encoding="utf-8"))
    ws_pkg = ws["workspace"]["package"]
    if ws_pkg.get("repository") != "https://github.com/Formspec-Labs/rulespec":
        errors.append(
            f"crates/Cargo.toml repository={ws_pkg.get('repository')!r}; expected 'https://github.com/Formspec-Labs/rulespec'"
        )
    if ws_pkg.get("license") != CODE_EXPRESSION:
        errors.append(f"crates/Cargo.toml workspace.package.license={ws_pkg.get('license')!r}; expected {CODE_EXPRESSION!r}")

    for member in ws["workspace"]["members"]:
        cpath = ROOT / "crates" / member / "Cargo.toml"
        pkg = tomllib.loads(cpath.read_text(encoding="utf-8"))["package"]
        lic = pkg.get("license")
        if member in DUAL_CRATES:
            if lic != DUAL_EXPRESSION:
                errors.append(f"crates/{member}/Cargo.toml license={lic!r}; expected {DUAL_EXPRESSION!r}")
        else:
            if lic != {"workspace": True} and lic != CODE_EXPRESSION:
                errors.append(f"crates/{member}/Cargo.toml license={lic!r}; expected workspace or {CODE_EXPRESSION!r}")

    py_expectations = {
        ROOT / "pyproject.toml": (DUAL_EXPRESSION, ["LICENSE", "LICENSE-CODE", "LICENSE-SPEC", "NOTICE"]),
        ROOT / "packages/rulespec-artifacts/pyproject.toml": (
            DUAL_EXPRESSION,
            ["LICENSE", "LICENSE-CODE", "LICENSE-SPEC", "NOTICE"],
        ),
        ROOT / "packages/rulespec-extrapolator/pyproject.toml": (
            DUAL_EXPRESSION,
            ["LICENSE", "LICENSE-CODE", "LICENSE-SPEC", "NOTICE"],
        ),
        ROOT / "packages/rulespec-projection/pyproject.toml": (
            CODE_EXPRESSION,
            ["LICENSE-CODE", "NOTICE"],
        ),
    }
    for ppath, (exp_expr, exp_files) in py_expectations.items():
        proj = tomllib.loads(ppath.read_text(encoding="utf-8"))["project"]
        if proj.get("license") != exp_expr:
            errors.append(f"{ppath.relative_to(ROOT)} license={proj.get('license')!r}; expected {exp_expr!r}")
        if proj.get("license-files") != exp_files:
            errors.append(f"{ppath.relative_to(ROOT)} license-files={proj.get('license-files')!r}; expected {exp_files!r}")

    evaluator = (ROOT / "tools/package_case_evaluator.sh").read_text(encoding="utf-8")
    for token in ("LICENSE LICENSE-CODE LICENSE-SPEC NOTICE VERSION",):
        if evaluator.count(token) < 2:
            errors.append(
                f"tools/package_case_evaluator.sh must include {token!r} in both git archive and release tarball cp"
            )
    return errors


def check_wheel(wheel_path: Path, expected_expr: str, expected_files: list[str]) -> int:
    errors: list[str] = []
    if not wheel_path.is_file():
        print(f"wheel check failed: missing {wheel_path}", file=sys.stderr)
        return 1
    with zipfile.ZipFile(wheel_path) as zf:
        names = zf.namelist()
        meta_names = [n for n in names if n.endswith(".dist-info/METADATA")]
        if len(meta_names) != 1:
            errors.append(f"{wheel_path.name}: expected 1 METADATA, found {meta_names}")
            meta = ""
        else:
            meta = zf.read(meta_names[0]).decode("utf-8")
        if f"License-Expression: {expected_expr}\n" not in meta:
            errors.append(f"{wheel_path.name}: missing 'License-Expression: {expected_expr}'")
        for fname in expected_files:
            if f"License-File: {fname}\n" not in meta:
                errors.append(f"{wheel_path.name}: missing 'License-File: {fname}'")
            lic_entries = [n for n in names if n.endswith(f".dist-info/licenses/{fname}")]
            if len(lic_entries) != 1:
                errors.append(f"{wheel_path.name}: missing .dist-info/licenses/{fname}")
                continue
            body = zf.read(lic_entries[0]).decode("utf-8", errors="replace")
            if len(body.strip()) < 60 or body.strip().startswith("../"):
                errors.append(f"{wheel_path.name}: {lic_entries[0]} looks like a stub/symlink ({body!r})")
            if "PLACEHOLDER" in body or "in confidence" in body.lower():
                errors.append(f"{wheel_path.name}: {lic_entries[0]} contains placeholder text")
        if "PLACEHOLDER" in meta or "in confidence" in meta.lower():
            errors.append(f"{wheel_path.name}: METADATA contains placeholder text")
    if errors:
        for err in errors:
            print(f"  [FAIL] {err}", file=sys.stderr)
        return 1
    print(f"  [OK] {wheel_path.name}: {expected_expr} ({', '.join(expected_files)})")
    return 0


def check_sdist(sdist_path: Path, expected_files: list[str]) -> int:
    errors: list[str] = []
    if not sdist_path.is_file():
        print(f"sdist check failed: missing {sdist_path}", file=sys.stderr)
        return 1
    with tempfile.TemporaryDirectory() as tmp:
        dest = Path(tmp)
        try:
            with tarfile.open(sdist_path, "r:*") as tf:
                for member in tf.getmembers():
                    if member.issym() or member.islnk():
                        errors.append(f"{sdist_path.name}: contains symlink/hardlink {member.name!r} -> {member.linkname!r}")
                tf.extractall(dest, filter="data")
        except Exception as exc:
            errors.append(f"{sdist_path.name}: PEP 706 data-filter extraction failed: {exc}")
        roots = [p for p in dest.iterdir() if p.is_dir()]
        if len(roots) != 1:
            errors.append(f"{sdist_path.name}: expected single top-level directory, found {[p.name for p in roots]}")
        else:
            root = roots[0]
            for fname in expected_files:
                candidate = root / fname
                if not candidate.is_file() or candidate.is_symlink():
                    errors.append(f"{sdist_path.name}: missing regular file {fname}")
                else:
                    body = candidate.read_text(encoding="utf-8", errors="replace")
                    if len(body.strip()) < 60 or body.strip().startswith("../"):
                        errors.append(f"{sdist_path.name}: {fname} looks like a stub ({body!r})")
    if errors:
        for err in errors:
            print(f"  [FAIL] {err}", file=sys.stderr)
        return 1
    print(f"  [OK] {sdist_path.name}: PEP 706 sdist clean ({', '.join(expected_files)})")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser()
    group = parser.add_mutually_exclusive_group(required=True)
    group.add_argument("--check", action="store_true")
    group.add_argument("--write", action="store_true")
    group.add_argument("--check-wheel", type=Path)
    group.add_argument("--check-sdist", type=Path)
    parser.add_argument("--expected-expression")
    parser.add_argument("--expected-files")
    args = parser.parse_args()

    if args.check_wheel is not None:
        if not args.expected_expression or not args.expected_files:
            parser.error("--check-wheel requires --expected-expression and --expected-files")
        files = [f.strip() for f in args.expected_files.split(",") if f.strip()]
        return check_wheel(args.check_wheel, args.expected_expression, files)

    if args.check_sdist is not None:
        if not args.expected_files:
            parser.error("--check-sdist requires --expected-files")
        files = [f.strip() for f in args.expected_files.split(",") if f.strip()]
        return check_sdist(args.check_sdist, files)

    expected = _expected_map()
    if args.write:
        for path, content in sorted(expected.items()):
            if path.is_symlink():
                path.unlink()
            if not path.exists() or path.read_bytes() != content:
                path.write_bytes(content)
                print(f"  [WROTE] {path.relative_to(ROOT)}")
        # Remove unexpected stale license/notice symlinks under crates/ and packages/.
        for base in (ROOT / "crates", ROOT / "packages"):
            for candidate in sorted(base.glob("*/*")):
                if candidate.name in {"LICENSE", "LICENSE-CODE", "LICENSE-SPEC", "NOTICE"} and candidate not in expected:
                    candidate.unlink()
                    print(f"  [REMOVED] {candidate.relative_to(ROOT)}")
        return 0

    errors: list[str] = []
    for base in (ROOT / "crates", ROOT / "packages"):
        for candidate in sorted(base.rglob("*")):
            if candidate.name in {"LICENSE", "LICENSE-CODE", "LICENSE-SPEC", "NOTICE"}:
                if candidate.is_symlink():
                    errors.append(f"{candidate.relative_to(ROOT)} is a symlink; must be a regular synced file")
                elif candidate not in expected:
                    errors.append(f"{candidate.relative_to(ROOT)} is an unexpected license/notice file")
    for path, content in sorted(expected.items()):
        if not path.exists() or path.is_symlink():
            errors.append(f"{path.relative_to(ROOT)} missing or symlinked")
        elif path.read_bytes() != content:
            errors.append(f"{path.relative_to(ROOT)} drifted from root license/notice text")
    errors.extend(check_manifests())
    if errors:
        for err in errors:
            print(f"  [DRIFT] {err}", file=sys.stderr)
        return 1
    print(f"license_sync: {len(expected)} synced files and manifests OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
