"""Docs/launcher polish checks: README covers every config env var; run.sh sets dirs."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent

# Env vars read in app/config.py that are intentionally not in the README.
UNDOCUMENTED: set[str] = set()


def _config_env_names() -> set[str]:
    src = (ROOT / "app" / "config.py").read_text(encoding="utf-8")
    return set(re.findall(r"""\b(?:e|env|environ)\.get\(\s*["']([A-Z][A-Z0-9_]+)["']""", src)) | set(
        re.findall(r"""os\.(?:environ\.get|getenv)\(\s*["']([A-Z][A-Z0-9_]+)["']""", src)
    )


def test_config_env_names_found():
    assert {"STATE_DIR", "CACHE_DIR", "KAVITA_OPDS_URL"} <= _config_env_names()


def test_readme_documents_every_config_env_var():
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    missing = sorted(n for n in _config_env_names() - UNDOCUMENTED if n not in readme)
    assert not missing, f"undocumented in README.md: {missing}"


def test_run_sh_defaults_state_and_cache_dirs():
    text = (ROOT / "run.sh").read_text(encoding="utf-8")
    assert "STATE_DIR" in text and "CACHE_DIR" in text
    assert "./data/config" in text and "./data/cache" in text


def test_run_bat_defaults_state_and_cache_dirs():
    text = (ROOT / "run.bat").read_text(encoding="utf-8")
    assert "STATE_DIR" in text and "CACHE_DIR" in text
