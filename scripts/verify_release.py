"""Read-only release health check for NodeMaster (main repo, optional ZIP & Android repo)."""

from __future__ import annotations

import argparse
import hashlib
import json
import re
import sys
import zipfile
import zlib
from dataclasses import asdict, dataclass
from pathlib import Path

ROOT_DIR = Path(__file__).resolve().parent.parent
if str(ROOT_DIR) not in sys.path:
    sys.path.insert(0, str(ROOT_DIR))

from scripts.package_windows_zip import (  # noqa: E402
    BATCH_SUFFIXES,
    _is_forbidden,
    check_static_freshness,
    check_version_consistency,
    frontend_assets,
    has_pure_crlf,
    publication_dir,
)

ERRORLEVEL_NUM_RE = re.compile(r"\berrorlevel\s+\d+\b", re.IGNORECASE)
IF_ERRORLEVEL_RE = re.compile(r"\bif\s+(?:not\s+)?errorlevel\b", re.IGNORECASE)
CSP_VIOLATION_RES = (
    ("window.confirm", re.compile(r"\bwindow\.confirm\s*\(")),
    ("v-show", re.compile(r"\bv-show\s*=")),
    (":style", re.compile(r"(?::style|v-bind:style)\s*=")),
)


@dataclass
class CheckResult:
    name: str
    ok: bool
    detail: str


def _check_batch_repo(repo_root: Path, prefix: str = "") -> list[CheckResult]:
    results: list[CheckResult] = []
    label = f"{prefix}:" if prefix else ""

    gitattr = repo_root / ".gitattributes"
    if not gitattr.is_file():
        results.append(CheckResult(f"{label}gitattributes", False, f"Missing {gitattr}"))
    else:
        lines = {line.strip() for line in gitattr.read_text(encoding="utf-8").splitlines() if line.strip()}
        missing = [rule for rule in ("*.bat text eol=crlf", "*.cmd text eol=crlf") if rule not in lines]
        results.append(
            CheckResult(
                f"{label}gitattributes",
                not missing,
                "CRLF rules enforced" if not missing else f"Missing rules: {missing}",
            )
        )

    for rel in ("run.bat", "stop.bat"):
        bat_path = repo_root / rel
        if not bat_path.is_file():
            results.append(CheckResult(f"{label}{rel}", False, f"Missing {bat_path}"))
            continue
        raw = bat_path.read_bytes()
        issues: list[str] = []
        if not has_pure_crlf(raw):
            issues.append("not pure CRLF")
        text = raw.decode("utf-8", errors="replace")
        if ERRORLEVEL_NUM_RE.search(text):
            issues.append("numeric errorlevel check")
        if IF_ERRORLEVEL_RE.search(text):
            issues.append("if errorlevel check")
        if "enabledelayedexpansion" in text.lower():
            issues.append("global EnableDelayedExpansion")
        results.append(
            CheckResult(
                f"{label}{rel}",
                not issues,
                "pure CRLF & hardened" if not issues else "; ".join(issues),
            )
        )
    return results


def _check_frontend_csp(repo_root: Path) -> CheckResult:
    vue_root = repo_root / "frontend" / "src"
    if not vue_root.is_dir():
        return CheckResult("frontend_csp", True, "frontend/src not present; skipped")
    hits: list[str] = []
    for vue_file in sorted(vue_root.rglob("*.vue")):
        content = vue_file.read_text(encoding="utf-8")
        for kind, pattern in CSP_VIOLATION_RES:
            if pattern.search(content):
                hits.append(f"{vue_file.relative_to(repo_root).as_posix()}:{kind}")
    return CheckResult(
        "frontend_csp",
        not hits,
        "0 CSP-violating bindings" if not hits else f"Violations: {', '.join(hits)}",
    )


def _check_zip_archive(zip_path: Path, expected_version: str | None = None) -> list[CheckResult]:
    results: list[CheckResult] = []
    pending = publication_dir(zip_path)
    if pending.exists():
        return [CheckResult("zip_archive", False, f"Incomplete ZIP publication, inspect recovery files in {pending}")]
    if not zip_path.is_file():
        return [CheckResult("zip_archive", False, f"ZIP not found: {zip_path}")]

    issues: list[str] = []
    names: list[str] = []
    try:
        with zipfile.ZipFile(zip_path, "r") as zf:
            bad = zf.testzip()
            if bad is not None:
                issues.append(f"CRC mismatch on {bad}")
            names = zf.namelist()
            entries = set(names)
            for name in names:
                if _is_forbidden(name):
                    issues.append(f"forbidden entry {name}")
                if name.lower().endswith(BATCH_SUFFIXES) and not has_pure_crlf(zf.read(name)):
                    issues.append(f"non-CRLF batch {name}")
            indexes = [name for name in names if name.endswith("/nodemaster/static/index.html")
                       or name == "nodemaster/static/index.html"]
            if not indexes:
                issues.append("missing nodemaster/static/index.html")
            for index in indexes:
                root = index.rsplit("/", 1)[0]
                for asset in sorted(frontend_assets(zf.read(index).decode("utf-8"))):
                    if f"{root}/{asset}" not in entries:
                        issues.append(f"missing frontend asset {asset}")
    except (zipfile.BadZipFile, OSError, EOFError, RuntimeError, ValueError, zlib.error) as exc:
        issues.append(f"Cannot verify ZIP: {exc}")
    results.append(
        CheckResult(
            "zip_archive",
            not issues,
            f"ZIP valid ({len(names)} entries)" if not issues else "; ".join(issues),
        )
    )

    sha_file = zip_path.with_name(zip_path.name + ".sha256")
    if sha_file.is_file():
        try:
            recorded = sha_file.read_text(encoding="utf-8-sig").split(maxsplit=1)
            if not recorded or not re.fullmatch(r"[a-fA-F0-9]{64}", recorded[0]):
                raise ValueError("missing or invalid SHA256 digest")
            with zip_path.open("rb") as archive:
                actual = hashlib.file_digest(archive, "sha256").hexdigest()
            ok = actual == recorded[0].lower()
            detail = f"SHA256 matches ({actual[:12]}...)" if ok else f"SHA256 mismatch: expected {recorded[0]}, got {actual}"
        except (OSError, ValueError) as exc:
            ok, detail = False, f"Cannot verify checksum: {exc}"
        results.append(CheckResult("zip_sha256", ok, detail))
    if expected_version and expected_version not in zip_path.name:
        results.append(
            CheckResult(
                "zip_version_name",
                False,
                f"ZIP filename {zip_path.name} does not contain version {expected_version}",
            )
        )
    return results


