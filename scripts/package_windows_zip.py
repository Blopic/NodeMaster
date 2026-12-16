"""Build the NodeMaster Windows release ZIP with guaranteed CRLF batch files."""

from __future__ import annotations

import argparse
import fnmatch
import hashlib
import zipfile
from pathlib import Path, PurePosixPath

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


def collect_release_files(repo_root: Path) -> list[Path]:
    root = repo_root.resolve()
    files: list[Path] = []
    for rel in (*ROOT_FILES, *DOC_FILES):
        candidate = root / rel
        if not candidate.is_file():
            raise FileNotFoundError(f"Required release file missing: {candidate}")
        files.append(candidate)

    files.extend(sorted((root / "nodemaster").glob("*.py")))

    static_dir = root / "nodemaster" / "static"
    if static_dir.is_dir():
        files.extend(sorted(p for p in static_dir.rglob("*") if p.is_file()))

    return files


def build_windows_zip(repo_root: Path, output_path: Path, prefix: str = "NodeMaster") -> list[str]:
    root = repo_root.resolve()
    output = output_path.resolve()
    output.parent.mkdir(parents=True, exist_ok=True)

    files = collect_release_files(root)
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

    return arcnames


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
    args = parser.parse_args()

    members = build_windows_zip(args.repo_root, args.output)
    digest = hashlib.sha256(args.output.read_bytes()).hexdigest()
    if args.sha256:
        checksum_path = args.output.with_name(args.output.name + ".sha256")
        checksum_path.write_text(f"{digest}  {args.output.name}\n", encoding="utf-8", newline="\n")
    print(f"Packaged {len(members)} files -> {args.output} (sha256={digest})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
