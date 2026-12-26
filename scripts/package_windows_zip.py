"""Build the NodeMaster Windows release ZIP with guaranteed CRLF batch files."""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import json
import re
import shutil
import tomllib
import zipfile
from html.parser import HTMLParser
from pathlib import Path, PurePosixPath
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

ROOT_FILES = (
    ".env.example",
    "CHANGELOG.md",
    "LICENSE",
    "README.md",
    "pyproject.toml",
    "requirements.txt",
    "run.bat",
    "stop.bat",
)

DOC_FILES = (
    "docs/architecture.md",
    "docs/troubleshooting.md",
)

BATCH_SUFFIXES = (".bat", ".cmd")

FORBIDDEN_PARTS = {
    "frontend",
    "runtime",
    ".venv",
    ".venv.backup",
    ".git",
    "__pycache__",
    ".pytest_cache",
    "node_modules",
    ".env",
    "local.key",
}


def normalize_crlf(data: bytes) -> bytes:
    """Convert any LF/CR/CRLF text bytes to pure CRLF."""
    return data.replace(b"\r\n", b"\n").replace(b"\r", b"\n").replace(b"\n", b"\r\n")


def has_pure_crlf(data: bytes) -> bool:
    """Return True iff data contains CRLF line endings and no bare LF or CR."""
    crlf = data.count(b"\r\n")
    bare_lf = data.count(b"\n") - crlf
    bare_cr = data.count(b"\r") - crlf
    return crlf > 0 and bare_lf == 0 and bare_cr == 0


def _is_forbidden(arcname: str) -> bool:
    parts = PurePosixPath(arcname).parts
    return any(
        part.lower() in FORBIDDEN_PARTS
        or part.lower().endswith((".sqlite3", ".pyc", ".pyo"))
        or fnmatch.fnmatch(part.lower(), ".pytest_tmp*")
        for part in parts
    )


VERSION_RE = re.compile(r'__version__\s*=\s*["\']([^"\']+)["\']')
FILENAME_VERSION_RE = re.compile(r"v(\d+\.\d+\.\d+(?:[-+._a-zA-Z0-9]*)?)")


def check_version_consistency(repo_root: Path, output_path: Path | None = None) -> str:
    """Verify pyproject.toml, nodemaster/__init__.py, frontend/package.json, and optional zip filename share one version."""
    root = repo_root.resolve()
    versions: dict[str, str] = {}

    pyproject_path = root / "pyproject.toml"
    if not pyproject_path.is_file():
        raise FileNotFoundError(f"Missing pyproject.toml: {pyproject_path}")
    pyproject = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    proj_ver = str(pyproject.get("project", {}).get("version", "")).strip()
    if not proj_ver:
        raise ValueError("pyproject.toml missing [project].version")
    versions["pyproject.toml"] = proj_ver

    init_path = root / "nodemaster" / "__init__.py"
    if not init_path.is_file():
        raise FileNotFoundError(f"Missing nodemaster/__init__.py: {init_path}")
    init_match = VERSION_RE.search(init_path.read_text(encoding="utf-8"))
    if not init_match:
        raise ValueError("nodemaster/__init__.py missing __version__")
    versions["nodemaster/__init__.py"] = init_match.group(1).strip()

    pkg_json_path = root / "frontend" / "package.json"
    if pkg_json_path.is_file():
        pkg_data = json.loads(pkg_json_path.read_text(encoding="utf-8"))
        pkg_ver = str(pkg_data.get("version", "")).strip()
        if not pkg_ver:
            raise ValueError("frontend/package.json missing version")
        versions["frontend/package.json"] = pkg_ver

    if output_path is not None:
        m = FILENAME_VERSION_RE.search(output_path.name)
        if m:
            # Strip trailing suffixes such as "-windows" if captured in pre-release segment
            raw_ver = re.sub(r"-(?:windows|android).*$", "", m.group(1), flags=re.IGNORECASE)
            versions[f"output({output_path.name})"] = raw_ver

    unique = set(versions.values())
    if len(unique) != 1:
        detail = ", ".join(f"{k}={v}" for k, v in versions.items())
        raise ValueError(f"Version mismatch detected: {detail}")
    return proj_ver