def _check_android_repo(repo_root: Path, android_root: Path) -> list[CheckResult]:
    results = _check_batch_repo(android_root, prefix="android")
    frontend_files = {
        path.relative_to(root)
        for root in (repo_root, android_root)
        for path in (root / "frontend" / "src").rglob("*") if path.is_file()
    }
    core_files = {
        path.relative_to(repo_root) for path in (repo_root / "nodemaster").glob("*.py")
        if path.name not in {"api.py", "config.py"}
    }
    issues: list[str] = []
    for rel in sorted(frontend_files | core_files):
        desktop, android = repo_root / rel, android_root / rel
        missing = [label for label, path in (("desktop", desktop), ("android", android)) if not path.is_file()]
        if missing:
            issues.append(f"{rel.as_posix()}: missing in {', '.join(missing)}")
            continue
        try:
            contents = [path.read_bytes().decode("utf-8").replace("\r\n", "\n") for path in (desktop, android)]
            if contents[0] != contents[1]:
                issues.append(f"{rel.as_posix()}: content drift")
        except (OSError, UnicodeError) as exc:
            issues.append(f"{rel.as_posix()}: {type(exc).__name__}: {exc}")
    results.append(CheckResult("android:core_parity", not issues,
                               "; ".join(issues) if issues else "Shared frontend and Python core files match"))
    gradle = android_root / "android" / "app" / "build.gradle.kts"
    if not gradle.is_file():
        results.append(CheckResult("android:signing_guard", False, f"Missing {gradle}"))
    else:
        text = gradle.read_text(encoding="utf-8")
        has_guard = "allowUnsigned" in text and "GradleException" in text
        results.append(
            CheckResult(
                "android:signing_guard",
                has_guard,
                "Release signing guard enforced" if has_guard else "Missing allowUnsigned GradleException guard",
            )
        )
    return results


def verify_release(
    repo_root: Path,
    *,
    allow_stale_static: bool = False,
    zip_path: Path | None = None,
    android_root: Path | None = None,
) -> list[CheckResult]:
    root = repo_root.resolve()
    results: list[CheckResult] = []
    version: str | None = None

    try:
        version = check_version_consistency(root, zip_path)
        results.append(CheckResult("version_consistency", True, f"Consistent version {version}"))
    except Exception as exc:
        results.append(CheckResult("version_consistency", False, str(exc)))

    try:
        check_static_freshness(root, allow_stale_static=allow_stale_static)
        results.append(CheckResult("static_freshness", True, "nodemaster/static/index.html present and up to date"))
    except Exception as exc:
        results.append(CheckResult("static_freshness", False, str(exc)))

    results.extend(_check_batch_repo(root))
    results.append(_check_frontend_csp(root))

    if zip_path is not None:
        results.extend(_check_zip_archive(zip_path, expected_version=version))

    if android_root is not None:
        results.extend(_check_android_repo(root, android_root.resolve()))

    return results


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Read-only release verification for NodeMaster.")
    parser.add_argument("--repo-root", type=Path, default=ROOT_DIR)
    parser.add_argument("--android-root", type=Path, default=None)
    parser.add_argument("--zip", dest="zip_path", type=Path, default=None)
    parser.add_argument("--allow-stale-static", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    results = verify_release(
        args.repo_root,
        allow_stale_static=args.allow_stale_static,
        zip_path=args.zip_path,
        android_root=args.android_root,
    )
    all_ok = all(item.ok for item in results)
    if args.json:
        print(json.dumps({"ok": all_ok, "checks": [asdict(item) for item in results]}, ensure_ascii=False, indent=2))
    else:
        for item in results:
            tag = "PASS" if item.ok else "FAIL"
            print(f"[{tag}] {item.name}: {item.detail}")
    return 0 if all_ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
