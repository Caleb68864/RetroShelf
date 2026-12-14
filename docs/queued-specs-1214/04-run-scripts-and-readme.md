Depends: none
Verify: tests/test_polish_docs.py
Requires: tests/test_polish_docs.py

# 04 Bare-metal run scripts and README config table

Roadmap items P11 and P12 ("Polish review" in docs/ROADMAP.md).
- P11: run.sh and run.bat: if STATE_DIR and CACHE_DIR are not already set, default them to `./data/config` and `./data/cache` (create the directories). Docker unaffected (Dockerfile/compose set their own).
- P12: README.md configuration table gets rows for STATE_DIR, CACHE_DIR, COVER_MAX_EDGE (default 320), COVER_JPEG_QUALITY (80), READER_IMAGE_MAX_EDGE (1024, 256-4096), PER_DEVICE_POSITIONS (off), EPUB_CSS (off), UPSTREAM_USER_AGENT, BRIDGE_PUBLIC_URL. Read app/config.py for the true names, defaults and meaning; do not guess. Match the existing table's format.
- tests/test_polish_docs.py: (1) every environment variable name read in app/config.py via os.environ/getenv/_env helpers (inspect how it reads them) appears in README.md; (2) run.sh text contains STATE_DIR and CACHE_DIR defaults. If (1) finds names that are intentionally undocumented, list them in an explicit allowlist in the test with a comment.

Allowed files: run.sh, run.bat, README.md, tests/test_polish_docs.py (new).
