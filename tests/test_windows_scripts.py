import os
import re
import shutil
import zipfile
from pathlib import Path

import pytest

from scripts.package_windows_zip import (
    build_windows_zip,
    check_version_consistency,
    has_pure_crlf,
)
from scripts.verify_release import verify_release

REPO_ROOT = Path(__file__).resolve().parent.parent
IGNORED_DIRS = {".git", ".venv", "node_modules", "__pycache__", ".pytest_cache", "runtime", ".mcp-trash"}
ERRORLEVEL_NUM_RE = re.compile(r"\berrorlevel\s+\d+\b", re.IGNORECASE)
IF_ERRORLEVEL_RE = re.compile(r"\bif\s+(?:not\s+)?errorlevel\b", re.IGNORECASE)


def _iter_repo_batch_files(root: Path) -> list[Path]:
    found: list[Path] = []
    for path in root.rglob("*"):
        if any(part in IGNORED_DIRS for part in path.relative_to(root).parts):
            continue
        if path.is_file() and path.suffix.lower() in {".bat", ".cmd"}:
            found.append(path)
    return sorted(found)


def _assert_batch_hardened(name: str, data: bytes) -> None:
    assert has_pure_crlf(data), f"{name} must use pure CRLF line endings (no bare LF/CR)"
    text = data.decode("utf-8")
    assert not ERRORLEVEL_NUM_RE.search(text), f"{name} must not use numeric `errorlevel N` checks"
    assert not IF_ERRORLEVEL_RE.search(text), f"{name} must not use `if [not] errorlevel` checks"
    assert "enabledelayedexpansion" not in text.lower(), (
        f"{name} must not enable global DelayedExpansion (breaks paths containing '!')"
    )


def test_gitattributes_enforces_crlf_for_batch_files() -> None:
    gitattributes = REPO_ROOT / ".gitattributes"
    assert gitattributes.is_file(), ".gitattributes is required to enforce CRLF on Windows batch files"
    lines = {line.strip() for line in gitattributes.read_text(encoding="utf-8").splitlines() if line.strip()}
    assert "*.bat text eol=crlf" in lines
    assert "*.cmd text eol=crlf" in lines


def test_repo_batch_files_are_pure_crlf_and_hardened() -> None:
    batch_files = _iter_repo_batch_files(REPO_ROOT)
    rel_names = {p.relative_to(REPO_ROOT).as_posix() for p in batch_files}
    assert {"run.bat", "stop.bat"}.issubset(rel_names)

    for path in batch_files:
        _assert_batch_hardened(path.relative_to(REPO_ROOT).as_posix(), path.read_bytes())

    run_text = (REPO_ROOT / "run.bat").read_text(encoding="utf-8")
    assert 'if not exist ".venv\\Scripts\\python.exe"' in run_text
    assert 'set "ERRORLEVEL="' in run_text


def test_windows_zip_packager_enforces_crlf_and_clean_layout(tmp_path: Path) -> None:
    out_zip = tmp_path / "NodeMaster-test-windows.zip"
    members = build_windows_zip(REPO_ROOT, out_zip)
    assert "NodeMaster/run.bat" in members
    assert "NodeMaster/stop.bat" in members

    with zipfile.ZipFile(out_zip) as zf:
        batch_members = [name for name in zf.namelist() if name.lower().endswith((".bat", ".cmd"))]
        assert sorted(batch_members) == ["NodeMaster/run.bat", "NodeMaster/stop.bat"]
        for name in batch_members:
            _assert_batch_hardened(name, zf.read(name))


def test_windows_zip_packager_converts_lf_batch_inputs_to_crlf(tmp_path: Path) -> None:
    # Simulate a Linux runner checkout where batch files accidentally contain bare LF.
    staged = tmp_path / "linux_checkout"
    staged.mkdir()
    for rel in (
        ".env.example",
        "CHANGELOG.md",
        "LICENSE",
        "README.md",
        "pyproject.toml",
        "requirements.txt",
        "run.bat",
        "stop.bat",
        "docs/architecture.md",
        "docs/troubleshooting.md",
    ):
        dst = staged / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO_ROOT / rel, dst)

    (staged / "nodemaster").mkdir()
    shutil.copy2(REPO_ROOT / "nodemaster" / "__init__.py", staged / "nodemaster" / "__init__.py")
    (staged / "nodemaster" / "static").mkdir()
    (staged / "nodemaster" / "static" / "index.html").write_text("<html></html>\n", encoding="utf-8")

    # Force bare LF in staged batch files.
    for bat in ("run.bat", "stop.bat"):
        p = staged / bat
        p.write_bytes(p.read_bytes().replace(b"\r\n", b"\n"))
        assert not has_pure_crlf(p.read_bytes())

    out_zip = tmp_path / "NodeMaster-linux-runner-windows.zip"
    build_windows_zip(staged, out_zip)
    with zipfile.ZipFile(out_zip) as zf:
        for name in ("NodeMaster/run.bat", "NodeMaster/stop.bat"):
            _assert_batch_hardened(name, zf.read(name))


