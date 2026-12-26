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
IGNORED_DIRS = {".git", ".venv", ".venv.backup", "node_modules", "__pycache__", ".pytest_cache", "runtime", ".mcp-trash"}
ERRORLEVEL_NUM_RE = re.compile(r"\berrorlevel\s+\d+\b", re.IGNORECASE)
IF_ERRORLEVEL_RE = re.compile(r"\bif\s+(?:not\s+)?errorlevel\b", re.IGNORECASE)


def _iter_repo_batch_files(root: Path) -> list[Path]:
    found: list[Path] = []
    for folder, directories, files in os.walk(root):
        directories[:] = [name for name in directories if name.lower() not in IGNORED_DIRS]
        found.extend(Path(folder) / name for name in files if name.lower().endswith((".bat", ".cmd")))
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


def test_launcher_preserves_incompatible_environment():
    script = (REPO_ROOT / "run.bat").read_text("utf-8").lower()
    assert "rmdir /s" not in script
    assert 'ren ".venv" ".venv.backup"' in script
    assert script.index(":create_venv\n") < script.index('ren ".venv"') < script.index("-m venv .venv")


@pytest.mark.parametrize("corrupt", ["archive", "checksum", "encoding"])
def test_invalid_release_inputs_return_failed_checks_instead_of_tracebacks(tmp_path, corrupt):
    target = tmp_path / "test.zip"
    if corrupt == "archive":
        target.write_bytes(b"incomplete")
    else:
        with zipfile.ZipFile(target, "w") as zf:
            zf.writestr("nodemaster/static/index.html", "<html></html>")
        (tmp_path / "test.zip.sha256").write_bytes(b"" if corrupt == "checksum" else bytes([255, 254]))
    key = "zip_archive" if corrupt == "archive" else "zip_sha256"
    assert any(item.name == key and not item.ok for item in verify_release(REPO_ROOT, zip_path=target))


def test_zip_build_failure_does_not_replace_previous_release(tmp_path, monkeypatch):
    repo = _stage_minimal_repo(tmp_path / "repo")
    target = tmp_path / "release.zip"
    target.write_bytes(b"previous-build")

    def fail(*args, **kwargs):
        raise OSError("simulated disk failure")

    monkeypatch.setattr(zipfile.ZipFile, "writestr", fail)
    with pytest.raises(OSError, match="simulated disk failure"):
        build_windows_zip(repo, target)
    assert target.read_bytes() == b"previous-build"
    assert set(tmp_path.iterdir()) == {repo, target}


def test_packager_and_verifier_detect_missing_frontend_assets(tmp_path):
    repo = _stage_minimal_repo(tmp_path / "repo")
    html = '<script type="module" src="/assets/missing.js?v=1"></script><link href="./assets/absent.css" rel="stylesheet">'
    (repo / "nodemaster/static/index.html").write_text(html, "utf-8")
    target = tmp_path / "broken.zip"
    with pytest.raises(FileNotFoundError, match="missing.js"):
        build_windows_zip(repo, target, allow_stale_static=True)
    with zipfile.ZipFile(target, "w") as zf:
        zf.writestr("NodeMaster/nodemaster/static/index.html", html)
    assert any(item.name == "zip_archive" and not item.ok and "absent.css" in item.detail
               for item in verify_release(repo, zip_path=target))


@pytest.mark.skipif(os.name != "nt", reason="Windows command processor required")
@pytest.mark.parametrize("existing_backup", [False, True])
def test_launcher_rebuild_never_overwrites_environments(tmp_path, existing_backup):
    import subprocess

    staged = tmp_path / "test with spaces!"
    staged.mkdir()
    shutil.copyfile(REPO_ROOT / "run.bat", staged / "run.bat")
    broken, backup = staged / ".venv", staged / ".venv.backup"
    broken.mkdir()
    (broken / "original.txt").write_text("keep", encoding="utf-8")
    if existing_backup:
        backup.mkdir()
        (backup / "original.txt").write_text("older", encoding="utf-8")
    # Only the local stub is discoverable. The simulated venv creation always fails.
    (staged / "py.cmd").write_text('@echo off\nif "%~2"=="-m" exit /b 19\nexit /b 0\n', encoding="ascii")
    result = subprocess.run([os.environ["COMSPEC"], "/d", "/c", "run.bat"], cwd=staged,
                            env={**os.environ, "PATH": str(staged), "NODEMASTER_NO_PAUSE": "1"},
                            capture_output=True, timeout=10)
    assert result.returncode == (1 if existing_backup else 19), (result.stdout, result.stderr)
    assert (backup / "original.txt").read_text("utf-8") == ("older" if existing_backup else "keep")
    if existing_backup:
        assert (broken / "original.txt").read_text("utf-8") == "keep"