def frontend_assets(html: str) -> set[str]:
    """Collect local entries and the non-preloaded chunks recorded by the production build."""
    assets: set[str] = set()

    class EntryParser(HTMLParser):
        def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
            props = dict(attrs)
            if tag == "script":
                link = props.get("src")
            elif tag == "link" and props.get("rel") in {"stylesheet", "modulepreload", "icon"}:
                link = props.get("href")
            elif tag == "meta" and props.get("name") == "nodemaster-asset":
                link = props.get("content")
            else:
                return
            ref = urlsplit(link or "")
            if not ref.netloc and not ref.scheme and ref.path:
                assets.add(PurePosixPath(ref.path.lstrip("/")).as_posix())

    parser = EntryParser()
    parser.feed(html)
    parser.close()
    return assets


def check_static_freshness(repo_root: Path, *, allow_stale_static: bool = False) -> None:
    """Ensure nodemaster/static/index.html exists and is not older than frontend/src."""
    root = repo_root.resolve()
    index_html = root / "nodemaster" / "static" / "index.html"
    if not index_html.is_file():
        raise FileNotFoundError(
            f"Built frontend entry missing: {index_html}. Run `npm --prefix frontend run build` first."
        )
    missing = [asset for asset in sorted(frontend_assets(index_html.read_text(encoding="utf-8")))
               if not (index_html.parent / asset).is_file()]
    if missing:
        raise FileNotFoundError(f"Missing frontend assets: {', '.join(missing)}. Rebuild the frontend.")
    if allow_stale_static:
        return
    frontend_src = root / "frontend" / "src"
    if not frontend_src.is_dir():
        return
    index_mtime = index_html.stat().st_mtime
    newest_src: Path | None = None
    newest_mtime = 0.0
    candidates = [p for p in frontend_src.rglob("*") if p.is_file()]
    for extra in (root / "frontend" / "index.html", root / "frontend" / "vite.config.ts"):
        if extra.is_file():
            candidates.append(extra)
    for src_file in candidates:
        mtime = src_file.stat().st_mtime
        if mtime > newest_mtime:
            newest_mtime = mtime
            newest_src = src_file
    if newest_src is not None and newest_mtime > index_mtime:
        rel_src = newest_src.relative_to(root).as_posix()
        raise RuntimeError(
            f"Static frontend bundle ({index_html.relative_to(root).as_posix()}) is older than {rel_src}. "
            "Rebuild with `npm --prefix frontend run build` or pass --allow-stale-static to override."
        )


def collect_release_files(repo_root: Path, *, allow_stale_static: bool = False) -> list[Path]:
    root = repo_root.resolve()
    files: list[Path] = []
    for rel in (*ROOT_FILES, *DOC_FILES):
        candidate = root / rel
        if not candidate.is_file():
            raise FileNotFoundError(f"Required release file missing: {candidate}")
        files.append(candidate)

    check_static_freshness(root, allow_stale_static=allow_stale_static)

    pkg_dir = root / "nodemaster"
    for py_file in sorted(pkg_dir.rglob("*.py")):
        if not py_file.is_file():
            continue
        rel_parts = py_file.relative_to(root).parts
        if any(part.lower() in FORBIDDEN_PARTS for part in rel_parts):
            continue
        files.append(py_file)

    static_dir = pkg_dir / "static"
    if static_dir.is_dir():
        files.extend(sorted(p for p in static_dir.rglob("*") if p.is_file()))

    return files


def build_windows_zip(
    repo_root: Path,
    output_path: Path,
    prefix: str = "NodeMaster",
    *,
    allow_stale_static: bool = False,
    check_version: bool = False,
    write_checksum: bool = False,
) -> list[str]:
    root = repo_root.resolve()
    output = output_path.resolve()
    if check_version:
        check_version_consistency(root, output)
    output.parent.mkdir(parents=True, exist_ok=True)

    files = collect_release_files(root, allow_stale_static=allow_stale_static)
    entries: list[tuple[Path, str]] = []
    for path in files:
        if path.is_symlink() or not path.resolve().is_relative_to(root):
            raise ValueError(f"Refusing to package non-local or symlinked file: {path}")
        rel = path.relative_to(root).as_posix()
        arcname = f"{prefix}/{rel}" if prefix else rel
        if _is_forbidden(arcname):
            raise ValueError(f"Forbidden entry in release archive: {arcname}")
        entries.append((path, arcname))

    entries.sort(key=lambda item: item[1])
    arcnames = [arcname for _, arcname in entries]
    if len(arcnames) != len(set(arcnames)):
        raise ValueError("Duplicate archive entry detected")

    if any(src.resolve() == output for src, _ in entries):
        raise ValueError("Output ZIP must not overwrite a release input")
    # Build and hash both artifacts before replacing a published file. If a digest
    # already exists, keep it current even when the caller omits --sha256.
    checksum = output.with_name(output.name + ".sha256")
    with TemporaryDirectory(dir=output.parent, prefix=".nodemaster-zip-") as staging:
        staged = Path(staging) / output.name
        _write_checked_zip(staged, entries)
        _publish_archive(staged, output, checksum, write_checksum)
    return arcnames