def _stage_minimal_repo(root: Path, *, version: str = "0.3.7", frontend_version: str = "0.3.7") -> Path:
    root.mkdir(parents=True, exist_ok=True)
    for rel in (
        ".env.example",
        "CHANGELOG.md",
        "LICENSE",
        "README.md",
        "requirements.txt",
        "run.bat",
        "stop.bat",
        "docs/architecture.md",
        "docs/troubleshooting.md",
    ):
        dst = root / rel
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(REPO_ROOT / rel, dst)
    (root / ".gitattributes").write_text("*.bat text eol=crlf\n*.cmd text eol=crlf\n", encoding="utf-8")
    (root / "pyproject.toml").write_text(f'[project]\nname = "nodemaster-local"\nversion = "{version}"\n', encoding="utf-8")
    (root / "nodemaster").mkdir()
    (root / "nodemaster" / "__init__.py").write_text(f'__version__ = "{version}"\n', encoding="utf-8")
    (root / "nodemaster" / "static").mkdir()
    (root / "nodemaster" / "static" / "index.html").write_text("<html></html>\n", encoding="utf-8")
    (root / "frontend" / "src").mkdir(parents=True)
    (root / "frontend" / "package.json").write_text(f'{{"name":"nodemaster-ui","version":"{frontend_version}"}}\n', encoding="utf-8")
    (root / "frontend" / "src" / "main.ts").write_text("console.log('ok')\n", encoding="utf-8")
    # Ensure static/index.html is strictly newer than frontend/src/main.ts
    os.utime(root / "frontend" / "src" / "main.ts", (1_700_000_000, 1_700_000_000))
    os.utime(root / "nodemaster" / "static" / "index.html", (1_700_000_100, 1_700_000_100))
    return root


def test_windows_zip_packager_collects_subpackages_and_excludes_pycache(tmp_path: Path) -> None:
    staged = _stage_minimal_repo(tmp_path / "repo")
    subpkg = staged / "nodemaster" / "routes"
    subpkg.mkdir()
    (subpkg / "__init__.py").write_text("", encoding="utf-8")
    (subpkg / "nodes.py").write_text("VALUE = 1\n", encoding="utf-8")
    pycache = subpkg / "__pycache__"
    pycache.mkdir()
    (pycache / "nodes.cpython-313.pyc").write_bytes(b"\x00\x00")
    (pycache / "ignored.py").write_text("BAD = 1\n", encoding="utf-8")

    out_zip = tmp_path / "NodeMaster-v0.3.7-windows.zip"
    members = build_windows_zip(staged, out_zip, check_version=True)
    assert "NodeMaster/nodemaster/routes/__init__.py" in members
    assert "NodeMaster/nodemaster/routes/nodes.py" in members
    assert not any("__pycache__" in m or m.endswith(".pyc") for m in members)


def test_windows_zip_packager_guards_missing_and_stale_static_frontend(tmp_path: Path) -> None:
    staged = _stage_minimal_repo(tmp_path / "repo")
    index_html = staged / "nodemaster" / "static" / "index.html"
    src_file = staged / "frontend" / "src" / "main.ts"

    # Stale static bundle (frontend/src newer than index.html) must fail unless --allow-stale-static
    os.utime(index_html, (1_700_000_000, 1_700_000_000))
    os.utime(src_file, (1_700_000_200, 1_700_000_200))
    with pytest.raises(RuntimeError, match="older than"):
        build_windows_zip(staged, tmp_path / "stale.zip")

    # Escape hatch allows packaging
    members = build_windows_zip(staged, tmp_path / "stale_ok.zip", allow_stale_static=True)
    assert "NodeMaster/nodemaster/static/index.html" in members

    # Missing index.html must fail even with allow_stale_static=True
    index_html.unlink()
    with pytest.raises(FileNotFoundError, match="index.html"):
        build_windows_zip(staged, tmp_path / "missing.zip", allow_stale_static=True)


def test_version_consistency_check_and_verify_release(tmp_path: Path) -> None:
    import nodemaster

    # Real repo must pass all read-only release checks
    assert check_version_consistency(REPO_ROOT) == nodemaster.__version__
    real_results = verify_release(REPO_ROOT)
    assert all(r.ok for r in real_results), [r for r in real_results if not r.ok]

    # Version drift in frontend/package.json or output zip filename must fail
    drifted = _stage_minimal_repo(tmp_path / "drifted", version="0.3.7", frontend_version="0.3.6")
    with pytest.raises(ValueError, match="Version mismatch"):
        check_version_consistency(drifted)

    aligned = _stage_minimal_repo(tmp_path / "aligned", version="0.3.7", frontend_version="0.3.7")
    with pytest.raises(ValueError, match="Version mismatch"):
        check_version_consistency(aligned, tmp_path / "NodeMaster-v0.3.9-windows.zip")
    assert check_version_consistency(aligned, tmp_path / "NodeMaster-v0.3.7-windows.zip") == "0.3.7"
