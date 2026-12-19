import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
ERRORLEVEL_NUM_RE = re.compile(r"\berrorlevel\s+\d+\b", re.IGNORECASE)
IF_ERRORLEVEL_RE = re.compile(r"\bif\s+(?:not\s+)?errorlevel\b", re.IGNORECASE)


def _has_pure_crlf(data: bytes) -> bool:
    crlf = data.count(b"\r\n")
    bare_lf = data.count(b"\n") - crlf
    bare_cr = data.count(b"\r") - crlf
    return crlf > 0 and bare_lf == 0 and bare_cr == 0


def test_android_repo_gitattributes_and_hardened_batch_scripts() -> None:
    gitattr = REPO_ROOT / ".gitattributes"
    assert gitattr.is_file()
    lines = {line.strip() for line in gitattr.read_text(encoding="utf-8").splitlines() if line.strip()}
    assert "*.bat text eol=crlf" in lines
    assert "*.cmd text eol=crlf" in lines

    for name in ("run.bat", "stop.bat"):
        raw = (REPO_ROOT / name).read_bytes()
        assert _has_pure_crlf(raw), f"{name} must use pure CRLF"
        text = raw.decode("utf-8")
        assert not ERRORLEVEL_NUM_RE.search(text)
        assert not IF_ERRORLEVEL_RE.search(text)
        assert "enabledelayedexpansion" not in text.lower()
        assert 'set "ERRORLEVEL="' in text


def test_android_gradle_enforces_release_signing_unless_allow_unsigned() -> None:
    gradle = (REPO_ROOT / "android" / "app" / "build.gradle.kts").read_text(encoding="utf-8")
    assert "allowUnsigned" in gradle
    assert "GradleException" in gradle
    assert "!hasReleaseSigning && !allowUnsignedRelease" in gradle