def publication_dir(output: Path) -> Path:
    return output.with_name(f".{output.name}.publishing")


def _publish_archive(staged: Path, output: Path, checksum: Path, write_checksum: bool) -> None:
    """Serialize publishers and retain recovery files on a crash or failed rollback."""
    recovery = publication_dir(output)
    recovery.mkdir()  # An interrupted publication must be inspected before the next build.
    backup_zip = recovery / "previous.zip"
    backup_sum = recovery / "previous.sha256"
    staged_checksum = staged.with_name(checksum.name)
    preserve = False
    try:
        if not write_checksum and not checksum.exists():
            staged.replace(output)
            return
        if checksum.is_symlink() or (checksum.exists() and not checksum.is_file()):
            raise ValueError(f"Invalid checksum destination: {checksum}")
        with staged.open("rb") as archive:
            digest = hashlib.file_digest(archive, "sha256").hexdigest()
        staged_checksum.write_text(f"{digest}  {output.name}\n", encoding="utf-8", newline="\n")
        if output.exists():
            shutil.copy2(output, backup_zip)
        try:
            # No filesystem operation atomically replaces two files. Withdraw the old
            # checksum first, so it is never paired with a different ZIP.
            if checksum.exists():
                checksum.replace(backup_sum)
            staged.replace(output)
            staged_checksum.replace(checksum)
        except BaseException:
            preserve = True
            if not staged_checksum.exists():
                checksum.unlink(missing_ok=True)
            if not staged.exists():
                if backup_zip.exists():
                    backup_zip.replace(output)
                else:
                    output.unlink(missing_ok=True)
            if backup_sum.exists():
                backup_sum.replace(checksum)
            preserve = False
            raise
    finally:
        if not preserve:
            backup_sum.unlink(missing_ok=True)
            backup_zip.unlink(missing_ok=True)
            recovery.rmdir()


def _write_checked_zip(output: Path, entries: list[tuple[Path, str]]) -> None:
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as zf:
        for src, arcname in entries:
            raw = src.read_bytes()
            if src.suffix.lower() in BATCH_SUFFIXES:
                raw = normalize_crlf(raw)
            info = zipfile.ZipInfo.from_file(src, arcname=arcname)
            info.compress_type = zipfile.ZIP_DEFLATED
            zf.writestr(info, raw, compress_type=zipfile.ZIP_DEFLATED, compresslevel=9)

    with zipfile.ZipFile(output, "r") as zf:
        bad = zf.testzip()
        if bad is not None:
            raise zipfile.BadZipFile(f"ZIP CRC verification failed on {bad}")
        for name in zf.namelist():
            if name.lower().endswith(BATCH_SUFFIXES):
                if not has_pure_crlf(zf.read(name)):
                    raise ValueError(f"Batch file inside ZIP is not pure CRLF: {name}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Package NodeMaster Windows release ZIP.")
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path(__file__).resolve().parent.parent,
        help="Path to the NodeMaster repository root.",
    )
    parser.add_argument(
        "--output",
        type=Path,
        required=True,
        help="Output .zip file path.",
    )
    parser.add_argument(
        "--sha256",
        action="store_true",
        help="Also write a <output>.sha256 checksum file.",
    )
    parser.add_argument(
        "--allow-stale-static",
        action="store_true",
        help="Skip frontend/src vs nodemaster/static/index.html mtime freshness check.",
    )
    parser.add_argument(
        "--check-version",
        action="store_true",
        help="Enforce version consistency across pyproject.toml, nodemaster/__init__.py, frontend/package.json, and output filename.",
    )
    args = parser.parse_args()

    members = build_windows_zip(
        args.repo_root,
        args.output,
        allow_stale_static=args.allow_stale_static,
        check_version=args.check_version,
        write_checksum=args.sha256,
    )
    with args.output.open("rb") as archive:
        digest = hashlib.file_digest(archive, "sha256").hexdigest()
    print(f"Packaged {len(members)} files -> {args.output} (sha256={digest})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