def test_batch_scan_excludes_broken_venv_backups(tmp_path):
    root = tmp_path / "repo"
    for folder in (".venv", ".venv.backup", "tools"):
        scripts = root / folder / "Scripts"
        scripts.mkdir(parents=True)
        (scripts / "activate.bat").write_text("placeholder", encoding="utf8")
    assert _iter_repo_batch_files(root) == [root / "tools/Scripts/activate.bat"]


@pytest.mark.parametrize("previous", [False, True])
@pytest.mark.parametrize("failure", ["stage", "publish"])
def test_zip_and_checksum_recover_from_write_failure(tmp_path, monkeypatch, previous, failure):
    import sys
    from scripts.package_windows_zip import main

    repo = _stage_minimal_repo(tmp_path / "repo")
    output = tmp_path / "release.zip"
    checksum = tmp_path / "release.zip.sha256"
    if previous:
        output.write_bytes(b"last good archive")
        checksum.write_bytes(b"last good checksum")
    replace = Path.replace
    write_text = Path.write_text

    def fail_checksum_replace(self, target):
        if Path(target) == checksum and self.name == checksum.name:
            raise OSError("simulated checksum publication failure")
        return replace(self, target)

    def fail_checksum_write(self, *args, **kwargs):
        if self.name == checksum.name:
            raise OSError("simulated checksum write failure")
        return write_text(self, *args, **kwargs)

    monkeypatch.setattr(sys, "argv", ["package", "--repo-root", str(repo), "--output", str(output), "--sha256"])
    if failure == "publish":
        monkeypatch.setattr(Path, "replace", fail_checksum_replace)
    else:
        monkeypatch.setattr(Path, "write_text", fail_checksum_write)
    with pytest.raises(OSError, match="simulated checksum"):
        main()
    assert output.exists() == checksum.exists() == previous
    if previous:
        assert output.read_bytes() == b"last good archive"
        assert checksum.read_bytes() == b"last good checksum"
    assert not list(tmp_path.glob(".nodemaster-*"))


def test_rebuilding_without_sha_flag_does_not_leave_an_old_checksum(tmp_path, monkeypatch):
    import hashlib
    import sys
    from scripts.package_windows_zip import main

    root = _stage_minimal_repo(tmp_path / "repo")
    target = tmp_path / "release.zip"
    checksum = tmp_path / "release.zip.sha256"
    target.write_bytes(b"old archive")
    checksum.write_bytes(b"old digest")
    monkeypatch.setattr(sys, "argv", ["package", "--repo-root", str(root), "--output", str(target)])
    assert main() == 0
    assert checksum.read_text("utf-8").split() == [hashlib.sha256(target.read_bytes()).hexdigest(), target.name]


def test_rollback_failure_preserves_previous_checksum_and_blocks_verification(tmp_path, monkeypatch):
    root = _stage_minimal_repo(tmp_path / "repo")
    target = tmp_path / "release.zip"
    checksum = tmp_path / "release.zip.sha256"
    build_windows_zip(root, target, write_checksum=True)
    old_archive, old_digest = target.read_bytes(), checksum.read_bytes()
    (root / "README.md").write_text("new build", encoding="utf8")
    replace = Path.replace

    def locked(self, dest):
        if dest == checksum:
            raise PermissionError("checksum destination locked")
        return replace(self, dest)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", locked)
        with pytest.raises(PermissionError):
            build_windows_zip(root, target, write_checksum=True)
    assert target.read_bytes() == old_archive
    assert (tmp_path / ".release.zip.publishing/previous.sha256").read_bytes() == old_digest
    assert any(c.name == "zip_archive" and not c.ok for c in verify_release(root, zip_path=target))
    with pytest.raises(FileExistsError):
        build_windows_zip(root, target, write_checksum=True)


def test_packager_and_verifier_check_lazy_pages_without_preloading_them(tmp_path):
    repo = _stage_minimal_repo(tmp_path / "repo")
    html = ('<script type="module" src="/assets/entry.js"></script>'
            '<meta name="nodemaster-asset" content="/assets/TasksView.js">')
    web = repo / "nodemaster/static"
    (web / "assets").mkdir()
    (web / "index.html").write_text(html, "utf-8")
    (web / "assets/entry.js").write_text('import("./TasksView.js")', "utf-8")
    target = tmp_path / "missing-page.zip"
    with pytest.raises(FileNotFoundError, match="TasksView.js"):
        build_windows_zip(repo, target, allow_stale_static=True)
    with zipfile.ZipFile(target, "w") as zf:
        zf.writestr("NodeMaster/nodemaster/static/index.html", html)
        zf.writestr("NodeMaster/nodemaster/static/assets/entry.js", 'import("./TasksView.js")')
    assert any(item.name == "zip_archive" and not item.ok and "TasksView.js" in item.detail
               for item in verify_release(repo, zip_path=target))
    (web / "assets/TasksView.js").write_text("export default {}", "utf-8")
    assert "NodeMaster/nodemaster/static/assets/TasksView.js" in build_windows_zip(repo, target)
