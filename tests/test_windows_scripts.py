import re
import shutil
import zipfile
from pathlib import Path

from scripts.package_windows_zip import build_windows_zip, has_pure_crlf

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
