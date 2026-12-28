"""RetroShelf FastAPI application: routes, lifespan, middleware, feed cache,
and the opds→ids→render→download wiring.

Everything the iPad sees is a bridge id; the Kavita apiKey is held server-side
and never appears in a response body. Every decoded id is re-validated through
the SSRF guard before any upstream fetch. [C-3][C-6][H-2]

:var log: Module-level logger named ``retroshelf``.
:var _OPEN_PREFIXES: Path prefixes that bypass access-key / IP-allowlist
    middleware (health check and static assets). [M-7]
"""
from __future__ import annotations

import asyncio
import gzip
import json
import logging
import os
import random
import re
import secrets
import shutil
import time
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from typing import Any
from urllib.parse import parse_qs, quote, urlsplit

from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException
from fastapi.responses import (
    HTMLResponse,
    PlainTextResponse,
    RedirectResponse,
    Response,
)
from fastapi.staticfiles import StaticFiles

from . import __version__, accounts, opds
from .config import Config, ConfigError, FeedSource, load_config, origin_tuple
from .download import (
    EPUB_MIME,
    PDF_MIME,
    format_of,
    head_cover,
    head_download,
    stream_cover,
    stream_download,
)
from .download import (
    _safe_image_type,
)
from .errors import (
    BadIdError,
    KavitaError,
    PdfNoTextError,
    ReaderError,
    RetroShelfError,
    SsrfError,
)
from .ids import IdCodec
from .kavita import KavitaClient, build_client
from .opds import OpdsParseError
from .publish import ACQ_TYPE, NAV_TYPE, build_feed
from .reader import (
    DEFAULT_SPLIT,
    SEARCH_MIN_QUERY,
    SPLIT_TARGETS,
    Manifest,
    first_readable_chapter,
    in_main_flow,
    load_chapter,
    load_chapter_anchors,
    load_manifest,
    part_containing,
    parts_for,
    percent_of,
    search_book,
    shelve_book,
    shelve_cbz_book,
    shelve_html_book,
    shelve_pdf_book,
)
from . import reader as reader_module
from .render import STATIC_DIR, templates
from .security import access_key_ok, ip_allowed, sanitize_filename
from .store import AVATAR_SHAPES, PROFILE_COLORS, Store, book_key
from .throttle import LoginThrottle

log = logging.getLogger("retroshelf")

# Per-device reading positions (opt-in): a random id, never derived from
# anything about the device or the user.
_DEVICE_COOKIE = "rs_device"
_DEVICE_ID_RE = re.compile(r"^[0-9a-f]{16,64}$")

# Routes that must never be gated by the access-key / IP-allowlist middleware
# (the container HEALTHCHECK + the stylesheet). [M-7]
_OPEN_PREFIXES = ("/health", "/static")

# Cookie that remembers a validated BRIDGE_ACCESS_KEY for the rest of the visit,
# so internal links never have to carry the secret. HttpOnly and SameSite=Lax;
# both attributes are simply ignored by iOS 5/6 Safari, which has no JavaScript
# running here to protect against anyway. [SS-16]
_KEY_COOKIE = "rs_key"

# Paths reachable without a session when accounts are enabled (in addition to
# the always-open _OPEN_PREFIXES). The login/setup pages ARE the gate, so they
# must render for an unauthenticated visitor; ALLOWED_IPS still fronts them.
# Matched EXACTLY (not by prefix): these are leaf routes with no sub-paths, so a
# future route like ``/login-history`` can never be accidentally left open. [gate]
_ACCOUNTS_OPEN_PATHS = ("/login", "/setup")

# Absolute lifetime of a session cookie (30 days). Baked into the signed token
# as an absolute expiry and mirrored as the cookie Max-Age.
_SESSION_TTL = 30 * 24 * 3600

# The fixed sentinel profile id used when accounts are disabled — its reading
# state is the global, single-tenant state. Mirrors app.store's sentinel.
_SENTINEL_PROFILE = "_"

# Minimum password length accepted at setup / password-change. A LAN tool, so
# this is a floor against fat-finger blanks, not a strength policy.
_MIN_PASSWORD_LEN = 6
# Upper bound on any submitted password. PBKDF2-HMAC-SHA256 pre-hashes an
# over-long key, so a huge password is not a KDF-iteration amplifier, but hashing
# a multi-megabyte body still burns CPU/memory on every guess; bound it so login
# and password-change stay constant-cost. Comfortably above any real passphrase.
_MAX_PASSWORD_LEN = 256
# Hard ceiling on an auth POST body. Every no-JS auth form is a few hundred bytes;
# anything past this is junk or abuse and is dropped before it can be parsed or
# hashed. Enforced in :func:`_form`, so it fronts every POST route uniformly.
_MAX_FORM_BYTES = 64 * 1024

# Current-page sort keys for /feed (SS-03). Sorting only reorders the books on
# the page already fetched — pagination is upstream-driven, so we never hold the
# whole library. Navigation entries keep their order and stay grouped first.
_SORT_KEYS = ("title", "author", "format")
_FORMAT_ORDER = {"EPUB": 0, "PDF": 1}

# Upper bound on a search query. Every real title/author/series lookup is far
# shorter; anything past this is junk or abuse, and the ``/search`` query is
# percent-encoded into an upstream OPDS URL — so an unbounded value would let a
# caller inflate the upstream request (and the reflected page) without limit.
# Truncating keeps the outbound URL and the in-book scan bounded. [dos]
_MAX_SEARCH_QUERY = 256

# Reader reading-comfort preferences (cookie-driven, no-JS). Each maps to a
# body class the reader stylesheet keys off; the default (medium size, normal
# leading) needs no class. Validated against these sets before a cookie is set,
# so a crafted ``?size=`` value can never reach the template. [reading-comfort]
_READER_SIZES = ("s", "m", "l", "xl")
_READER_LEADINGS = ("tight", "normal", "roomy")
# Typography preferences (same cookie-driven, no-JS mechanism as size/leading).
# The default in each set — serif font, left alignment, normal margins — needs
# no body class, so an unset cookie renders byte-for-byte as before.
_READER_FONTS = ("serif", "sans", "mono")
_READER_ALIGNS = ("left", "justify")
_READER_MARGINS = ("normal", "narrow", "wide")

# Defence-in-depth headers applied to HTML pages only.
#
# Every one of these is *ignored* by the browsers RetroShelf exists for — iOS
# 5/6 Safari does not implement CSP, Referrer-Policy, or frame-ancestors — and
# an unknown response header has never broken an old browser. They cost the
# vintage iPad nothing and protect the modern desktop browser that an
# administrator uses to configure the same bridge. The policy is written to
# match what this app actually is: server-rendered HTML, one same-origin
# stylesheet, same-origin images, and no JavaScript at all. Notably absent is
# ``upgrade-insecure-requests`` — RetroShelf is served over plain HTTP on a
# LAN, and upgrading would break every link on the iPad.
_HTML_SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "X-Frame-Options": "DENY",
    # ``same-origin`` and not ``no-referrer``: the Back link is derived from the
    # Referer header, and it is only ever read for same-origin navigation.
    "Referrer-Policy": "same-origin",
    "Content-Security-Policy": (
        "default-src 'none'; "
        "img-src 'self' data:; "
        "style-src 'self'; "
        "form-action 'self'; "
        "base-uri 'none'; "
        "frame-ancestors 'none'"
    ),
}


# The metadata keys a book record carries through a bridge id. Projection onto
# this set keeps tokens short: a stored record's bookkeeping fields (``key``,
# ``added``, ``when``, ``feed_name``) never ride along in a URL.
_RECORD_KEYS = ("u", "m", "t", "a", "s", "c")


def _record_id(codec: IdCodec, record: dict) -> str:
    """Encode a book record as the opaque id behind ``/book/{bid}``.

    Includes per-format download info (``fmts``) when the record has it, so a
    book opened from the Reading List or the "recently sent" shelf offers the
    same download buttons as one opened from a feed.

    :param codec: The application id codec.
    :param record: A book view-record (from a feed or the store).
    :returns: An opaque token safe for a URL path segment.
    :rtype: str
    """
    slim: dict = {k: record.get(k) for k in _RECORD_KEYS}
    if record.get("fmts"):
        slim["fmts"] = record["fmts"]
    return codec.encode(json.dumps(slim, separators=(",", ":")))


def _download_record(record: dict, fm: dict) -> dict:
    """Return the single-format record encoded into a ``/download/{did}`` id.

    Combines one format's URL/MIME with the book's display metadata, so the
    download history can show a title even for ids minted per-format.

    :param record: The full book record.
    :param fm: One entry of the record's ``fmts`` list.
    :rtype: dict
    """
    return {"u": fm["u"], "m": fm.get("m"), "t": record.get("t"),
            "a": record.get("a"), "s": record.get("s"), "c": record.get("c")}


# Format token (from :func:`app.download.format_of`) -> display badge. EPUB/PDF
# are the iBooks formats; HTML/TEXT/CBZ are read-in-browser only.
_BADGES = {"epub": "EPUB", "pdf": "PDF", "html": "HTML", "text": "TEXT", "cbz": "CBZ"}

# Formats the in-browser reader can open. EPUB shelves via ``shelve_book``;
# HTML and plain text shelve via ``shelve_html_book``; PDF (text reflow) shelves
# via ``shelve_pdf_book``; CBZ comics shelve via ``shelve_cbz_book`` (one image
# page per chapter). PDF is a DUAL path — unlike the others it ALSO keeps its
# native "Open PDF" inline / Copy-to-Books download button on the book page.
_READER_FORMATS = frozenset({"epub", "html", "text", "pdf", "cbz"})


def _badge_for(fmt: str | None) -> str:
    """Return the display badge for a format token.

    :param fmt: A token from :func:`app.download.format_of`.
    :returns: ``"EPUB"``, ``"PDF"``, ``"HTML"``, ``"TEXT"``, or ``"CBZ"``
        (unknown tokens fall back to ``"EPUB"``, the historic default).
    :rtype: str
    """
    return _BADGES.get(fmt or "", "EPUB")


def _reader_shelver(record: dict):
    """Return the shelving coroutine for *record*'s format, or ``None``.

    Dispatches on :func:`app.download.format_of`: EPUB shelves via
    :func:`app.reader.shelve_book`, HTML/text via
    :func:`app.reader.shelve_html_book`, PDF (text reflow) via
    :func:`app.reader.shelve_pdf_book`, CBZ comics via
    :func:`app.reader.shelve_cbz_book`, and any unknown format is not readable
    in the browser and yields ``None``.

    :param record: A decoded book record (its ``m`` media type is inspected).
    :returns: An ``async (kc, record, cache_dir) -> Manifest`` callable, or
        ``None`` when the format cannot be read in the browser.
    """
    fmt = format_of(record.get("m", ""))
    if fmt == "epub":
        return shelve_book
    if fmt == "pdf":
        return shelve_pdf_book
    if fmt == "cbz":
        return shelve_cbz_book
    if fmt in _READER_FORMATS:  # html / text
        return shelve_html_book
    return None


def _sorted_page(entries: list[dict], sort: str) -> list[dict]:
    """Return *entries* with book entries stably reordered by *sort*.

    Navigation entries (``is_nav``) keep their original order and stay grouped
    ahead of book entries. An empty/unknown *sort* returns *entries* unchanged
    (upstream order). The sort is stable, so it never drops or duplicates rows.

    :param entries: View-model dicts from ``_to_view_model``.
    :param sort: One of :data:`_SORT_KEYS`, or ``""`` for upstream order.
    :returns: A new list; the input is not mutated.
    """
    if sort not in _SORT_KEYS:
        return entries
    navs = [e for e in entries if e["is_nav"]]
    books = [e for e in entries if not e["is_nav"]]
    if sort == "title":
        books = sorted(books, key=lambda e: (e.get("title") or "").casefold())
    elif sort == "author":
        # Empty authors sort last; otherwise case-insensitive by author.
        books = sorted(books, key=lambda e: ((e.get("author") or "") == "",
                                             (e.get("author") or "").casefold()))
    else:  # "format" — group EPUB before PDF, then by title
        books = sorted(books, key=lambda e: (_FORMAT_ORDER.get(e.get("badge") or "", 2),
                                             (e.get("title") or "").casefold()))
    return navs + books


class FeedCache:
    """Tiny bounded TTL cache keyed by the bridge feed id (NOT the apiKey URL).

    Entries older than *ttl_seconds* are considered stale and evicted on the
    next access. When the cache is at capacity the oldest entry is evicted
    before a new one is inserted.
    """

    def __init__(self, ttl_seconds: int, max_entries: int = 256) -> None:
        """Initialise the cache.

        :param ttl_seconds: Lifetime of each cached entry in seconds.
            A value of ``0`` or negative disables caching entirely.
        :type ttl_seconds: int
        :param max_entries: Maximum number of entries to hold before evicting
            the oldest one.
        :type max_entries: int
        """
        self._ttl = ttl_seconds
        self._max = max_entries
        self._data: dict[str, tuple[float, opds.Feed]] = {}

    def get(self, key: str) -> opds.Feed | None:
        """Return a cached feed if it exists and has not expired.

        :param key: The bridge feed id used as the cache key.
        :type key: str
        :returns: The cached :class:`~app.opds.Feed`, or ``None`` when the
            entry is missing, stale, or caching is disabled.
        :rtype: opds.Feed or None
        """
        if self._ttl <= 0:
            return None
        hit = self._data.get(key)
        if not hit:
            return None
        ts, feed = hit
        if time.monotonic() - ts > self._ttl:
            self._data.pop(key, None)
            return None
        return feed

    def put(self, key: str, feed: opds.Feed) -> None:
        """Store a feed in the cache, evicting the oldest entry if necessary.

        Does nothing when caching is disabled (``ttl_seconds <= 0``).

        :param key: The bridge feed id used as the cache key.
        :type key: str
        :param feed: The parsed OPDS feed to cache.
        :type feed: opds.Feed
        """
        if self._ttl <= 0:
            return
        if len(self._data) >= self._max:
            # Evict the oldest entry.
            oldest = min(self._data.items(), key=lambda kv: kv[1][0])[0]
            self._data.pop(oldest, None)
        self._data[key] = (time.monotonic(), feed)


#: Text substituted for a log line whose masking raised. The line is withheld
#: rather than emitted unmasked: this is a secret-redaction control, and the
#: only safe failure for one is to say nothing useful.
MASK_FAILED_PLACEHOLDER = "<log line withheld: secret masking failed>"

#: Process-wide census of masking failures. Not maintained by hand anywhere
#: else — :func:`mask_failure_count` is the only reader.
_mask_failures = 0

#: Set once, so reporting a masking failure cannot recurse through the very
#: formatter that failed.
_mask_failure_reported = False


def mask_failure_count() -> int:
    """Number of log lines withheld because :meth:`Config.mask` raised.

    Zero in every healthy process. A non-zero value means secret masking is
    broken and log output has been suppressed to avoid leaking — the old
    ``except Exception: pass`` reported neither fact. [H7]

    :returns: Count of masking failures since process start.
    :rtype: int
    """
    return _mask_failures


class _MaskingFormatter(logging.Formatter):
    """Wraps another formatter and redacts secrets from its *rendered* output.

    Masking happens at format time rather than on the :class:`logging.LogRecord`
    for one concrete reason. The previous implementation was a
    :class:`logging.Filter` that did ``record.msg = mask(record.getMessage())``
    followed by ``record.args = ()``. ``uvicorn.logging.AccessFormatter`` builds
    its access line by unpacking exactly five values out of ``record.args`` —
    so with the args cleared it raised ``ValueError: not enough values to
    unpack (expected 5, got 0)`` and **every HTTP request logged a traceback
    instead of an access line**, in the container too.

    A formatter cannot have that problem: it runs *after* the record has been
    rendered, sees only a finished string, and so is indifferent to how any
    particular formatter builds one. It also masks fields a record-level filter
    structurally cannot reach — ``AccessFormatter`` derives ``request_line``
    from ``args``, not from ``msg``, so masking ``msg`` never touched the part
    of the line where ``?key=…`` actually appears.

    :param inner: The formatter whose output is masked. ``None`` means the
        record is rendered with a default :class:`logging.Formatter`.
    :param cfg: Active configuration supplying :meth:`~app.config.Config.mask`.
    """

    def __init__(self, inner: logging.Formatter | None, cfg: Config) -> None:
        super().__init__()
        self.inner = inner or logging.Formatter()
        self.cfg = cfg

    def format(self, record: logging.LogRecord) -> str:
        """Render *record* through :attr:`inner`, then mask the result.

        Errors raised by :attr:`inner` are deliberately **not** caught: a
        formatter that cannot render its own records is exactly the defect this
        class exists to stop hiding, and Python's logging machinery already
        reports it. Only a failure of :meth:`~app.config.Config.mask` itself is
        contained, and then the line is withheld and counted rather than
        emitted unmasked.

        :param record: The record to render.
        :returns: The masked, fully rendered log line.
        :rtype: str
        """
        rendered = self.inner.format(record)
        try:
            return self.cfg.mask(rendered)
        except Exception:
            global _mask_failures, _mask_failure_reported
            _mask_failures += 1
            if not _mask_failure_reported:
                _mask_failure_reported = True  # set first: bounds the recursion
                log.error("secret masking failed; log lines are being withheld")
            return MASK_FAILED_PLACEHOLDER

    # -- delegation, so wrapping is transparent to callers that introspect ---
    def formatTime(self, record: logging.LogRecord, datefmt: str | None = None) -> str:
        """Delegate to the wrapped formatter."""
        return self.inner.formatTime(record, datefmt)

    def formatException(self, ei: object) -> str:
        """Delegate to the wrapped formatter."""
        return self.inner.formatException(ei)  # type: ignore[arg-type]

    def formatStack(self, stack_info: str) -> str:
        """Delegate to the wrapped formatter."""
        return self.inner.formatStack(stack_info)

    def usesTime(self) -> bool:
        """Delegate to the wrapped formatter."""
        return self.inner.usesTime()


def _install_secret_masking(cfg: Config) -> None:
    """Wrap every live logging sink's formatter in a :class:`_MaskingFormatter`.

    Secrets must not reach *any* sink, whoever emitted the record — httpx logs
    full URLs, and ``uvicorn.access`` logs the full request line, which is
    exactly where ``?key=…`` appears. Handlers are the right place to do it:
    every record that is emitted anywhere passes through some handler's
    ``format()``, including records that arrive by propagation from a logger
    this function has never heard of. [H-7]

    Idempotent. A handler already carrying a :class:`_MaskingFormatter` has its
    configuration refreshed instead of being wrapped a second time, because
    :func:`lifespan` runs once per application startup and the test suite starts
    hundreds of applications in one process. (The filter this replaced appended
    a fresh instance on every startup and never removed one.)

    ``logging.lastResort`` is included deliberately. It is the handler Python
    uses when a record reaches no handler at all, it belongs to no logger's
    ``handlers`` list, and a handler-walking installer would therefore miss it —
    a hole that the record-mutating filter this replaced did not have. It does
    not arise in practice (``lifespan`` calls ``logging.basicConfig`` first, so
    the root logger always has a handler), which is exactly why it would have
    gone unnoticed.

    Known limit, stated rather than assumed: a handler created *after* startup
    is not wrapped. Nothing in this application adds one, and uvicorn installs
    its handlers before the ASGI lifespan runs.

    :param cfg: Active configuration supplying :meth:`~app.config.Config.mask`.
    """
    manager_loggers = list(logging.Logger.manager.loggerDict.values())
    targets = [logging.getLogger()] + [
        lg for lg in manager_loggers if isinstance(lg, logging.Logger)
    ]
    for name in ("uvicorn", "uvicorn.access", "uvicorn.error", "httpx", "httpcore"):
        logger = logging.getLogger(name)
        if logger not in targets:
            targets.append(logger)
    handlers: list[logging.Handler] = [logging.lastResort] if logging.lastResort else []
    for logger in targets:
        handlers.extend(logger.handlers)
    for handler in handlers:
        existing = handler.formatter
        if isinstance(existing, _MaskingFormatter):
            existing.cfg = cfg  # refresh; never wrap a wrapper
        else:
            handler.setFormatter(_MaskingFormatter(existing, cfg))


def _account_gate(request: Request, path: str) -> Response | None:
    """Decide whether an accounts-enabled request may proceed, else redirect.

    Returns a 303 redirect to ``/setup`` (no accounts yet), ``/login`` (no valid
    session), or ``/profiles`` (signed in but no profile selected), or ``None``
    to let the request through. The login/setup pages themselves are always let
    through so an unauthenticated visitor can reach the gate.

    The session cookie is decoded and MAC-verified by
    :func:`app.accounts.decode_session`; a tampered, malformed, or expired
    cookie decodes to ``None`` (→ ``/login``). A still-unexpired cookie is
    additionally rejected when the account is gone or its ``token_version`` was
    bumped (password change / sign-out-everywhere), so old cookies cannot
    outlive a revocation.

    :param request: The incoming request (its ``app.state`` holds the store and
        session secret).
    :param path: The request path already extracted by the middleware.
    :returns: A redirect :class:`~fastapi.responses.Response`, or ``None``.
    :rtype: Response | None
    """
    if path in _ACCOUNTS_OPEN_PATHS:
        return None
    store: Store = request.app.state.store
    if not store.has_accounts():
        return RedirectResponse("/setup", status_code=303)
    secret: str = request.app.state.session_secret
    data = accounts.decode_session(secret, request.cookies.get(accounts.SESSION_COOKIE))
    if data is None:
        return RedirectResponse("/login", status_code=303)
    acct = store.get_account(data["account_id"])
    if acct is None or acct["token_version"] != data["token_version"]:
        return RedirectResponse("/login", status_code=303)
    # The session is valid. Picking a profile and signing out must work before a
    # profile is selected, so they are exempt from the profile requirement
    # (and ``/profiles`` redirecting to itself would loop).
    if path == "/profiles" or path == "/logout":
        return None
    if not data["profile_id"] or data["profile_id"] not in acct["profiles"]:
        return RedirectResponse("/profiles", status_code=303)
    return None


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """AsyncContextManager that wires shared state onto *app* at startup and
    tears it down on shutdown.

    On entry:

    * Creates and attaches an :class:`~app.kavita.KavitaClient`,
      :class:`~app.ids.IdCodec`, :class:`FeedCache`, and
      :class:`~app.store.Store` to ``app.state``.
    * Configures the root logger at the level specified by
      :attr:`~app.config.Config.log_level`.
    * Wraps every live logging handler's formatter in a
      :class:`_MaskingFormatter` so no sink can print a secret.

    On exit:

    * Closes the underlying ``httpx`` async client gracefully.

    :param app: The FastAPI application instance whose ``state`` will be
        populated.
    :type app: FastAPI
    :raises ConfigError: Propagates if the configuration is invalid (raised
        earlier by :func:`create_app`, not here directly).
    """
    cfg: Config = app.state.config
    client = build_client(user_agent=cfg.upstream_user_agent)
    app.state.http = client
    app.state.kavita = KavitaClient(cfg, client)
    app.state.ids = IdCodec(cfg.bridge_id_secret or cfg.bridge_access_key)
    # Secret that signs session cookies + derives CSRF tokens. When accounts are
    # enabled, load_config guarantees a stable BRIDGE_ID_SECRET/BRIDGE_ACCESS_KEY
    # so sessions survive restarts; the per-process random fallback only applies
    # when accounts are off (where nothing durable is signed anyway).
    app.state.session_secret = (
        cfg.bridge_id_secret or cfg.bridge_access_key or secrets.token_hex(32)
    )
    app.state.cache = FeedCache(cfg.cache_feeds_seconds)
    app.state.search_templates = {}  # per-feed-origin OpenSearch templates, cached
    app.state.store = Store(cfg.state_path)  # Reading List + download history
    # In-process brute-force throttle for /login (single-worker, no dependency,
    # resets on restart). Only consulted when accounts are enabled.
    app.state.throttle = LoginThrottle()
    logging.basicConfig(level=getattr(logging, cfg.log_level.upper(), logging.INFO))
    _install_secret_masking(cfg)
    # One triage line an operator can read at a glance: what is being fronted
    # and which optional protections are actually active in this deployment.
    log.info(
        "RetroShelf %s started: %d feed(s) [%s]; access key %s; IP allowlist %s; "
        "id secret %s; state=%s cache=%s",
        __version__, len(cfg.feeds),
        ", ".join(f"{f.name} @ {f.origin}" for f in cfg.feeds),
        "on" if cfg.bridge_access_key else "off",
        f"on ({len(cfg.allowed_ips)} rule{'s' if len(cfg.allowed_ips) != 1 else ''})"
        if cfg.allowed_ips else "off",
        "stable" if (cfg.bridge_id_secret or cfg.bridge_access_key) else "ephemeral",
        cfg.state_dir, cfg.cache_dir,
    )
    try:
        yield
    finally:
        await client.aclose()


def create_app(config: Config | None = None) -> FastAPI:
    """Build and return the configured :class:`~fastapi.FastAPI` application.

    Mounts static files, registers the HTTP middleware (IP allowlist and
    access-key gate), attaches domain-error and catch-all exception handlers,
    and delegates route registration to :func:`_register_routes`.

    :param config: Pre-built configuration object to use.  When ``None``,
        :func:`~app.config.load_config` is called to read the environment.
    :type config: Config or None
    :returns: A fully configured FastAPI application ready to be served.
    :rtype: FastAPI
    :raises ConfigError: If *config* is ``None`` and the environment is
        missing required variables (raised by :func:`~app.config.load_config`).
    """
    cfg = config or load_config()
    app = FastAPI(title="RetroShelf", lifespan=lifespan)
    app.state.config = cfg
    # The access-key middleware is defined in this create_app closure. Keep its
    # Secure-cookie setting aligned with the route-level cookie setting below.
    _cookie_secure = bool(
        cfg.bridge_public_url and cfg.bridge_public_url.lower().startswith("https://")
    )
    # The reader's image edge is read deep inside (threaded) shelving; it is
    # process-wide, like the cache it governs.
    reader_module.READER_IMAGE_MAX_EDGE = cfg.reader_image_max_edge
    reader_module.EPUB_CSS_ENABLED = cfg.epub_css
    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    # -- middleware: optional access key + IP allowlist ----------------------
    @app.middleware("http")
    async def gate(request: Request, call_next: Callable[[Request], Awaitable[Any]]) -> Response:
        """HTTP middleware: enforce IP allowlist and access-key checks.

        Requests whose path begins with any prefix in :data:`_OPEN_PREFIXES`
        (``/health``, ``/static``) are passed through unconditionally.  All
        other requests must originate from an allowed IP and supply a valid
        access key (via ``?key=`` query parameter or ``X-Access-Key`` header).

        :param request: The incoming HTTP request.
        :type request: Request
        :param call_next: ASGI callable for the next middleware or route handler.
        :returns: A 403 :class:`~fastapi.responses.Response` on access denial,
            otherwise the response produced by the downstream handler.
        :rtype: Response
        """
        path = request.url.path
        from_query = False
        if not any(path.startswith(p) for p in _OPEN_PREFIXES):
            client_ip = request.client.host if request.client else None
            if not ip_allowed(client_ip, cfg.allowed_ips):
                log.info("denied %s from %s: not in ALLOWED_IPS", _log_path(path), client_ip)
                return _error_response(request, "Forbidden", "This bridge is restricted to the local network.", 403)
            if cfg.accounts_enabled:
                # The login page supersedes BRIDGE_ACCESS_KEY: a valid session
                # (with a selected profile) is the gate. ALLOWED_IPS above still
                # fronts everything. [accounts]
                redirect = _account_gate(request, path)
                if redirect is not None:
                    return redirect
            else:
                query_key = request.query_params.get("key")
                # The key may arrive three ways: in the URL (how you first open the
                # bridge on the iPad), as a header (scripts, OPDS readers), or in
                # the cookie set on the first successful visit. Without the cookie,
                # every internal link would have to carry the secret — which
                # 403'd real navigation, and put the key in the address bar, the
                # Referer of every request, and every access-log line. [SS-16]
                provided = (query_key
                            or request.headers.get("x-access-key")
                            or request.cookies.get(_KEY_COOKIE))
                if not access_key_ok(provided, cfg.bridge_access_key):
                    log.info("denied %s from %s: missing or wrong access key",
                             path, client_ip)
                    return _error_response(
                        request, "Access key required",
                        "Append ?key=YOURKEY to the address once; "
                        "this browser will remember it.", 403)
                from_query = bool(query_key) and cfg.bridge_access_key is not None
        response = await call_next(request)
        if from_query:
            # Remember it so the rest of the visit needs no ?key= at all.
            response.set_cookie(_KEY_COOKIE, cfg.bridge_access_key, max_age=31536000,
                                httponly=True, samesite="lax", path="/",
                                secure=_secure_for(cfg, request))
        return response

    # -- middleware: static caching + HTML-only gzip (SS-04 polish) -----------
    @app.middleware("http")
    async def polish(request: Request, call_next: Callable[[Request], Awaitable[Any]]) -> Response:
        """Add a long cache header to ``/static`` and gzip HTML pages.

        Gzip is applied **only** to ``text/html`` responses when the client
        sent ``Accept-Encoding: gzip`` — the content-type is checked *before*
        the body is consumed, so streaming proxy responses (``/download``,
        ``/cover``) and any Range request are never buffered or compressed.
        This protects book import and ``206``/``Content-Range`` behaviour.
        """
        response = await call_next(request)
        if request.url.path.startswith("/static"):
            response.headers["Cache-Control"] = "public, max-age=604800"
        accepts_gzip = "gzip" in request.headers.get("accept-encoding", "")
        ctype = response.headers.get("content-type", "")
        if ctype.startswith("text/html"):
            # HTML pages only. A book stream must keep exactly the headers
            # :func:`~app.download.build_headers` chose for iOS. [SS-10]
            for name, value in _HTML_SECURITY_HEADERS.items():
                response.headers.setdefault(name, value)
        if (accepts_gzip and ctype.startswith("text/html")
                and response.status_code == 200
                and "range" not in request.headers
                and "content-encoding" not in response.headers):
            body = b"".join([chunk async for chunk in response.body_iterator])
            packed = gzip.compress(body)
            headers = dict(response.headers)
            headers.pop("content-length", None)
            headers["content-encoding"] = "gzip"
            headers["content-length"] = str(len(packed))
            vary = headers.get("vary")
            headers["vary"] = f"{vary}, Accept-Encoding" if vary else "Accept-Encoding"
            return Response(content=packed, status_code=response.status_code,
                            headers=headers, media_type=ctype)
        return response

    # -- error handlers ------------------------------------------------------
    @app.exception_handler(RetroShelfError)
    async def handle_domain_error(request: Request, exc: RetroShelfError) -> Response:
        """Exception handler for all :class:`~app.errors.RetroShelfError` subclasses.

        Maps the exception type to an HTTP status code and heading via
        :func:`_status_for`, then renders ``error.html``.  In debug mode the
        masked raw exception message is shown; otherwise a generic friendly
        message is produced by :func:`_friendly_message`.

        :param request: The request that triggered the exception.
        :type request: Request
        :param exc: The domain exception to handle.
        :type exc: RetroShelfError
        :returns: An HTML error response with the appropriate status code.
        :rtype: Response
        """
        status, heading = _status_for(exc)
        # The exception message is already masked by the raiser; mask again defensively.
        msg = cfg.mask(str(exc)) if cfg.debug else _friendly_message(exc)
        back_url = None
        reader_bid = _reader_route_bid(request.url.path)
        if reader_bid is not None:
            # A reader failure: keep the reader on the book page, and only
            # suggest iBooks when the book really is an EPUB. [P5]
            back_url = f"/book/{reader_bid}"
            if isinstance(exc, ReaderError) and not cfg.debug:
                if _record_format(request, reader_bid) in ("epub", "pdf"):
                    msg = _friendly_message(exc)
                else:
                    msg = "This book can't be opened in the reader."
        log.warning("%s on %s: %s", type(exc).__name__, _log_path(request.url.path), cfg.mask(str(exc)))
        return _error_response(request, heading, msg, status, back_url=back_url)

    _HTTP_HEADINGS = {
        400: "Bad request", 403: "Forbidden", 404: "Not found",
        405: "Not allowed", 413: "Too large", 422: "Bad request", 429: "Slow down",
    }

    @app.exception_handler(StarletteHTTPException)
    async def handle_http_error(request: Request, exc: StarletteHTTPException) -> Response:
        """Render framework HTTP errors (unknown URL, wrong method) as the
        normal HTML error page instead of raw JSON. [P4]"""
        status = exc.status_code
        if status in (204, 304) or status < 400:
            return Response(status_code=status, headers=getattr(exc, "headers", None))
        heading = _HTTP_HEADINGS.get(status, "Something went wrong")
        message = {
            404: "That page is not available.",
            405: "That action is not allowed here.",
        }.get(status, "The request could not be completed.")
        resp = _error_response(request, heading, message, status)
        for k, v in (getattr(exc, "headers", None) or {}).items():
            resp.headers[k] = v  # e.g. Allow on 405
        return resp

    @app.exception_handler(RequestValidationError)
    async def handle_validation_error(request: Request, exc: RequestValidationError) -> Response:
        """Bad path/query/form parameters: an HTML page, not a JSON dump. [P4]"""
        return _error_response(request, "Bad request",
                               "Part of that request was not valid.", 422)

    @app.exception_handler(Exception)
    async def handle_unexpected(request: Request, exc: Exception) -> Response:
        """Catch-all exception handler for any unhandled :class:`Exception`.

        Logs the full masked traceback at ``ERROR`` level but returns only a
        generic message to the client so that internal details are never leaked.
        [H9]

        :param request: The request that triggered the exception.
        :type request: Request
        :param exc: The unexpected exception.
        :type exc: Exception
        :returns: A 500 HTML error response with a generic message.
        :rtype: Response
        """
        # Fail LOUD in the logs (full type + masked detail + traceback) but never
        # leak internals to the user. [H9]
        log.exception("Unexpected %s on %s: %s", type(exc).__name__,
                      _log_path(request.url.path), cfg.mask(str(exc)))
        return _error_response(request, "Something went wrong",
                               "An unexpected error occurred. Check the server logs.", 500)

    _register_routes(app, cfg, _cookie_secure)
    return app


# One row per failure mode: (exception type, HTTP status, page heading,
# user-facing message). First match wins, so subclasses must precede their
# bases. Every message is complete and secret-free on its own — this table is
# the only place the two lookups below can drift apart, so they can't.
_ERROR_TABLE: tuple[tuple[type[Exception], int, str, str], ...] = (
    (BadIdError, 404, "Not found", "That link is not valid or has expired."),
    (SsrfError, 400, "Bad request", "That request was refused for safety."),
    (ReaderError, 502, "Can't read this book",
     "This book can't be read in the browser — use Open in iBooks instead."),
    (KavitaError, 502, "Library unavailable",
     "Could not reach your Kavita library. Check that it is running."),
    (OpdsParseError, 502, "Library unavailable", "Could not read the library feed."),
)
_ERROR_DEFAULT = (500, "Something went wrong", "Please try again.")


def _status_for(exc: Exception) -> tuple[int, str]:
    """Return the HTTP status code and page heading for *exc*.

    :param exc: The exception to classify.
    :returns: ``(status_code, heading)``.
    :rtype: tuple[int, str]
    """
    for exc_type, status, heading, _message in _ERROR_TABLE:
        if isinstance(exc, exc_type):
            return status, heading
    return _ERROR_DEFAULT[0], _ERROR_DEFAULT[1]


def _friendly_message(exc: Exception) -> str:
    """Return a safe, user-facing error message for *exc*.

    The message contains no internal details, stack traces, or secrets.
    Used by :func:`create_app` exception handlers when debug mode is off.

    :param exc: The exception to describe.
    :returns: A short string suitable for the browser error page.
    :rtype: str
    """
    for exc_type, _status, _heading, message in _ERROR_TABLE:
        if isinstance(exc, exc_type):
            return message
    return _ERROR_DEFAULT[2]


def _secure_for(cfg: Config, request: Request) -> bool:
    """Whether cookies set on this response should carry ``Secure``.

    Only when ``BRIDGE_PUBLIC_URL`` is ``https://`` **and** this request came
    in over HTTPS: directly, via ``X-Forwarded-Proto``, or through the public
    host name (a proxy that terminates TLS and does not forward the scheme).
    A device that reaches the bridge over plain HTTP on the LAN (an old iPad
    at ``http://192.168.x.x:8099``) must still be able to keep its cookies; a
    ``Secure`` cookie set over ``http://`` is silently dropped, which would
    lock it out of the access key and of sign-in. A TLS-terminating proxy
    must therefore forward ``Host`` or ``X-Forwarded-Proto`` (documented).
    """
    public = (cfg.bridge_public_url or "").strip()
    if not public.lower().startswith("https://"):
        return False
    if request.url.scheme == "https":
        return True
    proto = request.headers.get("x-forwarded-proto", "").split(",")[0].strip().lower()
    if proto:
        return proto == "https"
    def _hostport(netloc_host: str, port: int | None) -> str:
        return f"{netloc_host}:{port}" if port not in (None, 443) else netloc_host

    parts = urlsplit(public)
    public_host = _hostport((parts.hostname or "").lower(), parts.port)
    got = urlsplit("//" + request.headers.get("host", "").strip())
    host = _hostport((got.hostname or "").lower(), got.port)
    return bool(public_host) and host == public_host


def _log_path(path: str, limit: int = 200) -> str:
    """A request path made safe to write into a log line.

    Paths arrive percent-decoded, so a visitor can put newlines or control
    characters in one (``/%0a...``) and forge log lines; they can also be
    thousands of characters long. Escape non-printables and clip.
    """
    text = path if len(path) <= limit else path[:limit] + "...(clipped)"
    return text.encode("unicode_escape").decode("ascii", "replace")


_READER_PATH = re.compile(r"^/read/([A-Za-z0-9_.-]+)(?:/|$)")


def _reader_route_bid(path: str) -> str | None:
    """The book id of a ``/read/{bid}...`` path, or ``None`` for other paths."""
    m = _READER_PATH.match(path)
    return m.group(1) if m else None


def _record_format(request: Request, bid: str) -> str:
    """Format token of the book record behind *bid* ("" when undecodable)."""
    try:
        rec = json.loads(request.app.state.ids.decode(bid))
        return format_of(rec.get("m", "")) if isinstance(rec, dict) else ""
    except Exception:  # noqa: BLE001 - an error page must never raise
        return ""


def _error_response(request: Request, heading: str, message: str, status: int,
                    back_url: str | None = None) -> Response:
    """Render ``error.html`` as an :class:`~fastapi.responses.HTMLResponse`.

    :param request: The current HTTP request (required by the template engine).
    :type request: Request
    :param heading: Short error title shown as the page heading.
    :type heading: str
    :param message: Longer descriptive message shown in the error body.
    :type message: str
    :param status: HTTP status code for the response.
    :type status: int
    :param back_url: Optional same-site path for a second "Back to the book" link.
    :type back_url: str or None
    :returns: A rendered HTML response with *status* as the status code.
    :rtype: Response
    """
    return templates.TemplateResponse(
        request, "error.html",
        {"heading": heading, "message": message, "back_url": back_url}, status_code=status
    )


# Matches a sanitizer-emitted placeholder (``{IMG:n}`` / ``{CH:i}`` /
# ``{FRAG:id}``). IMG/CH values are plain decimal indexes and FRAG values are
# anchor ids bounded by :data:`app.reader._VALID_ANCHOR_ID` to
# ``[A-Za-z0-9_.-]`` — so no legitimate placeholder ever contains ``/``. The
# substitution result for IMG/CH is spliced straight into an HTML attribute and
# rendered with ``| safe``, so the regex itself refuses to match anything wider
# than a bare id (no slash): even a forged placeholder can never widen the
# emitted URL past a single path segment, independent of the input shape. [SS-04]
_PLACEHOLDER_RE = re.compile(r"\{(IMG|CH|FRAG):([A-Za-z0-9._-]+)\}")

# Matches a single OpenSearch ``{token}`` (never spanning a brace), used to strip
# optional tokens like ``{startIndex?}`` left in a search template after the
# ``{searchTerms}`` substitution. ``[^{}]*`` keeps one crafted unbalanced brace
# from consuming the rest of the URL or raising. [dos]
_OPENSEARCH_TOKEN_RE = re.compile(r"\{[^{}]*\}")


def _substitute_placeholders(
    html: str, bid: str,
    frag_resolver: Callable[[str], str] | None = None,
) -> str:
    """Replace sanitizer placeholders with concrete ``/read/{bid}/...`` URLs.

    ``{IMG:n}`` becomes ``/read/{bid}/img/{n}``; ``{CH:i}`` becomes
    ``/read/{bid}/{i}/1`` (the first part of chapter *i*); ``{FRAG:id}`` (a
    same-chapter footnote/anchor link) is resolved by *frag_resolver* to the
    ``/read/{bid}/{chapter}/{part}`` URL of the part containing the target —
    the ``id`` is used only as that resolver's lookup key and never appears in
    the emitted URL. Only characters in :data:`_PLACEHOLDER_RE`'s charset can
    appear in a substituted value, so no attacker-controlled text can widen
    the emitted URL beyond a path segment. [SS-04][footnotes]

    :param html: A joined chapter part's HTML, straight from
        :func:`app.reader.sanitize_chapter`.
    :param bid: The book's bridge id, already known-good (decoded upstream
        of this call).
    :param frag_resolver: Maps an anchor id to a same-chapter part URL. When
        ``None``, ``{FRAG:…}`` links fall back to the chapter's first part.
    :returns: *html* with every placeholder replaced by a concrete URL.
    :rtype: str
    """

    def repl(m: re.Match[str]) -> str:
        kind, value = m.group(1), m.group(2)
        if kind == "IMG":
            return f"/read/{bid}/img/{value}"
        if kind == "FRAG":
            return frag_resolver(value) if frag_resolver is not None else f"/read/{bid}/0/1"
        return f"/read/{bid}/{value}/1"

    return _PLACEHOLDER_RE.sub(repl, html)


def _register_routes(app: FastAPI, cfg: Config, cookie_secure: bool = False) -> None:
    """Register all URL routes on *app* using *cfg* for configuration.

    Defines and registers:

    * Private helper closures (``kc``, ``codec``, ``store``) for extracting
      shared state from the request.
    * ``_to_view_model`` — translates a parsed OPDS feed into template dicts.
    * ``_load_feed`` — cache-aware feed fetcher.
    * ``_do_download`` — shared download/HEAD logic reused by all download routes.
    * All page, download, cover, health, and search route handlers.

    :param app: The FastAPI application to register routes on.
    :type app: FastAPI
    :param cfg: Active application configuration used inside route closures.
    :type cfg: Config
    :param cookie_secure: Whether cookies should carry the Secure attribute.
    :type cookie_secure: bool
    """

    def kc(request: Request) -> KavitaClient:
        """Return the :class:`~app.kavita.KavitaClient` stored on *request.app.state*.

        :param request: The current HTTP request.
        :type request: Request
        :returns: The shared Kavita client for this application instance.
        :rtype: KavitaClient
        """
        return request.app.state.kavita

    def codec(request: Request) -> IdCodec:
        """Return the :class:`~app.ids.IdCodec` stored on *request.app.state*.

        :param request: The current HTTP request.
        :type request: Request
        :returns: The shared id codec for this application instance.
        :rtype: IdCodec
        """
        return request.app.state.ids

    def store(request: Request) -> Store:
        """Return the :class:`~app.store.Store` (Reading List + history)."""
        return request.app.state.store

    # -- accounts: sessions, CSRF, and the auth routes -----------------------
    # Mark the session cookie Secure only when the bridge is fronted by HTTPS, so
    # a TLS deployment never leaks the cookie in cleartext while the default
    # plain-HTTP LAN deployment (where a Secure cookie would simply never be sent)
    # keeps working. [cookie-hardening]
    _cookie_secure = bool(
        cfg.bridge_public_url and cfg.bridge_public_url.lower().startswith("https://")
    )

    def session_secret(request: Request) -> str:
        """Return the process's session-signing secret from ``app.state``."""
        return request.app.state.session_secret

    def current_session(request: Request) -> dict | None:
        """Return the caller's live session, or ``None`` when not signed in.

        Decodes and MAC-verifies the session cookie, then re-checks it against
        the store: the account must still exist and its ``token_version`` must
        match, so a password change or sign-out-everywhere invalidates the
        cookie even before it expires. Returns ``None`` (never raises) when
        accounts are off or the cookie is absent/tampered/expired/revoked.

        :param request: The incoming request.
        :returns: ``{"account_id", "profile_id", "token_version", "expiry",
            "account"}`` (the public account view) or ``None``.
        :rtype: dict | None
        """
        if not cfg.accounts_enabled:
            return None
        data = accounts.decode_session(
            session_secret(request), request.cookies.get(accounts.SESSION_COOKIE)
        )
        if data is None:
            return None
        acct = store(request).get_account(data["account_id"])
        if acct is None or acct["token_version"] != data["token_version"]:
            return None
        return {**data, "account": acct}

    def current_profile_id(request: Request) -> str:
        """Return the reading-state profile id for this request.

        Accounts off → the fixed sentinel (global, single-tenant state). Accounts
        on → the session's selected profile, validated to belong to the session
        account. The gated reader routes always run behind
        :func:`_account_gate`, which guarantees a selected profile, so the
        sentinel fallback here is only a safety net off the gated path and never
        crosses one account's state into another's.

        :param request: The incoming request.
        :returns: A profile id, or the sentinel.
        :rtype: str
        """
        if not cfg.accounts_enabled:
            return _SENTINEL_PROFILE
        sess = current_session(request)
        if sess and sess["profile_id"] and sess["profile_id"] in sess["account"]["profiles"]:
            return sess["profile_id"]
        return _SENTINEL_PROFILE

    async def _form(request: Request) -> dict[str, str]:
        """Parse an ``application/x-www-form-urlencoded`` POST body.

        Parsed by hand with :func:`urllib.parse.parse_qs` rather than
        ``request.form()`` so the app needs no ``python-multipart`` dependency —
        the no-JS ``<form method="post">`` used throughout always url-encodes.
        The first value is kept for each field.

        :param request: The incoming request.
        :returns: A flat ``{field: value}`` mapping.
        :rtype: dict[str, str]
        """
        # Reject an honestly-declared oversized body BEFORE reading it, so a
        # multi-MB payload is never buffered into memory. [dos]
        declared = request.headers.get("content-length")
        if declared is not None and declared.isdigit() and int(declared) > _MAX_FORM_BYTES:
            log.info("dropped oversized POST body (declared %s bytes) on %s",
                     declared, request.url.path)
            return {}
        raw = await request.body()
        # Backstop for a chunked/undeclared body: an auth form is tiny, so an
        # oversized read is junk or abuse. Drop it before parsing so no route
        # hashes a huge payload. An empty dict fails the CSRF check downstream. [dos]
        if len(raw) > _MAX_FORM_BYTES:
            log.info("dropped oversized POST body (%d bytes) on %s",
                     len(raw), request.url.path)
            return {}
        parsed = parse_qs(raw.decode("utf-8", "replace"), keep_blank_values=True)
        return {k: v[0] for k, v in parsed.items()}

    def _csrf_binding(request: Request) -> str:
        """Return the CSRF binding (the current session cookie value, or ``""``)."""
        return request.cookies.get(accounts.SESSION_COOKIE) or ""

    def _csrf_field(request: Request) -> str:
        """Return the CSRF token a form on this request must echo back."""
        return accounts.csrf_token(session_secret(request), _csrf_binding(request))

    def _csrf_ok(request: Request, form: dict[str, str]) -> bool:
        """Constant-time check of a submitted ``_csrf`` field for this request."""
        return accounts.csrf_ok(
            session_secret(request), _csrf_binding(request), form.get("_csrf")
        )

    def _csrf_refused(request: Request) -> Response:
        """Return the uniform 403 for a missing/wrong CSRF token."""
        log.info("rejected POST without a valid CSRF token on %s", _log_path(request.url.path))
        return _error_response(
            request, "Refused",
            "That form could not be verified. Go back to a RetroShelf page and "
            "try again.", 403,
        )

    def _mint_session(request: Request, resp: Response, account_id: str,
                      profile_id: str, token_version: int) -> None:
        """Set the HttpOnly, SameSite=Lax session cookie on *resp*.

        The absolute expiry is baked into the signed token and mirrored as the
        cookie ``Max-Age``. The ``Secure`` attribute is set only when the bridge
        is fronted by HTTPS and this request arrived over it (see ``_secure_for``), so the
        session cookie is never sent in cleartext on a TLS deployment — while a
        plain-HTTP LAN deployment (the default) is unaffected, since a ``Secure``
        cookie would never be sent over its ``http://`` links.

        :param request: The incoming request (for the session secret).
        :param resp: The response to set the cookie on.
        :param account_id: The signed-in account.
        :param profile_id: The selected profile id, or ``""`` before selection.
        :param token_version: The account's current token version.
        """
        expiry = int(time.time()) + _SESSION_TTL
        token = accounts.encode_session(
            session_secret(request), account_id, profile_id, token_version, expiry
        )
        resp.set_cookie(accounts.SESSION_COOKIE, token, max_age=_SESSION_TTL,
                        httponly=True, samesite="lax", path="/",
                        secure=_secure_for(cfg, request))

    def _clear_session(resp: Response) -> None:
        """Clear the session cookie on *resp*."""
        resp.delete_cookie(accounts.SESSION_COOKIE, path="/")

    def _accounts_off_404(request: Request) -> Response:
        """The 404 shown for an auth route when accounts are disabled."""
        return _error_response(request, "Not found", "That page is not available.", 404)

    def _password_error(password: str, confirm: str) -> str | None:
        """Return a user-facing error for a new password, or ``None`` if valid."""
        if len(password) < _MIN_PASSWORD_LEN:
            return f"Password must be at least {_MIN_PASSWORD_LEN} characters."
        if len(password) > _MAX_PASSWORD_LEN:
            return f"Password must be at most {_MAX_PASSWORD_LEN} characters."
        if password != confirm:
            return "The two passwords do not match."
        return None

    def _client_ip(request: Request) -> str | None:
        """Return the direct socket address of the caller, or ``None``.

        Deliberately the raw peer address, not any ``X-Forwarded-For`` header —
        the throttle must key on something the caller cannot spoof, matching the
        IP-allowlist's direct-socket stance. [throttle]
        """
        return request.client.host if request.client else None

    def login_throttle(request: Request) -> LoginThrottle | None:
        """Return the shared login throttle, or ``None`` when unavailable.

        Absent only in tests that build ``app.state`` by hand and opt out of
        throttling; production always attaches one in :func:`lifespan`.
        """
        return getattr(request.app.state, "throttle", None)

    @app.get("/setup", response_class=HTMLResponse)
    async def setup_get(request: Request) -> Response:
        """GET ``/setup`` — first-run form to create the admin account."""
        if not cfg.accounts_enabled:
            return _accounts_off_404(request)
        if store(request).has_accounts():
            return RedirectResponse("/login", status_code=303)
        return templates.TemplateResponse(
            request, "setup.html", {"csrf": _csrf_field(request), "error": None})

    @app.post("/setup")
    async def setup_post(request: Request) -> Response:
        """POST ``/setup`` — create the admin, adopt any global state, sign in."""
        if not cfg.accounts_enabled:
            return _accounts_off_404(request)
        if store(request).has_accounts():
            return RedirectResponse("/login", status_code=303)
        form = await _form(request)
        if not _csrf_ok(request, form):
            return _csrf_refused(request)
        username = (form.get("username") or "").strip()
        password = form.get("password") or ""
        confirm = form.get("confirm") or ""

        def _fail(msg: str) -> Response:
            return templates.TemplateResponse(
                request, "setup.html", {"csrf": _csrf_field(request), "error": msg},
                status_code=400)

        if not username:
            return _fail("Enter a username.")
        pw_err = _password_error(password, confirm)
        if pw_err:
            return _fail(pw_err)
        try:
            account_id = store(request).create_account(username, password)
        except ValueError as exc:
            return _fail(str(exc))
        profile_id = store(request).add_profile(account_id, username, PROFILE_COLORS[0])
        # Adopt any reading state accumulated before accounts were enabled.
        store(request).migrate_global_state_into(profile_id)
        acct = store(request).get_account(account_id)
        assert acct is not None  # just created
        resp: Response = RedirectResponse("/", status_code=303)
        _mint_session(request, resp, account_id, profile_id, acct["token_version"])
        return resp

    @app.get("/login", response_class=HTMLResponse)
    async def login_get(request: Request) -> Response:
        """GET ``/login`` — the username/password gate."""
        if not cfg.accounts_enabled:
            return _accounts_off_404(request)
        if not store(request).has_accounts():
            return RedirectResponse("/setup", status_code=303)
        sess = current_session(request)
        if sess is not None and sess["profile_id"] in sess["account"]["profiles"]:
            return RedirectResponse("/", status_code=303)
        return templates.TemplateResponse(
            request, "login.html", {"csrf": _csrf_field(request), "error": None})

    @app.post("/login")
    async def login_post(request: Request) -> Response:
        """POST ``/login`` — verify credentials, mint a session, pick a profile."""
        if not cfg.accounts_enabled:
            return _accounts_off_404(request)
        if not store(request).has_accounts():
            return RedirectResponse("/setup", status_code=303)
        form = await _form(request)
        if not _csrf_ok(request, form):
            return _csrf_refused(request)
        username = (form.get("username") or "").strip()
        password = form.get("password") or ""
        ip = _client_ip(request)
        throttle = login_throttle(request)

        def _wrong() -> Response:
            # One uniform error for unknown-user and wrong-password alike; the
            # store already burned equal PBKDF2 work either way. [no-enumeration]
            return templates.TemplateResponse(
                request, "login.html",
                {"csrf": _csrf_field(request), "error": "Wrong username or password."},
                status_code=401)

        # Hard IP lockout: refuse before any hashing. The message is keyed on the
        # device, never the username, so it cannot reveal whether a username
        # exists — the no-enumeration property is preserved. [brute-force]
        if throttle is not None and throttle.locked(ip):
            log.info("login refused: address %s is rate-limited", ip)
            return templates.TemplateResponse(
                request, "login.html",
                {"csrf": _csrf_field(request),
                 "error": "Too many sign-in attempts from this device. "
                          "Wait a few minutes and try again."},
                status_code=429)
        # An over-long password is bounded before it can reach the KDF, so a
        # crafted giant password cannot make a single guess expensive. [dos]
        if len(password) > _MAX_PASSWORD_LEN:
            if throttle is not None:
                throttle.record_failure(username, ip)
            log.info("failed login for %r from %s (over-long password)",
                     username[:64], ip)
            return _wrong()
        account_id = store(request).verify_login(username, password)
        if account_id is None:
            if throttle is not None:
                throttle.record_failure(username, ip)
                # Escalating, non-blocking tarpit; slows guessing without ever
                # locking a real user out (a correct password still gets in).
                await asyncio.sleep(throttle.tarpit_delay(username))
            log.info("failed login for %r from %s", username[:64], ip)
            return _wrong()
        if throttle is not None:
            throttle.record_success(username, ip)
        acct = store(request).get_account(account_id)
        assert acct is not None  # just verified
        resp: Response = RedirectResponse("/profiles", status_code=303)
        _mint_session(request, resp, account_id, "", acct["token_version"])
        return resp

    @app.post("/logout")
    async def logout(request: Request) -> Response:
        """POST ``/logout`` — clear the session cookie and return to login."""
        if not cfg.accounts_enabled:
            return _accounts_off_404(request)
        form = await _form(request)
        if not _csrf_ok(request, form):
            return _csrf_refused(request)
        resp: Response = RedirectResponse("/login", status_code=303)
        _clear_session(resp)
        return resp

    @app.get("/profiles", response_class=HTMLResponse)
    async def profiles_get(request: Request) -> Response:
        """GET ``/profiles`` — list this account's profiles and offer to add one."""
        if not cfg.accounts_enabled:
            return _accounts_off_404(request)
        sess = current_session(request)
        if sess is None:
            return RedirectResponse("/login", status_code=303)
        acct = sess["account"]
        profiles = [{"id": pid, "name": p["name"], "color": p["color"],
                     "avatar_url": _avatar_url(p), "has_pin": bool(p.get("has_pin"))}
                    for pid, p in acct["profiles"].items()]
        return templates.TemplateResponse(request, "profiles.html", {
            "csrf": _csrf_field(request), "profiles": profiles,
            "colors": PROFILE_COLORS, "username": acct["username"], "error": None,
        })

    @app.post("/profiles")
    async def profiles_post(request: Request) -> Response:
        """POST ``/profiles`` — add a profile, or select one (re-minting the
        session with that profile). Selecting is guarded by the cross-account
        isolation check, so only the session account's own profiles are ever
        reachable."""
        if not cfg.accounts_enabled:
            return _accounts_off_404(request)
        sess = current_session(request)
        if sess is None:
            return RedirectResponse("/login", status_code=303)
        form = await _form(request)
        if not _csrf_ok(request, form):
            return _csrf_refused(request)
        acct = sess["account"]
        account_id = acct["account_id"]

        def _fail(msg: str) -> Response:
            # No successful mutation reaches _fail, so the session's account
            # snapshot is an accurate profile list to re-render.
            profiles = [{"id": pid, "name": p["name"], "color": p["color"],
                         "avatar_url": _avatar_url(p), "has_pin": bool(p.get("has_pin"))}
                        for pid, p in acct["profiles"].items()]
            return templates.TemplateResponse(request, "profiles.html", {
                "csrf": _csrf_field(request), "profiles": profiles,
                "colors": PROFILE_COLORS, "username": acct["username"], "error": msg,
            }, status_code=400)

        if form.get("action") == "add":
            name = (form.get("name") or "").strip()
            if not name:
                return _fail("Enter a name for the profile.")
            color = form.get("color") or ""
            try:
                store(request).add_profile(account_id, name, color)
            except (ValueError, KeyError) as exc:
                return _fail(str(exc) or "Could not add that profile.")
            return RedirectResponse("/profiles", status_code=303)
        # Select a profile: it MUST belong to the session account. [isolation]
        profile_id = form.get("profile_id") or ""
        if not store(request).profile_belongs(account_id, profile_id):
            return _fail("That profile is not available.")
        if acct["profiles"].get(profile_id, {}).get("has_pin"):
            refusal = _pin_check(request, account_id, profile_id, form.get("pin") or "",
                                 allow_password=False)
            if refusal:
                return _fail(refusal)
        resp: Response = RedirectResponse("/", status_code=303)
        _mint_session(request, resp, account_id, profile_id, acct["token_version"])
        return resp

    def pin_throttle(request: Request) -> LoginThrottle:
        """The PIN-attempt throttle, separate from the login one: at most 5
        wrong tries per profile (and per address) in 15 minutes."""
        th = getattr(request.app.state, "pin_throttle", None)
        if th is None:
            th = request.app.state.pin_throttle = LoginThrottle(hard_max_ip=5)
        return th

    def _pin_check(request: Request, account_id: str, profile_id: str, value: str, *,
                   allow_password: bool) -> str | None:
        """Check a profile PIN (or, with *allow_password*, the account
        password instead, for a forgotten PIN). Returns an error message, or
        ``None`` when it passes. Rate-limited per profile and per address."""
        th = pin_throttle(request)
        key = f"pin:{account_id}:{profile_id}"
        ip = _client_ip(request)
        if th.locked(key) or th.locked(ip):
            return "Too many wrong tries. Wait 15 minutes and try again."
        ok = store(request).verify_pin(account_id, profile_id, value) or (
            allow_password and store(request).verify_account_password(account_id, value))
        if not ok:
            th.record_failure(key, key)
            th.record_failure("", ip)
            return "That PIN is wrong."
        th.record_success(key, key)
        return None

    def _account_context(request: Request, account: dict, *,
                         error: str | None = None, message: str | None = None) -> dict:
        """Build the ``account.html`` template context for *account*."""
        current_pid = current_profile_id(request)
        profiles = [{"id": pid, "name": p["name"], "color": p["color"],
                     "current": pid == current_pid, "avatar": p.get("avatar") or AVATAR_SHAPES[0],
                     "has_pin": bool(p.get("has_pin")),
                     "avatar_url": _avatar_url(p)}
                    for pid, p in account["profiles"].items()]
        return {
            "csrf": _csrf_field(request), "profiles": profiles,
            "colors": PROFILE_COLORS, "avatars": AVATAR_SHAPES, "username": account["username"],
            "is_admin": account["is_admin"], "can_delete": len(profiles) > 1,
            "error": error, "message": message,
            "self_id": account["account_id"],
            # Admin-only: the other accounts it can manage. Never itself: its
            # own password goes through "Change your password", which demands
            # the current one. Public views only; no hash/salt reaches here.
            "others": ([{"id": a["account_id"], "username": a["username"],
                         "is_admin": a["is_admin"]}
                        for a in store(request).list_accounts()
                        if a["account_id"] != account["account_id"]]
                       if account["is_admin"] else []),
        }

    @app.get("/account", response_class=HTMLResponse)
    async def account_get(request: Request) -> Response:
        """GET ``/account`` — manage profiles, change password, (admin) add users."""
        if not cfg.accounts_enabled:
            return _accounts_off_404(request)
        sess = current_session(request)
        if sess is None:
            return RedirectResponse("/login", status_code=303)
        return templates.TemplateResponse(
            request, "account.html", _account_context(request, sess["account"]))

    # -- Admin dashboard (plain HTML tables and forms) ----------------------
    def _admin_session(request: Request) -> tuple[dict | None, Response | None]:
        """``(session, None)`` for a signed-in admin, else ``(None, response)``:
        404 with accounts off, the login page without a session, 403 for a
        non-admin. Admin rights are re-read from the store on every request."""
        if not cfg.accounts_enabled:
            return None, _accounts_off_404(request)
        sess = current_session(request)
        if sess is None:
            return None, RedirectResponse("/login", status_code=303)
        if not sess["account"]["is_admin"]:
            return None, _error_response(request, "Forbidden", "Only an admin can open this page.", 403)
        return sess, None

    def _admin_context(request: Request, *, message: str | None = None,
                       error: str | None = None) -> dict:
        accounts_rows = [{"username": a["username"], "is_admin": a["is_admin"],
                          "profiles": len(a["profiles"])}
                         for a in store(request).list_accounts()]
        reader_books, reader_bytes = _dir_usage(os.path.join(cfg.cache_dir, "reader"), top_dirs=True)
        cover_files, cover_bytes = _dir_usage(os.path.join(cfg.cache_dir, "covers"))
        try:
            state_bytes = os.path.getsize(cfg.state_path)
        except OSError:
            state_bytes = 0
        settings = [
            ("Libraries", ", ".join(f.name for f in cfg.feeds)),
            ("Covers shown", "yes" if cfg.show_covers else "no"),
            ("Cover size / JPEG quality", f"{cfg.cover_max_edge}px / {cfg.cover_jpeg_quality}"),
            ("Reader image size", f"{cfg.reader_image_max_edge}px"),
            ("Book CSS (EPUB_CSS)", "on" if cfg.epub_css else "off"),
            ("Per-device positions", "on" if cfg.per_device_positions else "off"),
            ("Access limited to", ", ".join(map(str, cfg.allowed_ips)) if cfg.allowed_ips else "any address"),
        ]
        return {
            "csrf": _csrf_field(request), "accounts": accounts_rows,
            "storage": [
                ("Shelved books (reader cache)", reader_books, _human_size(reader_bytes)),
                ("Cached covers", cover_files, _human_size(cover_bytes)),
                ("Reading state file", 1 if state_bytes else 0, _human_size(state_bytes)),
            ],
            "settings": settings, "version": __version__,
            "message": message, "error": error,
        }

    @app.get("/admin", response_class=HTMLResponse)
    async def admin_get(request: Request) -> Response:
        """GET ``/admin`` — the admin dashboard: accounts, storage, settings."""
        _sess, refusal = _admin_session(request)
        if refusal is not None:
            return refusal
        return templates.TemplateResponse(request, "admin.html", _admin_context(request))

    @app.post("/admin")
    async def admin_post(request: Request) -> Response:
        """POST ``/admin`` — clear the reader or cover cache (admin, CSRF,
        confirm box). Caches only: reading positions, bookmarks and shelves
        live in the state file and are untouched."""
        _sess, refusal = _admin_session(request)
        if refusal is not None:
            return refusal
        form = await _form(request)
        if not _csrf_ok(request, form):
            return _csrf_refused(request)
        action = form.get("action")
        target = {"clear_reader_cache": "reader", "clear_cover_cache": "covers"}.get(action or "")
        if target is None:
            return templates.TemplateResponse(request, "admin.html", _admin_context(
                request, error="Unknown action."), status_code=400)
        if form.get("confirm") != "yes":
            return templates.TemplateResponse(request, "admin.html", _admin_context(
                request, error="Tick the box to confirm."), status_code=400)
        removed = _clear_cache_dir(os.path.join(cfg.cache_dir, target))
        log.info("admin cleared the %s cache (%d entries)", target, removed)
        label = "reader" if target == "reader" else "cover"
        return templates.TemplateResponse(request, "admin.html", _admin_context(
            request, message=f"Cleared the {label} cache ({removed} entries)."))

    def _clear_login_tarpit(request: Request, username: str) -> None:
        """Clear *username*'s per-username login tarpit (case-insensitive).

        Used when an admin resets or deletes an account. The per-IP lockout is
        left alone on purpose: it tracks an address, not this account.
        """
        th = login_throttle(request)
        if th is not None:
            th.record_success(username, None)

    @app.post("/account")
    async def account_post(request: Request) -> Response:
        """POST ``/account`` — profile CRUD, own-password change, admin add-account.

        Every branch is scoped to the session account (``account_id`` from the
        signed session, never from the form), so profile edits can only ever
        touch the caller's own profiles. Creating another account is admin-only.
        """
        if not cfg.accounts_enabled:
            return _accounts_off_404(request)
        sess = current_session(request)
        if sess is None:
            return RedirectResponse("/login", status_code=303)
        form = await _form(request)
        if not _csrf_ok(request, form):
            return _csrf_refused(request)
        acct = sess["account"]
        account_id = acct["account_id"]
        action = form.get("action")

        def _render(*, error: str | None = None, message: str | None = None,
                    status: int = 200) -> Response:
            fresh = store(request).get_account(account_id) or acct
            return templates.TemplateResponse(
                request, "account.html",
                _account_context(request, fresh, error=error, message=message),
                status_code=status)

        if action == "add_profile":
            name = (form.get("name") or "").strip()
            if not name:
                return _render(error="Enter a name for the profile.", status=400)
            try:
                store(request).add_profile(account_id, name, form.get("color") or "")
            except (ValueError, KeyError) as exc:
                return _render(error=str(exc) or "Could not add that profile.", status=400)
            return _render(message="Profile added.")

        if action == "set_avatar":
            try:
                ok = store(request).set_avatar(account_id, form.get("profile_id") or "",
                                               form.get("avatar") or "")
            except ValueError as exc:
                return _render(error=str(exc), status=400)
            if not ok:
                return _render(error="That profile is not available.", status=400)
            return _render(message="Picture changed.")

        if action == "rename_profile":
            profile_id = form.get("profile_id") or ""
            name = (form.get("name") or "").strip()
            if not name:
                return _render(error="Enter a new name.", status=400)
            if not store(request).rename_profile(account_id, profile_id, name):
                return _render(error="That profile is not available.", status=400)
            return _render(message="Profile renamed.")

        def _profile_has_pin(pid: str) -> bool:
            fresh = store(request).get_account(account_id) or acct
            return bool(fresh["profiles"].get(pid, {}).get("has_pin"))

        if action in ("set_pin", "clear_pin"):
            profile_id = form.get("profile_id") or ""
            if not store(request).profile_belongs(account_id, profile_id):
                return _render(error="That profile is not available.", status=400)
            # Changing or removing an existing PIN needs that PIN, or the
            # account password if it was forgotten.
            if _profile_has_pin(profile_id):
                refusal = _pin_check(request, account_id, profile_id,
                                     form.get("current") or "", allow_password=True)
                if refusal:
                    return _render(error=refusal, status=400)
            if action == "clear_pin":
                store(request).clear_pin(account_id, profile_id)
                return _render(message="PIN removed.")
            pin, confirm = form.get("pin") or "", form.get("confirm") or ""
            if pin != confirm:
                return _render(error="The two PINs do not match.", status=400)
            try:
                store(request).set_pin(account_id, profile_id, pin)
            except ValueError as exc:
                return _render(error=str(exc), status=400)
            return _render(message="PIN set.")

        if action == "delete_profile":
            profile_id = form.get("profile_id") or ""
            if not store(request).profile_belongs(account_id, profile_id):
                return _render(error="That profile is not available.", status=400)
            if _profile_has_pin(profile_id):
                refusal = _pin_check(request, account_id, profile_id,
                                     form.get("current") or "", allow_password=True)
                if refusal:
                    return _render(error=refusal, status=400)
            try:
                store(request).delete_profile(account_id, profile_id)
            except ValueError as exc:
                return _render(error=str(exc), status=400)
            # Deleting the profile the session is on: send them to re-pick.
            if profile_id == sess["profile_id"]:
                return RedirectResponse("/profiles", status_code=303)
            return _render(message="Profile deleted.")

        if action == "password":
            current = form.get("current") or ""
            new = form.get("new") or ""
            confirm = form.get("confirm") or ""
            # Throttled exactly like /login, sharing its state: a valid session
            # cookie must not buy free guesses at the current password. Same
            # per-IP hard lock, same per-username tarpit (keyed on the account's
            # username, case-insensitive), and a correct current password
            # clears both, as a successful login does. [brute-force]
            username = acct["username"]
            ip = _client_ip(request)
            throttle = login_throttle(request)
            if throttle is not None and throttle.locked(ip):
                log.info("password change refused: address %s is rate-limited", ip)
                return _render(error="Too many password attempts from this device. "
                                     "Wait a few minutes and try again.", status=429)
            # An over-long current password is bounded before it can reach the
            # KDF, exactly as /login does: it counts as a failure (no tarpit
            # sleep, no hashing) and gets the same wrong-password answer. [dos]
            if len(current) > _MAX_PASSWORD_LEN:
                if throttle is not None:
                    throttle.record_failure(username, ip)
                log.info("wrong current password on password change for account %s "
                         "from %s (over-long password)", account_id, ip)
                return _render(error="Your current password is wrong.", status=400)
            if store(request).verify_login(username, current) != account_id:
                if throttle is not None:
                    throttle.record_failure(username, ip)
                    await asyncio.sleep(throttle.tarpit_delay(username))
                log.info("wrong current password on password change for account %s from %s",
                         account_id, ip)
                return _render(error="Your current password is wrong.", status=400)
            if throttle is not None:
                throttle.record_success(username, ip)
            pw_err = _password_error(new, confirm)
            if pw_err:
                return _render(error=pw_err, status=400)
            store(request).set_password(account_id, new)
            # set_password bumped token_version, invalidating THIS cookie too —
            # re-mint so the operator stays signed in on this device.
            fresh = store(request).get_account(account_id)
            assert fresh is not None
            resp = _render(message="Password changed.")
            _mint_session(request, resp, account_id, sess["profile_id"],
                          fresh["token_version"])
            return resp

        if action == "signout_all":
            # Kill every outstanding cookie for this account (a lost or stolen
            # one included) by bumping token_version, then re-mint THIS device so
            # the operator who asked for it stays signed in here. This is the
            # explicit, user-intended revocation path — logout only clears the
            # local cookie, on purpose, so one family device signing off does not
            # sign the whole household out. [revocation]
            store(request).bump_token_version(account_id)
            fresh = store(request).get_account(account_id)
            assert fresh is not None
            resp = _render(message="Signed out on all other devices.")
            _mint_session(request, resp, account_id, sess["profile_id"],
                          fresh["token_version"])
            return resp

        if action == "create_account":
            if not acct["is_admin"]:
                log.info("non-admin %s attempted to create an account", account_id)
                return _error_response(
                    request, "Refused", "Only the admin account can add accounts.", 403)
            new_user = (form.get("new_username") or "").strip()
            new_pw = form.get("new_password") or ""
            confirm = form.get("new_confirm") or ""
            if not new_user:
                return _render(error="Enter a username for the new account.", status=400)
            pw_err = _password_error(new_pw, confirm)
            if pw_err:
                return _render(error=pw_err, status=400)
            try:
                new_id = store(request).create_account(new_user, new_pw)
            except ValueError as exc:
                return _render(error=str(exc), status=400)
            # A brand-new account needs at least one profile to sign in to.
            store(request).add_profile(new_id, new_user, PROFILE_COLORS[0])
            return _render(message=f"Account '{new_user}' created.")

        if action == "reset_password":
            # Admin-only recovery for a forgotten password (there is no email
            # reset). The target comes from the form, so authorization comes
            # from the signed session alone. The admin may not aim this at
            # itself: that would skip the current-password check that
            # "Change your password" enforces.
            if not acct["is_admin"]:
                log.info("non-admin %s attempted an admin password reset", account_id)
                return _error_response(
                    request, "Refused", "Only the admin account can reset passwords.", 403)
            target_id = form.get("target_account_id") or ""
            if target_id == account_id:
                return _render(error="Use 'Change your password' for your own account.",
                               status=400)
            target = store(request).get_account(target_id) if target_id else None
            if target is None:
                return _render(error="That account is not available.", status=400)
            new_pw = form.get("reset_password") or ""
            pw_err = _password_error(new_pw, form.get("reset_confirm") or "")
            if pw_err:
                return _render(error=pw_err, status=400)
            # set_password bumps token_version, so every session the target
            # holds (a stolen one included) stops authenticating at once.
            if not store(request).set_password(target_id, new_pw):
                return _render(error="That account is not available.", status=400)
            # Clear the per-username login delay the user may have built up
            # while guessing the forgotten password, so the new password is not
            # met with a tarpit.
            _clear_login_tarpit(request, target["username"])
            log.info("admin %s reset the password of account %s", account_id, target_id)
            return _render(message=f"Password reset for '{target['username']}'. "
                                   "Their other sessions are signed out.")

        if action == "set_admin":
            # Admin-only promote/demote. The store refuses to demote the last
            # admin, so the instance can never be left without one. An admin
            # may step down itself when another admin exists.
            if not acct["is_admin"]:
                log.info("non-admin %s attempted to change admin rights", account_id)
                return _error_response(
                    request, "Refused", "Only an admin account can change admin rights.", 403)
            target_id = form.get("target_account_id") or ""
            make = form.get("make_admin")
            if make not in ("yes", "no"):
                return _render(error="Choose promote or demote.", status=400)
            target = store(request).get_account(target_id) if target_id else None
            if target is None:
                return _render(error="That account is not available.", status=400)
            try:
                if not store(request).set_admin(target_id, make == "yes"):
                    return _render(error="That account is not available.", status=400)
            except ValueError as exc:
                return _render(error=str(exc), status=400)
            log.info("admin %s set is_admin=%s on account %s", account_id, make, target_id)
            if target_id == account_id and make == "no":
                # No longer an admin: the admin-only page sections must go.
                return RedirectResponse("/account", status_code=303)
            verb = "is now an admin" if make == "yes" else "is no longer an admin"
            return _render(message=f"'{target['username']}' {verb}.")

        if action == "delete_account":
            # Admin-only, irreversible: removes the account, its profiles and
            # all their reading state. Never the admin's own account and never
            # another admin, so the instance always keeps an admin. An explicit
            # confirm field guards against a stray tap on an old iPad.
            if not acct["is_admin"]:
                log.info("non-admin %s attempted to delete an account", account_id)
                return _error_response(
                    request, "Refused", "Only the admin account can delete accounts.", 403)
            target_id = form.get("target_account_id") or ""
            if target_id == account_id:
                return _render(error="You cannot delete your own account.", status=400)
            target = store(request).get_account(target_id) if target_id else None
            if target is None:
                return _render(error="That account is not available.", status=400)
            if form.get("confirm_delete") != "yes":
                return _render(error="Tick the confirm box to delete an account.",
                               status=400)
            try:
                deleted = store(request).delete_account(target_id)
            except ValueError as exc:
                return _render(error=str(exc), status=400)
            if not deleted:
                return _render(error="That account is not available.", status=400)
            # Drop the delay built up against this username, so an account
            # re-created with the same name does not inherit it.
            _clear_login_tarpit(request, target["username"])
            log.info("admin %s deleted account %s", account_id, target_id)
            return _render(message=f"Account '{target['username']}' deleted.")

        return RedirectResponse("/account", status_code=303)

    # -- view-model seam: encode every upstream href as a bridge id [H-2] ----
    def _to_view_model(feed: opds.Feed, ids: IdCodec, kavita: KavitaClient,
                       base_url: str | None = None, downloaded: set | None = None) -> list[dict]:
        """Convert a parsed OPDS *feed* into a list of template-ready dicts.

        Every upstream URL (navigation href, acquisition href, cover URL) is
        SSRF-validated via :meth:`~app.kavita.KavitaClient.resolve_url` and
        then encoded as a bridge id.  Entries whose primary URL fails
        validation are silently dropped. [H-2]

        :param feed: The parsed OPDS feed whose entries are to be converted.
        :type feed: opds.Feed
        :param ids: Id codec used to encode upstream URLs as opaque bridge ids.
        :type ids: IdCodec
        :param kavita: Kavita client used to validate and resolve upstream URLs.
        :type kavita: KavitaClient
        :param base_url: URL of the feed document the entries came from;
            relative hrefs are resolved against it. ``None`` restricts
            resolution to root-relative paths on the primary origin.
        :type base_url: str or None
        :param downloaded: Set of already-downloaded book keys used to flag
            entries, or ``None`` to skip flagging.
        :type downloaded: set or None
        :returns: A list of dicts ready for Jinja2 template rendering.  Each
            dict has an ``is_nav`` boolean key and further keys depending on
            whether the entry is a navigation link or an acquisition entry.
        :rtype: list[dict]
        """
        entries = []
        for e in feed.entries:
            if e.is_navigation and e.nav_href:
                try:
                    nav_url = kavita.resolve_url(e.nav_href, base=base_url)
                except SsrfError:
                    continue
                entries.append({"is_nav": True, "title": (e.title or "").strip() or "Untitled",
                                "href": f"/feed/{ids.encode(nav_url)}"})
                continue
            # Surface the best readable acquisition: EPUB/PDF (imported into
            # iBooks) first, then the read-in-browser-only formats (HTML/text/
            # CBZ). Entries offering only mobi/Kindle or a CBR (RAR) comic are
            # skipped, not mislabeled.
            acq = e.supported_acquisition
            if acq is None:
                continue
            try:
                acq_url = kavita.resolve_url(acq.href, base=base_url)
            except SsrfError:
                continue
            badge = _badge_for(format_of(acq.media_type))
            cover_abs = None
            if cfg.show_covers and e.cover_url:
                try:
                    cover_abs = kavita.resolve_url(e.cover_url, base=base_url)
                except SsrfError:
                    cover_abs = None
            cover_bridge = f"/cover/{ids.encode(cover_abs)}" if cover_abs else None
            # One download per format (first EPUB and/or first PDF) with size.
            fmts = []
            epub = next((a for a in e.acquisitions if a.is_epub), None)
            pdf = next((a for a in e.acquisitions if a.is_pdf), None)
            for a, fmt in ((epub, "epub"), (pdf, "pdf")):
                if a is None:
                    continue
                try:
                    furl = kavita.resolve_url(a.href, base=base_url)
                except SsrfError:
                    continue
                fmts.append({"u": furl, "m": a.media_type, "f": fmt, "len": a.length})
            bid = _record_id(ids, {
                "u": acq_url, "m": acq.media_type, "t": e.title, "a": e.author,
                "s": e.summary, "c": cover_abs, "fmts": fmts,
            })
            entries.append({
                "is_nav": False,
                "title": (e.title or "").strip() or "Untitled",
                "author": e.author,
                "badge": badge,
                "detail_url": f"/book/{bid}",
                "cover_url": cover_bridge,
                "downloaded": downloaded is not None and book_key(acq_url) in downloaded,
            })
        return entries

    async def _load_feed(request: Request, url: str, cache_key: str) -> opds.Feed:
        """Fetch and parse an OPDS feed, returning a cached copy when available.

        :param request: The current HTTP request (used to access shared state).
        :type request: Request
        :param url: The fully-resolved upstream OPDS URL to fetch.
        :type url: str
        :param cache_key: The bridge feed id used as the :class:`FeedCache` key.
        :type cache_key: str
        :returns: The parsed :class:`~app.opds.Feed`.
        :rtype: opds.Feed
        :raises KavitaError: If the upstream request fails.
        :raises OpdsParseError: If the response body cannot be parsed as OPDS.
        """
        cache: FeedCache = request.app.state.cache
        cached = cache.get(cache_key)
        if cached is not None:
            return cached
        body, final_url = await kc(request).fetch_feed_and_url(url)
        feed = opds.parse(body)
        feed.base_url = final_url  # relative links resolve against it
        cache.put(cache_key, feed)
        return feed

    def _feed_for_url(url: str) -> FeedSource:
        """Return the configured :class:`FeedSource` whose origin owns *url*.

        Used to scope search to the right library and to label feed pages.
        Falls back to the primary feed when no origin matches.

        :param url: An upstream OPDS URL.
        :rtype: app.config.FeedSource
        """
        try:
            want = origin_tuple(url)
        except Exception:  # noqa: BLE001
            return cfg.feeds[0]
        for f in cfg.feeds:
            try:
                if origin_tuple(f.origin) == want:
                    return f
            except Exception:  # noqa: BLE001
                continue
        return cfg.feeds[0]

    async def _resolve_search_url(request: Request, q: str, feed_url: str) -> str:
        """Build the upstream OPDS search URL for query *q* within one feed.

        Prefers that feed's advertised OpenSearch template (its root feed's
        ``rel="search"`` link with a ``{searchTerms}`` placeholder, e.g.
        ManyBooks' ``/opds/search?q={searchTerms}``). Falls back to the Kavita
        ``/search?query=`` convention when no template is advertised.

        Templates are cached per feed origin on ``app.state.search_templates`` so
        we don't re-fetch a root feed on every search (which can trip upstream
        rate limits and fall back to the wrong query parameter).

        :param request: The incoming request (for the shared Kavita client).
        :param q: The user's search text (will be percent-encoded).
        :param feed_url: The root URL of the feed being searched.
        :returns: An absolute or root-relative upstream search URL.
        :rtype: str
        """
        encoded = quote(q)
        cache = getattr(request.app.state, "search_templates", None)
        if cache is None:
            cache = {}
            request.app.state.search_templates = cache
        key: tuple[str, str, int] | str
        try:
            key = origin_tuple(feed_url)
        except Exception:  # noqa: BLE001
            key = feed_url
        template = cache.get(key)
        if template is None:
            try:
                root = opds.parse(await kc(request).fetch_feed(feed_url))
                template = root.search_url or ""
            except RetroShelfError:
                template = ""
            cache[key] = template
        if template and "{searchTerms}" in template:
            url = template.replace("{searchTerms}", encoded)
            # Drop any remaining OpenSearch optional tokens (e.g. {startIndex?}).
            # A single regex sweep is used rather than a hand-rolled index scan:
            # a crafted template with an unbalanced brace (a ``{`` with no later
            # ``}``) would make ``str.index`` raise and 500 the search page. [dos]
            url = _OPENSEARCH_TOKEN_RE.sub("", url).rstrip("?&")
        else:
            url = f"{feed_url.rstrip('/')}/search?query={encoded}"
        # Resolve to an absolute, SSRF-checked URL against THIS feed's origin so a
        # root-relative template on a secondary feed targets the right server.
        return kc(request).resolve_url(url, base=feed_url)

    # -- diagnostics + insight pages -----------------------------------------
    @app.get("/status", response_class=HTMLResponse)
    async def status_page(request: Request) -> HTMLResponse:
        """GET ``/status`` — live health of every configured library."""
        async def check(source: FeedSource) -> dict:
            """Probe one library's root feed, timing it; never raises.

            :param source: The configured feed to probe.
            :returns: A status row dict for ``status.html``.
            :rtype: dict
            """
            t0 = time.monotonic()
            try:
                body = await kc(request).fetch_feed(source.url)
                ms = int((time.monotonic() - t0) * 1000)
                try:
                    shelves = len(opds.parse(body).entries)
                except OpdsParseError:
                    shelves = None
                return {"name": source.name, "origin": source.origin,
                        "online": True, "ms": ms, "shelves": shelves}
            except RetroShelfError as exc:
                ms = int((time.monotonic() - t0) * 1000)
                return {"name": source.name, "origin": source.origin, "online": False,
                        "ms": ms, "detail": _friendly_message(exc)}
        rows = list(await asyncio.gather(*[check(f) for f in cfg.feeds]))
        return templates.TemplateResponse(request, "status.html", {"rows": rows})

    @app.get("/random")
    async def surprise_me(request: Request) -> Response:
        """GET ``/random`` — "Surprise Me": a budgeted random walk into the
        libraries that jumps to a random book. Tolerant of dead-ends/404s — it
        skips a failed branch and tries others rather than giving up."""
        sources = list(cfg.feeds)
        random.shuffle(sources)
        visited: set[str] = set()
        for source in sources[:2]:               # try up to 2 libraries
            try:
                frontier = [kc(request).resolve_url(source.url)]
            except RetroShelfError:
                continue
            budget = 10                          # max upstream fetches per library
            while frontier and budget > 0:
                budget -= 1
                url = frontier.pop(random.randrange(len(frontier)))
                if url in visited:
                    continue
                visited.add(url)
                try:
                    body, final_url = await kc(request).fetch_feed_and_url(url)
                    parsed = opds.parse(body)
                except RetroShelfError:
                    continue                     # bad branch — try another
                vm = _to_view_model(parsed, codec(request), kc(request), base_url=final_url)
                books = [e for e in vm if not e["is_nav"]]
                if books:
                    return RedirectResponse(random.choice(books)["detail_url"], status_code=303)
                # Grow the frontier from the parsed feed directly — encoding a
                # nav href into a bridge id only to decode it again is wasted
                # crypto on a hot loop.
                for entry in parsed.entries:
                    if entry.is_navigation and entry.nav_href:
                        try:
                            frontier.append(kc(request).resolve_url(entry.nav_href, base=final_url))
                        except RetroShelfError:
                            continue
        return _error_response(request, "No luck",
                               "Could not pick a random book just now. Try browsing a library.", 502)

    # -- pages ---------------------------------------------------------------
    @app.get("/", response_class=HTMLResponse)
    async def home(request: Request) -> HTMLResponse:
        """GET ``/`` — render the home/status page.

        Probes the primary (first) configured feed to report connectivity and
        builds the portal menu of all configured libraries.

        :param request: The incoming HTTP request.
        :type request: Request
        :returns: Rendered ``home.html`` with connectivity status, the portal
            feed menu, the Reading List count, and the recent-downloads shelf.
        :rtype: HTMLResponse
        """
        # Connectivity status reflects the primary (first) feed.
        primary = cfg.feeds[0]
        kavita_ok, detail = True, ""
        try:
            await kc(request).fetch_feed(primary.url)
        except RetroShelfError as exc:
            kavita_ok, detail = False, _friendly_message(exc)
        # Build the portal menu: one entry per configured feed, each URL
        # resolved and encoded exactly once.
        feed_ids = [codec(request).encode(kc(request).resolve_url(f.url)) for f in cfg.feeds]
        menu = [{"name": f.name, "url": f"/feed/{fid}"}
                for f, fid in zip(cfg.feeds, feed_ids)]
        primary_id = feed_ids[0]
        multi = len(cfg.feeds) > 1
        pid = current_profile_id(request)
        # "Recently sent to iBooks" shelf + Reading List count.
        recent = []
        for rec in store(request).recent_downloads(8, profile_id=pid):
            bid = _record_id(codec(request), rec)
            fmt = format_of(rec.get("m", "")) or "epub"
            recent.append({"title": rec.get("t") or "Untitled", "author": rec.get("a") or "",
                           "badge": _badge_for(fmt),
                           "detail_url": f"/book/{bid}", "downloaded": True})
        # "Currently Reading" shelf: up to 4 most-recently-read positions. [SS-05]
        reading = []
        for pos in store(request).reading_list(4, profile_id=pid):
            rbid = _record_id(codec(request), pos)
            pct = int(pos.get("percent", 0))
            reading.append({
                "title": pos.get("t") or "Untitled", "author": pos.get("a") or "",
                "detail_url": f"/read/{rbid}",
                "progress": "finished" if pct >= 100 else f"{pct}%",
            })
        return templates.TemplateResponse(request, "home.html", {
            "kavita_ok": kavita_ok, "status_detail": detail,
            "feeds": menu, "multi": multi,
            "root_feed_url": menu[0]["url"],   # back-compat for single-feed
            # From home, search every library at once; a single feed searches itself.
            "search_feed": "*" if multi else primary_id,
            "reading_count": len(store(request).favorite_keys(profile_id=pid)),
            "recent": recent,
            "reading": reading,
        })

    @app.get("/feed/{fid}", response_class=HTMLResponse)
    async def feed(request: Request, fid: str, sort: str = "") -> HTMLResponse:
        """GET ``/feed/{fid}`` — render a paginated OPDS feed page.

        Decodes the bridge feed id *fid*, re-validates the resolved URL through
        the SSRF guard, fetches (or returns a cached) feed, converts entries to
        view-model dicts, and renders ``feed.html``.

        The optional ``sort`` query parameter (``title``/``author``/``format``)
        reorders the **books on this page only** — pagination is upstream-driven,
        so the whole library is never in hand. Any other value falls back to the
        upstream order. [SS-03]

        :param request: The incoming HTTP request.
        :type request: Request
        :param fid: Opaque bridge id that encodes the upstream OPDS feed URL.
        :type fid: str
        :param sort: Current-page sort key (``title``/``author``/``format``).
        :type sort: str
        :returns: Rendered ``feed.html`` with feed title, entries, and
            pagination URLs.
        :rtype: HTMLResponse
        :raises BadIdError: If *fid* cannot be decoded or the resolved URL
            fails SSRF validation.
        :raises KavitaError: If the upstream OPDS request fails.
        """
        url = kc(request).resolve_url(codec(request).decode(fid))  # decode + re-validate SSRF
        parsed = await _load_feed(request, url, fid)
        base = parsed.base_url or url  # after redirects
        entries = _to_view_model(
            parsed, codec(request), kc(request), base_url=base,
            downloaded=store(request).downloaded_keys(profile_id=current_profile_id(request)))
        sort = sort if sort in _SORT_KEYS else ""   # normalize unknown → upstream order
        entries = _sorted_page(entries, sort)
        suffix = f"?sort={sort}" if sort else ""    # carry the sort across pages

        def _pager(href: str | None) -> str | None:
            # A next/previous link that fails the SSRF guard is dropped, like
            # an entry link, instead of failing the whole page.
            if not href:
                return None
            try:
                target = kc(request).resolve_url(href, base=base)
            except SsrfError:
                return None
            return f"/feed/{codec(request).encode(target)}{suffix}"

        next_url, prev_url = _pager(parsed.next_url), _pager(parsed.prev_url)
        # Scope the on-page search box to the library this feed belongs to.
        owner = _feed_for_url(url)
        search_feed = codec(request).encode(kc(request).resolve_url(owner.url))
        has_books = any(not e["is_nav"] for e in entries)
        return templates.TemplateResponse(request, "feed.html", {
            "feed_title": parsed.title or "Library",
            "entries": entries, "next_url": next_url, "prev_url": prev_url,
            "search_url": "/search", "search_feed": search_feed,
            "sort": sort, "feed_path": f"/feed/{fid}", "has_books": has_books,
        })

    @app.get("/book/{bid}", response_class=HTMLResponse)
    async def book(request: Request, bid: str) -> HTMLResponse:
        """GET ``/book/{bid}`` — render the book detail / download page.

        Decodes the bridge book id *bid* (a JSON record encoded by
        :func:`_to_view_model`) and renders ``book.html`` with title, author,
        summary, format badge, cover URL, and a safe download URL.

        :param request: The incoming HTTP request.
        :type request: Request
        :param bid: Opaque bridge id that encodes a JSON book record.
        :type bid: str
        :returns: Rendered ``book.html`` with book metadata and download link.
        :rtype: HTMLResponse
        :raises BadIdError: If *bid* cannot be decoded or the JSON record is
            malformed.
        """
        rec = _decode_book_record(request, bid)
        fmt = format_of(rec.get("m", "")) or "epub"
        badge = _badge_for(fmt)
        cover_url = None
        if rec.get("c"):
            cover_url = f"/cover/{codec(request).encode(rec['c'])}"
        key = book_key(rec.get("u", ""))
        pid = current_profile_id(request)
        is_fav = store(request).is_favorite(key, profile_id=pid)
        # Custom shelves: one plain add/remove link per shelf (no dropdown, no JS).
        on_shelves = store(request).shelf_ids_containing(key, profile_id=pid)
        shelf_links = [{
            "name": s["name"], "on": s["id"] in on_shelves,
            "url": (f"/shelf/{s['id']}/remove/{key}" if s["id"] in on_shelves
                    else f"/shelf/{s['id']}/add/{bid}"),
        } for s in store(request).list_shelves(profile_id=pid)]

        # In-browser reader entry point (EPUB + HTML/text + PDF text-reflow).
        # PDF is a DUAL path: it gets this "Read here" button AND keeps its
        # native "Open PDF" download button below (both are rendered). [pdf-reader]
        read_url = None
        read_label = None
        read_hint = False
        if fmt in _READER_FORMATS:
            read_url = f"/read/{bid}"
            pos = store(request).get_position(key, profile_id=pid, device=_device_id(request))
            if pos is None:
                read_label = "Read here"
                read_hint = True
            elif int(pos.get("percent", 0)) >= 100:
                read_label = "Read again — finished"
            else:
                read_label = (
                    f"Continue reading (Ch. {int(pos.get('chapter', 0)) + 1} · "
                    f"{int(pos.get('percent', 0))}%)"
                )

        # One download button per available format (EPUB/PDF), with size. HTML
        # and plain-text editions have no iBooks hand-off, so they offer no
        # download button at all — only "Read here". [html-reader]
        fmts = rec.get("fmts")
        if not fmts and fmt in ("epub", "pdf"):
            fmts = [{"u": rec.get("u"), "m": rec.get("m"), "f": fmt, "len": None}]
        fmts = fmts or []
        dlkeys = store(request).downloaded_keys(profile_id=pid)
        downloads = []
        for fm in fmts:
            ext = "pdf" if fm.get("f") == "pdf" else "epub"
            fid = _record_id(codec(request), _download_record(rec, fm))
            fname = sanitize_filename(rec.get("t"), ext)
            downloads.append({
                "badge": ext.upper(),
                "url": f"/download/{fid}/{fname}",
                "size": _human_size(fm.get("len")),
                "label": "Open in iBooks" if ext == "epub" else "Open PDF",
            })
        downloaded = any(book_key(fm["u"]) in dlkeys for fm in fmts)
        author = rec.get("a") or ""
        # Discovery links search every library (fan-out) when more than one is
        # configured, else the book's own feed.
        def _search_scope() -> str:
            if len(cfg.feeds) > 1:
                return "*"
            owner = _feed_for_url(rec.get("u", ""))
            return codec(request).encode(kc(request).resolve_url(owner.url))

        # Cross-library author discovery: search every library (fan-out) for more.
        author_search = None
        if author:
            author_search = f"/search?q={quote(author)}&feed={_search_scope()}"
        # Series row (Gutenberg convention): name + position are parsed from the
        # summary the record already carries — no extra upstream fetch, and a
        # summary without the convention simply shows no series row. [series]
        series = opds.series_of(rec.get("s") or "")
        series_name = series_search = None
        series_index = 0
        if series is not None:
            series_name, series_index = series
            series_search = f"/search?q={quote(series_name)}&feed={_search_scope()}"
        return templates.TemplateResponse(request, "book.html", {
            "title": rec.get("t") or "Untitled", "author": author,
            "summary": opds.clean_summary(rec.get("s") or ""),
            "badge": badge, "cover_url": cover_url,
            "author_search": author_search,
            "series_name": series_name, "series_index": series_index,
            "series_search": series_search,
            "downloads": downloads,
            "downloaded": downloaded,
            "is_fav": is_fav,
            "star_url": f"/unstar/{key}" if is_fav else f"/star/{bid}",
            "star_label": "Remove from Reading List" if is_fav else "Add to Reading List",
            "shelf_links": shelf_links,
            "read_url": read_url, "read_label": read_label, "read_hint": read_hint,
            "back_url": _back_to(request),
        })

    @app.get("/search", response_class=HTMLResponse)
    async def search(request: Request, q: str = "", feed: str = "",
                     page: str = "") -> HTMLResponse:
        """GET ``/search?q=QUERY[&feed=FID][&page=PID]`` — render the search results page.

        *page* is a bridge id for a results page the library linked as
        ``rel="next"``/``"previous"``; each results group offers those as
        "More results"/"Earlier results" links (one library at a time).

        Searches within one library (the *feed* bridge id, or the primary feed
        when omitted), using that feed's OpenSearch template. If the endpoint is
        unavailable the page renders ``search_error=True`` rather than silently
        showing zero results. [H6]

        :param request: The incoming HTTP request.
        :param q: The search query string (defaults to empty string).
        :param feed: Optional bridge id selecting which library to search.
        :returns: Rendered ``search.html``.
        :rtype: HTMLResponse
        """
        q = (q or "").strip()[:_MAX_SEARCH_QUERY]
        multi = len(cfg.feeds) > 1
        # ``feed == "*"`` means fan out across every configured library.
        fan_out = feed == "*" and multi
        # One history snapshot for the whole request; the fan-out groups run
        # concurrently and must not each re-read (and re-lock) the store.
        downloaded = store(request).downloaded_keys(profile_id=current_profile_id(request))

        def _page_link(source: FeedSource, href: str | None, base: str) -> str | None:
            # A results-page link the library gave us, re-validated and
            # wrapped as a continuation of this one-library search.
            if not href:
                return None
            try:
                target = kc(request).resolve_url(href, base=base)
            except SsrfError:
                return None
            fid = codec(request).encode(kc(request).resolve_url(source.url))
            return (f"/search?q={quote(q)}&feed={quote(fid)}"
                    f"&page={quote(codec(request).encode(target))}")

        async def _search_one(source: FeedSource, page_url: str | None = None) -> dict:
            """Search one library; never raises — failures become error groups."""
            try:
                su = page_url or await _resolve_search_url(request, q, source.url)
                body, final_url = await kc(request).fetch_feed_and_url(su)
                parsed = opds.parse(body)
                ents = _to_view_model(parsed, codec(request), kc(request),
                                      base_url=final_url, downloaded=downloaded)
                return {"name": source.name, "entries": ents, "error": False,
                        "more_url": _page_link(source, parsed.next_url, final_url),
                        "prev_url": _page_link(source, parsed.prev_url, final_url)}
            except RetroShelfError as exc:
                log.info("search failed in %r for %r: %s", source.name, q, cfg.mask(str(exc)))
                return {"name": source.name, "entries": [], "error": True,
                        "more_url": None, "prev_url": None}

        groups: list[dict] = []
        feed_name = None
        if fan_out:
            search_feed = "*"
            if q:
                groups = list(await asyncio.gather(*[_search_one(f) for f in cfg.feeds]))
        else:
            # Single library: the given feed id, or the primary feed.
            target = cfg.feeds[0]
            if feed and feed != "*":
                try:
                    target = _feed_for_url(kc(request).resolve_url(codec(request).decode(feed)))
                except RetroShelfError:
                    target = cfg.feeds[0]
            feed_name = target.name
            search_feed = codec(request).encode(kc(request).resolve_url(target.url))
            page_url = None
            if page:
                # Only a page of the library being searched; anything else
                # (bad id, other library) quietly restarts at page one.
                try:
                    candidate = kc(request).resolve_url(codec(request).decode(page))
                    if _feed_for_url(candidate) is target:
                        page_url = candidate
                except RetroShelfError:
                    page_url = None
            if q:
                groups = [await _search_one(target, page_url)]

        total = sum(len(g["entries"]) for g in groups)
        return templates.TemplateResponse(request, "search.html", {
            "query": q, "groups": groups, "total": total, "fan_out": fan_out,
            "multi": multi, "search_feed": search_feed, "feed_name": feed_name,
        })

    @app.get("/help", response_class=HTMLResponse)
    async def help_page(request: Request) -> HTMLResponse:
        """GET ``/help`` — render the static help page.

        :param request: The incoming HTTP request.
        :type request: Request
        :returns: Rendered ``help.html`` with no additional template variables.
        :rtype: HTMLResponse
        """
        return templates.TemplateResponse(request, "help.html", {})

    # -- Reading List (cross-feed favourites) --------------------------------
    @app.get("/list", response_class=HTMLResponse)
    async def reading_list(request: Request) -> HTMLResponse:
        """GET ``/list`` — the cross-library Reading List of starred books."""
        items = []
        for rec in store(request).favorites(profile_id=current_profile_id(request)):
            bid = _record_id(codec(request), rec)
            fmt = format_of(rec.get("m", "")) or "epub"
            items.append({
                "title": rec.get("t") or "Untitled", "author": rec.get("a") or "",
                "badge": _badge_for(fmt),
                "detail_url": f"/book/{bid}", "feed_name": rec.get("feed_name"),
                "unstar_url": f"/unstar/{rec.get('key')}",
                "cover_url": f"/cover/{codec(request).encode(rec['c'])}" if rec.get("c") else None,
            })
        return templates.TemplateResponse(request, "list.html", {"items": items})

    def _device_id(request: Request) -> str | None:
        """This browser's per-device id, when PER_DEVICE_POSITIONS is on."""
        if not cfg.per_device_positions:
            return None
        value = request.cookies.get(_DEVICE_COOKIE) or ""
        return value if _DEVICE_ID_RE.match(value) else None

    def _require_site_token(request: Request) -> Response | None:
        """Refuse a state-changing request that did not come from our own pages.

        ``/star``, ``/unstar`` and ``/prefs`` change server-side state from a
        plain ``GET`` link — which is exactly what an old iPad needs, since
        RetroShelf ships no JavaScript and a ``<form>`` would spoil the plain
        hyperlink UI. The cost is that any other page on the network could
        trigger one with a single ``<img src="http://retroshelf/unstar/…">``.

        The fix that keeps the links plain: every such link carries ``t=``, an
        unguessable token derived from the bridge secret. Our own templates
        know it; a foreign page does not. No cookie, no JavaScript, no header —
        nothing an iOS 5 browser has to understand. [SS-15]

        :param request: The incoming request.
        :returns: A 403 response when the token is missing or wrong, else
            ``None`` to signal the caller may proceed.
        :rtype: Response or None
        """
        if codec(request).token_ok(request.query_params.get("t")):
            return None
        log.info("rejected untokened state change on %s", _log_path(request.url.path))
        return _error_response(
            request, "Refused",
            "That action has to be started from a RetroShelf page. "
            "Open the book and try again.", 403,
        )

    @app.get("/star/{bid}")
    async def star(request: Request, bid: str) -> Response:
        """GET ``/star/{bid}`` — add a book to the Reading List, then go back."""
        refusal = _require_site_token(request)
        if refusal is not None:
            return refusal
        rec = _decode_book_record(request, bid)
        rec["feed_name"] = _feed_for_url(kc(request).resolve_url(rec["u"])).name
        store(request).add_favorite(rec, profile_id=current_profile_id(request))
        return RedirectResponse(_back_to(request, default="/list"), status_code=303)

    @app.get("/unstar/{key}")
    async def unstar(request: Request, key: str) -> Response:
        """GET ``/unstar/{key}`` — remove a book from the Reading List."""
        refusal = _require_site_token(request)
        if refusal is not None:
            return refusal
        store(request).remove_favorite(key, profile_id=current_profile_id(request))
        return RedirectResponse(_back_to(request, default="/list"), status_code=303)

    # -- Custom shelves (named per-profile collections) ----------------------
    @app.get("/shelves", response_class=HTMLResponse)
    async def shelves_page(request: Request) -> HTMLResponse:
        """GET ``/shelves`` — manage this profile's named shelves."""
        shelves = store(request).list_shelves(profile_id=current_profile_id(request))
        return templates.TemplateResponse(request, "shelves.html", {
            "shelves": shelves, "error": request.query_params.get("err") or None,
        })

    @app.get("/shelves/create")
    async def shelf_create(request: Request, name: str = "") -> Response:
        """GET ``/shelves/create?name=&t=`` — create a shelf, then back to the
        manage page (carrying a message when the name is rejected)."""
        refusal = _require_site_token(request)
        if refusal is not None:
            return refusal
        try:
            store(request).create_shelf(name, profile_id=current_profile_id(request))
        except ValueError as exc:
            return RedirectResponse(f"/shelves?err={quote(str(exc))}", status_code=303)
        return RedirectResponse("/shelves", status_code=303)

    @app.get("/shelves/rename/{shelf_id}")
    async def shelf_rename(request: Request, shelf_id: str, name: str = "") -> Response:
        """GET ``/shelves/rename/{shelf_id}?name=&t=`` — rename a shelf."""
        refusal = _require_site_token(request)
        if refusal is not None:
            return refusal
        try:
            store(request).rename_shelf(shelf_id, name, profile_id=current_profile_id(request))
        except ValueError as exc:  # blank name: same message as create
            return RedirectResponse(f"/shelves?err={quote(str(exc))}", status_code=303)
        return RedirectResponse("/shelves", status_code=303)

    @app.get("/shelves/delete/{shelf_id}")
    async def shelf_delete(request: Request, shelf_id: str) -> Response:
        """GET ``/shelves/delete/{shelf_id}?t=`` — delete a shelf and its items."""
        refusal = _require_site_token(request)
        if refusal is not None:
            return refusal
        store(request).delete_shelf(shelf_id, profile_id=current_profile_id(request))
        return RedirectResponse("/shelves", status_code=303)

    @app.get("/shelf/{shelf_id}", response_class=HTMLResponse)
    async def shelf_view(request: Request, shelf_id: str) -> Response:
        """GET ``/shelf/{shelf_id}`` — the books saved on one shelf."""
        pid = current_profile_id(request)
        view = store(request).shelf(shelf_id, profile_id=pid)
        if view is None:  # deleted, or a foreign/unknown id → back to the list
            return RedirectResponse("/shelves", status_code=303)
        items = []
        for rec in view["items"]:
            bid = _record_id(codec(request), rec)
            fmt = format_of(rec.get("m", "")) or "epub"
            items.append({
                "title": rec.get("t") or "Untitled", "author": rec.get("a") or "",
                "badge": _badge_for(fmt), "detail_url": f"/book/{bid}",
                "remove_url": f"/shelf/{shelf_id}/remove/{rec.get('key')}",
                "cover_url": f"/cover/{codec(request).encode(rec['c'])}" if rec.get("c") else None,
            })
        return templates.TemplateResponse(request, "shelf.html", {
            "shelf_name": view["name"], "shelf_id": shelf_id, "items": items,
        })

    @app.get("/shelf/{shelf_id}/add/{bid}")
    async def shelf_add(request: Request, shelf_id: str, bid: str) -> Response:
        """GET ``/shelf/{shelf_id}/add/{bid}?t=`` — add a book to a shelf."""
        refusal = _require_site_token(request)
        if refusal is not None:
            return refusal
        rec = _decode_book_record(request, bid)
        rec["feed_name"] = _feed_for_url(kc(request).resolve_url(rec["u"])).name
        store(request).add_to_shelf(shelf_id, rec, profile_id=current_profile_id(request))
        return RedirectResponse(_back_to(request, default="/shelves"), status_code=303)

    @app.get("/shelf/{shelf_id}/remove/{key}")
    async def shelf_remove(request: Request, shelf_id: str, key: str) -> Response:
        """GET ``/shelf/{shelf_id}/remove/{key}?t=`` — remove a book from a shelf."""
        refusal = _require_site_token(request)
        if refusal is not None:
            return refusal
        store(request).remove_from_shelf(shelf_id, key, profile_id=current_profile_id(request))
        return RedirectResponse(_back_to(request, default="/shelves"), status_code=303)

    # -- OPDS publisher: re-publish the Reading List as a real OPDS feed ------
    def _public_base(request: Request) -> str:
        """Return the public base URL used in published OPDS feed links.

        Prefers the configured ``BRIDGE_PUBLIC_URL``; falls back to the
        request's own base URL. Never ends in a ``/``.

        :param request: The incoming request.
        :rtype: str
        """
        return (cfg.bridge_public_url or str(request.base_url)).rstrip("/")

    def _key_suffix() -> str:
        """Return the ``?key=…`` suffix for published OPDS links, or ``""``.

        An external OPDS reader has no cookie primed by a browser visit, so
        the links it follows must carry the access key when one is configured.

        :rtype: str
        """
        return f"?key={cfg.bridge_access_key}" if cfg.bridge_access_key else ""

    @app.get("/opds")
    async def opds_root(request: Request) -> Response:
        """GET ``/opds`` — RetroShelf's own OPDS navigation catalog."""
        base, ks = _public_base(request), _key_suffix()
        xml = build_feed(
            feed_id="urn:retroshelf:opds", title="RetroShelf",
            self_href=f"{base}/opds{ks}", start_href=f"{base}/opds{ks}", kind="navigation",
            entries=[{
                "id": "urn:retroshelf:reading-list", "title": "My Reading List",
                "summary": "Books you starred across all your libraries.",
                "nav_href": f"{base}/opds/reading-list{ks}", "nav_type": ACQ_TYPE,
            }],
        )
        return Response(content=xml, media_type=NAV_TYPE)

    @app.get("/opds/reading-list")
    async def opds_reading_list(request: Request) -> Response:
        """GET ``/opds/reading-list`` — the Reading List as an OPDS acquisition
        feed, so any OPDS reader can subscribe to your curated shelf."""
        base, ks = _public_base(request), _key_suffix()
        entries = []
        for rec in store(request).favorites(profile_id=current_profile_id(request)):
            fmts = rec.get("fmts")
            if not fmts:
                # Only an EPUB/PDF record is a downloadable book; an HTML/text/
                # CBZ edition gets no acquisition. An unknown MIME counts as EPUB,
                # as on the /book page.
                fmt = format_of(rec.get("m") or "") or "epub"
                fmts = [{"u": rec.get("u"), "m": rec.get("m"), "f": fmt}] if fmt in ("epub", "pdf") else []
            acqs = []
            for fm in fmts:
                if not fm.get("u"):
                    continue
                ext = "pdf" if fm.get("f") == "pdf" else "epub"
                did = _record_id(codec(request), _download_record(rec, fm))
                fname = sanitize_filename(rec.get("t"), ext)
                mime = fm.get("m") or ("application/epub+zip" if ext == "epub" else "application/pdf")
                acqs.append({"type": mime, "href": f"{base}/download/{did}/{fname}{ks}"})
            entries.append({
                "id": f"urn:retroshelf:book:{rec.get('key')}",
                "title": rec.get("t"), "author": rec.get("a"), "summary": rec.get("s"),
                "acquisitions": acqs,
                "cover_href": f"{base}/cover/{codec(request).encode(rec['c'])}{ks}" if rec.get("c") else None,
            })
        xml = build_feed(
            feed_id="urn:retroshelf:reading-list", title="RetroShelf — My Reading List",
            self_href=f"{base}/opds/reading-list{ks}", start_href=f"{base}/opds{ks}",
            kind="acquisition", entries=entries,
        )
        return Response(content=xml, media_type=ACQ_TYPE)

    # -- Accessibility preferences (optional cookies) ------------------------
    @app.get("/prefs")
    async def prefs(request: Request, big: str = "", covers: str = "",
                    color: str = "", split: str = "", reader: str = "",
                    size: str = "", leading: str = "", font: str = "",
                    align: str = "", margin: str = "",
                    next: str = "/") -> Response:
        """GET ``/prefs`` — toggle display prefs via cookies (no JS, optional).

        Everything works without the cookie; this only enhances. ``big=toggle``
        flips large-print; ``covers=off``/``on`` hides/shows covers;
        ``color=amber|green|white`` picks the CRT phosphor palette;
        ``split=small|medium|large|whole`` sets the reader's part size;
        ``reader=book|phosphor`` picks the reader's colour theme;
        ``size=s|m|l|xl`` sets the reader's text size;
        ``leading=tight|normal|roomy`` sets the reader's line spacing;
        ``font=serif|sans|mono`` sets the reader's typeface;
        ``align=left|justify`` sets text alignment;
        ``margin=normal|narrow|wide`` sets the reading column width.
        """
        refusal = _require_site_token(request)
        if refusal is not None:
            return refusal
        resp = RedirectResponse(_safe_path(next, "/"), status_code=303)

        def remember(name: str, value: str) -> None:
            """Set a one-year display preference cookie.

            ``httponly`` and ``samesite`` are inert on iOS 5/6 Safari, which
            simply ignores attributes it does not know — they cost the iPad
            nothing and harden the same cookie in a modern browser.
            """
            resp.set_cookie(name, value, max_age=31536000,
                            httponly=True, samesite="lax", path="/",
                            secure=_secure_for(cfg, request))

        if big == "toggle":
            remember("rs_big", "0" if request.cookies.get("rs_big") == "1" else "1")
        if covers in ("on", "off"):
            remember("rs_covers", "1" if covers == "on" else "0")
        if color in ("amber", "green", "white"):
            remember("rs_color", color)
        if split in SPLIT_TARGETS:
            remember("rs_split", split)
        if reader in ("book", "phosphor"):
            remember("rs_reader_theme", reader)
        if size in _READER_SIZES:
            remember("rs_reader_size", size)
        if leading in _READER_LEADINGS:
            remember("rs_reader_leading", leading)
        if font in _READER_FONTS:
            remember("rs_reader_font", font)
        if align in _READER_ALIGNS:
            remember("rs_reader_align", align)
        if margin in _READER_MARGINS:
            remember("rs_reader_margin", margin)
        return resp

    @app.get("/health")
    async def health() -> PlainTextResponse:
        """GET ``/health`` — container health-check endpoint.

        Returns the plain-text string ``ok`` with a 200 status.  This route
        is excluded from access-key / IP-allowlist middleware so container
        orchestrators can probe it without credentials. [M-7]

        :returns: Plain-text ``"ok"`` with HTTP 200.
        :rtype: PlainTextResponse
        """
        return PlainTextResponse("ok")

    # -- downloads / covers --------------------------------------------------
    async def _do_download(request: Request, did: str, name_hint: str | None = None) -> Response:
        """Shared GET/HEAD download logic reused by all download route handlers.

        Decodes the bridge download id *did*, re-validates the resolved URL
        through the SSRF guard, determines the media type and disposition from
        the URL extension, and either returns headers only (HEAD) or streams
        the file body (GET) with optional range support.

        :param request: The incoming HTTP request.  ``request.method`` is
            inspected to decide between HEAD and GET behaviour.
        :type request: Request
        :param did: Opaque bridge id that encodes the upstream download URL.
        :type did: str
        :param name_hint: Preferred filename (the URL ``{filename}`` segment, a
            clean title); falls back to the upstream URL basename. Some upstream
            URLs (e.g. Gutenberg's ``103.epub.noimages``) make ugly names.
        :type name_hint: str | None
        :returns: A headers-only :class:`~fastapi.responses.Response` for HEAD
            requests, or a streaming response for GET requests.
        :rtype: Response
        :raises BadIdError: If *did* cannot be decoded or the resolved URL
            fails SSRF validation.
        :raises KavitaError: If the upstream download request fails.
        """
        decoded = codec(request).decode(did)
        # The id may encode a full book record (JSON, so history gets a title) or
        # a bare URL (cover/legacy). Handle both.
        record = None
        try:
            parsed = json.loads(decoded)
            if isinstance(parsed, dict) and "u" in parsed:
                record, raw = parsed, parsed["u"]
            else:
                raw = decoded
        except (ValueError, TypeError):
            raw = decoded
        url = kc(request).resolve_url(raw)  # re-validate
        media_type, disposition, ext = _media_for_url(url, cfg, (record or {}).get("m"))
        filename = sanitize_filename(name_hint or (record or {}).get("t") or _basename(url), ext)
        range_header = request.headers.get("range")
        if request.method == "HEAD":
            # Answer header probes (curl -I, Safari) with the library's real
            # status and size, without reading the body.
            return await head_download(
                kc(request), url, media_type=media_type, filename=filename,
                disposition=disposition, range_header=range_header)
        resp = await stream_download(
            kc(request), url, media_type=media_type, filename=filename,
            disposition=disposition, range_header=range_header,
        )
        # Record only once the library has actually started sending the book:
        # a failed upstream (raised above) or a 416 is not a download.
        if record is not None and 200 <= resp.status_code < 300:
            store(request).record_download(
                {**record, "feed_name": _feed_for_url(url).name},
                profile_id=current_profile_id(request))
        return resp

    @app.api_route("/download/{did}/{filename}", methods=["GET", "HEAD"])
    async def download_named(request: Request, did: str, filename: str) -> Response:
        """GET/HEAD ``/download/{did}/{filename}`` — download a book with an explicit filename.

        The *filename* path segment is the clean, title-based name old Safari
        uses for the saved file; it is also used for the Content-Disposition.

        :param request: The incoming HTTP request.
        :type request: Request
        :param did: Opaque bridge id that encodes the upstream download URL.
        :type did: str
        :param filename: The clean filename segment, used for the saved name.
        :type filename: str
        :returns: Streaming book download or headers-only response for HEAD.
        :rtype: Response
        """
        return await _do_download(request, did, name_hint=filename)

    @app.api_route("/download/{did}", methods=["GET", "HEAD"])
    async def download(request: Request, did: str) -> Response:
        """GET/HEAD ``/download/{did}`` — download a book without an explicit filename.

        :param request: The incoming HTTP request.
        :type request: Request
        :param did: Opaque bridge id that encodes the upstream download URL.
        :type did: str
        :returns: Streaming book download or headers-only response for HEAD.
        :rtype: Response
        """
        return await _do_download(request, did)

    @app.api_route("/open/{did}", methods=["GET", "HEAD"])
    async def open_alias(request: Request, did: str) -> Response:
        """GET/HEAD ``/open/{did}`` — alias of the download route for ADE / reader apps.

        Some e-reader applications (e.g. Adobe Digital Editions) POST or GET
        to ``/open/`` paths.  This alias delegates entirely to
        :func:`_do_download`.

        :param request: The incoming HTTP request.
        :type request: Request
        :param did: Opaque bridge id that encodes the upstream download URL.
        :type did: str
        :returns: Streaming book download or headers-only response for HEAD.
        :rtype: Response
        """
        return await _do_download(request, did)

    @app.api_route("/cover/{cid}", methods=["GET", "HEAD"])
    async def cover(request: Request, cid: str) -> Response:
        """GET/HEAD ``/cover/{cid}`` — proxy a book cover image from Kavita.

        Cover failures return a tiny empty 404 GIF rather than a full HTML
        error page so that a broken cover does not corrupt an ``<img>`` tag in
        the browser. [H5]

        :param request: The incoming HTTP request.
        :type request: Request
        :param cid: Opaque bridge id that encodes the upstream cover image URL.
        :type cid: str
        :returns: Streaming JPEG cover image, a 200 headers-only response for
            HEAD requests, or a 404 empty GIF on any retrieval error.
        :rtype: Response
        """
        # A cover failure must NOT render a full HTML error page into an <img>;
        # return a tiny empty 404 so the browser just shows a broken image. [H5]
        try:
            url = kc(request).resolve_url(codec(request).decode(cid))
            if request.method == "HEAD":
                return await head_cover(kc(request), url, cache_dir=cfg.cache_dir,
                                        cover_max_edge=cfg.cover_max_edge,
                                        cover_jpeg_quality=cfg.cover_jpeg_quality)
            return await stream_cover(
                kc(request), url,
                cache_dir=cfg.cache_dir,
                cover_max_edge=cfg.cover_max_edge,
                cover_jpeg_quality=cfg.cover_jpeg_quality,
            )
        except RetroShelfError as exc:
            log.info("cover unavailable on %s: %s", _log_path(request.url.path), cfg.mask(str(exc)))
            return Response(status_code=404, media_type="image/gif")

    # -- in-browser EPUB reader (SS-04) --------------------------------------
    def _decode_book_record(request: Request, bid: str) -> dict:
        """Decode *bid* into its book record dict, or raise :class:`BadIdError`.

        :param request: The incoming HTTP request.
        :param bid: Opaque bridge id, as minted by :func:`_record_id`.
        :returns: The decoded book record.
        :rtype: dict
        :raises BadIdError: If *bid* cannot be decoded, or does not decode to
            a JSON object carrying a non-empty ``u`` URL string (every record
            :func:`_record_id` mints has one).
        """
        try:
            rec = json.loads(codec(request).decode(bid))
        except (ValueError, TypeError) as exc:
            raise BadIdError("Malformed book id") from exc
        if not isinstance(rec, dict) or not isinstance(rec.get("u"), str) or not rec["u"]:
            raise BadIdError("Malformed book id")
        return rec

    def _pdf_open_url(request: Request, rec: dict) -> str:
        """Mint the native ``/download`` URL for *rec*'s PDF (inline Open-PDF).

        Builds the same per-format download id the book page uses so a
        scanned-PDF fallback can offer the layout-preserving inline view /
        Copy-to-Books path.

        :param request: The incoming HTTP request (for the id codec).
        :param rec: The decoded PDF book record.
        :returns: A ``/download/{did}/{filename}`` path.
        :rtype: str
        """
        fm = {"u": rec.get("u"), "m": rec.get("m")}
        fid = _record_id(codec(request), _download_record(rec, fm))
        fname = sanitize_filename(rec.get("t"), "pdf")
        return f"/download/{fid}/{fname}"

    def _pdf_no_text_response(request: Request, rec: dict) -> Response:
        """Render the friendly "PDF has no readable text layer" page.

        Shown when a PDF is structurally valid but carries no extractable text
        (scanned / image-only), so text reflow has nothing to render. Offers
        the native Open-PDF download instead of a generic reader error. Not a
        500 and not the "use iBooks" row. [pdf-reader]

        :param request: The incoming HTTP request.
        :param rec: The decoded PDF book record.
        :returns: A rendered ``reader_pdf_fallback.html`` response (200).
        :rtype: Response
        """
        return templates.TemplateResponse(request, "reader_pdf_fallback.html", {
            "title": rec.get("t") or "Untitled",
            "pdf_url": _pdf_open_url(request, rec),
            "back_url": _back_to(request),
        })

    def _split_target(request: Request) -> int | None:
        """Return the target part size (in characters) for *request*.

        Reads the ``rs_split`` cookie set by the extended ``/prefs`` route;
        an unset or unrecognised cookie value falls back to
        :data:`~app.reader.DEFAULT_SPLIT`.

        :param request: The incoming HTTP request.
        :returns: Target characters per part, or ``None`` for one part per
            chapter (the ``"whole"`` setting).
        :rtype: int or None
        """
        split = request.cookies.get("rs_split", DEFAULT_SPLIT)
        if split not in SPLIT_TARGETS:
            split = DEFAULT_SPLIT
        return SPLIT_TARGETS[split]

    async def _open_reader_book(request: Request, bid: str) -> tuple[dict, str, Manifest] | Response:
        """Decode *bid*, enforce the readable-format contract, and shelve the
        book on first open.

        Every reader page (:func:`read_book`, :func:`read_toc`,
        :func:`read_find`, :func:`read_bookmarks`, :func:`read_part`) opens the
        same way: turn a bridge id into a shelved book, refusing any format the
        reader cannot open (see :func:`_reader_shelver` — EPUB and HTML/text are
        readable; PDF is not). This folds that shared preamble into one place.
        It returns ``(record, book_key, manifest)`` on success, or a
        ready-to-return 404 :class:`Response` for an unreadable record — the
        caller returns that Response verbatim (the same ``Response | None``
        early-return idiom as :func:`_require_site_token`).

        :param request: The incoming HTTP request.
        :param bid: Opaque bridge id that encodes a JSON book record.
        :returns: ``(record, book_key, manifest)`` on success, or a
            ready-to-return :class:`Response` — a 404 for an unreadable format,
            or the "no readable text layer" PDF fallback page.
        :rtype: tuple[dict, str, Manifest] or Response
        :raises BadIdError: If *bid* cannot be decoded.
        :raises ReaderError: If the book cannot be shelved.
        """
        rec = _decode_book_record(request, bid)
        shelver = _reader_shelver(rec)
        if shelver is None:
            return _error_response(
                request, "Not found",
                "Only EPUB, HTML, PDF, and CBZ comics can be read in the browser.", 404,
                back_url=f"/book/{bid}",
            )
        key = book_key(rec.get("u", ""))
        manifest = load_manifest(cfg.cache_dir, key)
        if manifest is None:
            try:
                manifest = await shelver(kc(request), rec, cfg.cache_dir)
            except PdfNoTextError:
                # A scanned / image-only PDF: there is nothing to reflow, but
                # the native inline "Open PDF" path still works. Render a
                # tailored page pointing at it rather than a generic reader
                # error. [pdf-reader]
                return _pdf_no_text_response(request, rec)
        return rec, key, manifest

    @app.get("/read/{bid}")
    async def read_book(request: Request, bid: str) -> Response:
        """GET ``/read/{bid}`` — open a book in the in-browser reader.

        Shelves the book on first open (parses and sanitizes the EPUB into
        the reader cache); every later open is a local cache hit. Redirects
        (303) to the reader's resume position when one is stored, else to
        chapter 0 part 1.

        :param request: The incoming HTTP request.
        :param bid: Opaque bridge id that encodes a JSON book record.
        :returns: A 303 redirect into the reader, or a friendly 404 for a
            non-EPUB record.
        :rtype: Response
        :raises BadIdError: If *bid* cannot be decoded.
        :raises ReaderError: If the book cannot be shelved (DRM, malformed,
            oversized, etc.) — rendered via the ``_ERROR_TABLE`` row.
        """
        opened = await _open_reader_book(request, bid)
        if isinstance(opened, Response):
            return opened
        rec, key, manifest = opened
        pos = store(request).get_position(key, profile_id=current_profile_id(request),
                                          device=_device_id(request))
        if pos is not None and 0 <= int(pos.get("chapter", 0)) < len(manifest.chapters):
            chapter = int(pos["chapter"])
            # A corrupt resume-chapter cache file must not make the book
            # un-openable; fall through to the first-content redirect below.
            try:
                blocks = load_chapter(cfg.cache_dir, key, chapter)
            except ReaderError:
                blocks = None
            if blocks is not None:
                parts = parts_for([len(b) for b in blocks], _split_target(request))
                part = part_containing(int(pos.get("block", 0)), parts)
                return RedirectResponse(f"/read/{bid}/{chapter}/{part}", status_code=303)
        # Open at the first chapter that actually has content: a leading
        # spine item that sanitized to zero blocks (e.g. a cover-only page
        # shelved without Pillow) would 404 the very first page otherwise.
        first = first_readable_chapter(manifest.chapters)
        return RedirectResponse(f"/read/{bid}/{first}/1", status_code=303)

    @app.get("/read/{bid}/toc", response_class=HTMLResponse)
    async def read_toc(request: Request, bid: str) -> Response:
        """GET ``/read/{bid}/toc`` — render the book's table of contents.

        :param request: The incoming HTTP request.
        :param bid: Opaque bridge id that encodes a JSON book record.
        :returns: Rendered ``toc.html`` with the chapter list, or a friendly
            404 for a non-EPUB record.
        :rtype: Response
        :raises BadIdError: If *bid* cannot be decoded.
        :raises ReaderError: If the book cannot be shelved.
        """
        opened = await _open_reader_book(request, bid)
        if isinstance(opened, Response):
            return opened
        rec, key, manifest = opened
        pos = store(request).get_position(key, profile_id=current_profile_id(request),
                                          device=_device_id(request))
        current_chapter = int(pos["chapter"]) if pos is not None else None
        # Prefer the book's hierarchical nav/NCX ToC (indented by depth);
        # fall back to the flat spine-chapter list for books without one
        # (or a legacy v1 manifest).
        if manifest.toc:
            chapters = [
                {"index": idx, "title": title, "depth": depth,
                 "current": idx == current_chapter}
                for depth, title, idx in manifest.toc
            ]
        else:
            chapters = [
                {"index": i, "title": c.title, "depth": 0, "current": i == current_chapter}
                for i, c in enumerate(manifest.chapters)
            ]
        # "Start over" targets the first chapter that actually has content, so a
        # leading spine item that sanitized to zero blocks can never 404 it —
        # same rule read_book applies to the bare-open redirect above.
        first = first_readable_chapter(manifest.chapters)
        return templates.TemplateResponse(request, "toc.html", {
            "book_title": manifest.title, "bid": bid, "chapters": chapters,
            "start_url": f"/read/{bid}/{first}/1", "notices": manifest.notices,
        })

    @app.get("/read/{bid}/find", response_class=HTMLResponse)
    async def read_find(request: Request, bid: str, q: str = "") -> Response:
        """GET ``/read/{bid}/find?q=…`` — search within one shelved book.

        Returns a results page linking each hit to the reading part that
        contains it under the current page size. Snippets are rendered as
        auto-escaped ``before``/``match``/``after`` text (no ``| safe``), so
        book content can never inject markup on this route.

        :param request: The incoming HTTP request.
        :param bid: Opaque bridge id that encodes a JSON book record.
        :param q: The search query.
        :returns: Rendered ``find.html``, or a friendly 404 for a non-EPUB
            record.
        :rtype: Response
        :raises BadIdError: If *bid* cannot be decoded.
        :raises ReaderError: If the book cannot be shelved.
        """
        opened = await _open_reader_book(request, bid)
        if isinstance(opened, Response):
            return opened
        rec, key, manifest = opened
        query = (q or "").strip()[:_MAX_SEARCH_QUERY]
        results: list[dict] = []
        if len(query) >= SEARCH_MIN_QUERY:
            target = _split_target(request)
            parts_cache: dict[int, list[tuple[int, int]]] = {}
            for hit in search_book(cfg.cache_dir, key, len(manifest.chapters), query):
                if hit.chapter not in parts_cache:
                    lengths = [len(b) for b in load_chapter(cfg.cache_dir, key, hit.chapter)]
                    parts_cache[hit.chapter] = parts_for(lengths, target)
                part = part_containing(hit.block, parts_cache[hit.chapter])
                title = (manifest.chapters[hit.chapter].title
                         if hit.chapter < len(manifest.chapters) else "")
                results.append({
                    "title": title,
                    "url": f"/read/{bid}/{hit.chapter}/{part}",
                    "before": hit.before, "match": hit.match, "after": hit.after,
                })
        return templates.TemplateResponse(request, "find.html", {
            "book_title": manifest.title, "bid": bid, "query": query,
            "results": results, "min_query": SEARCH_MIN_QUERY,
        })

    @app.get("/read/{bid}/bookmark")
    async def read_bookmark(request: Request, bid: str,
                            chapter: int = 0, block: int = 0, part: int = 1) -> Response:
        """GET ``/read/{bid}/bookmark`` — save a bookmark, then return to the page.

        State-changing, so site-token gated exactly like ``/star`` and
        ``/prefs``. The bookmark is labelled with the chapter title.

        :param request: The incoming HTTP request.
        :param bid: Opaque bridge id for the book.
        :param chapter: 0-based chapter to bookmark.
        :param block: 0-based first block of the bookmarked part.
        :returns: A 303 redirect back to the reader, or a 403 without the token.
        :rtype: Response
        """
        refusal = _require_site_token(request)
        if refusal is not None:
            return refusal
        # Shelve through the shared reader preamble so an unreadable format and a
        # scanned (text-less) PDF are handled exactly as on every reader page —
        # rather than a stale format message here or an unhandled PdfNoTextError.
        opened = await _open_reader_book(request, bid)
        if isinstance(opened, Response):
            return opened
        rec, key, manifest = opened
        chapter = max(0, min(chapter, len(manifest.chapters) - 1))
        label = manifest.chapters[chapter].title if manifest.chapters else ""
        store(request).add_bookmark(key, chapter, max(0, block), label,
                                    profile_id=current_profile_id(request))
        return RedirectResponse(
            _safe_path(f"/read/{bid}/{chapter}/{max(1, part)}"), status_code=303
        )

    @app.get("/read/{bid}/unbookmark")
    async def read_unbookmark(request: Request, bid: str,
                              chapter: int = 0, block: int = 0, part: int = 1,
                              to: str = "read") -> Response:
        """GET ``/read/{bid}/unbookmark`` — remove a bookmark (site-token gated).

        :param to: ``"read"`` to return to the page, ``"list"`` to return to the
            bookmarks list (used by the remove links there).
        """
        refusal = _require_site_token(request)
        if refusal is not None:
            return refusal
        rec = _decode_book_record(request, bid)
        key = book_key(rec.get("u", ""))
        store(request).remove_bookmark(key, max(0, chapter), max(0, block),
                                       profile_id=current_profile_id(request))
        target = (f"/read/{bid}/bookmarks" if to == "list"
                  else f"/read/{bid}/{max(0, chapter)}/{max(1, part)}")
        return RedirectResponse(_safe_path(target), status_code=303)

    @app.get("/read/{bid}/bookmarks", response_class=HTMLResponse)
    async def read_bookmarks(request: Request, bid: str) -> Response:
        """GET ``/read/{bid}/bookmarks`` — list the book's saved bookmarks."""
        opened = await _open_reader_book(request, bid)
        if isinstance(opened, Response):
            return opened
        rec, key, manifest = opened
        target = _split_target(request)
        token = codec(request).site_token
        parts_cache: dict[int, list[tuple[int, int]]] = {}
        items = []
        for mark in store(request).bookmarks(key, profile_id=current_profile_id(request)):
            ch, blk = mark["chapter"], mark["block"]
            if ch not in parts_cache:
                # One unreadable chapter must not blank the whole bookmarks
                # list; that mark simply links to the chapter's first part.
                try:
                    lengths = [len(b) for b in load_chapter(cfg.cache_dir, key, ch)]
                    parts_cache[ch] = parts_for(lengths, target)
                except ReaderError:
                    parts_cache[ch] = []
            part = part_containing(blk, parts_cache[ch])
            items.append({
                "label": mark.get("label") or (
                    manifest.chapters[ch].title if ch < len(manifest.chapters) else f"Chapter {ch + 1}"),
                "url": f"/read/{bid}/{ch}/{part}",
                "remove_url": f"/read/{bid}/unbookmark?chapter={ch}&block={blk}&to=list&t={token}",
            })
        return templates.TemplateResponse(request, "bookmarks.html", {
            "book_title": manifest.title, "bid": bid, "items": items,
        })

    # Registered before /read/{bid}/{chapter}/{part}: routing is match-order
    # sensitive, and "img" would otherwise be swallowed as a non-numeric
    # {chapter} segment (a 422, not the 404 the image route promises).
    @app.get("/read/{bid}/img/{n}")
    async def read_image(request: Request, bid: str, n: int) -> Response:
        """GET ``/read/{bid}/img/{n}`` — serve a shelved chapter image.

        Missing images (including images stripped for a text-only shelve
        with no Pillow) return the tiny empty 404 GIF, same as ``/cover``,
        so a broken image never corrupts the surrounding page. [H5]

        :param request: The incoming HTTP request.
        :param bid: Opaque bridge id that encodes a JSON book record.
        :param n: The image's index within the book, as embedded by
            :func:`app.reader.sanitize_chapter`.
        :returns: The image bytes, or a 404 empty GIF when unavailable.
        :rtype: Response
        :raises BadIdError: If *bid* cannot be decoded.
        """
        rec = _decode_book_record(request, bid)
        key = book_key(rec.get("u", ""))
        image_dir = os.path.join(cfg.cache_dir, "reader", key, "images")
        try:
            with open(os.path.join(image_dir, str(n)), "rb") as f:
                data = f.read()
            with open(os.path.join(image_dir, f"{n}.ct"), encoding="ascii") as f:
                upstream_ct = f.read().strip()
        except (OSError, ValueError):
            # Missing image, or a corrupt/non-ASCII ``.ct`` sidecar (ValueError
            # covers UnicodeDecodeError): a broken cache file must degrade to the
            # empty 404 GIF, never 500 an <img> on the page. [H5]
            return Response(status_code=404, media_type="image/gif")
        return Response(
            content=data, media_type=_safe_image_type(upstream_ct),
            headers={"Cache-Control": "private, max-age=86400"},
        )

    @app.get("/read/{bid}/{chapter}/{part}", response_class=HTMLResponse)
    async def read_part(request: Request, bid: str, chapter: int, part: int) -> Response:
        """GET ``/read/{bid}/{chapter}/{part}`` — render one reading-length
        part of a chapter.

        Groups the chapter's sanitized blocks into parts sized by the
        ``rs_split`` cookie, slices to *part*, substitutes sanitizer
        placeholders into concrete ``/read/{bid}/...`` URLs, and records the
        new reading position.

        :param request: The incoming HTTP request.
        :param bid: Opaque bridge id that encodes a JSON book record.
        :param chapter: 0-based spine chapter index.
        :param part: 1-based part number within *chapter*.
        :returns: Rendered ``read.html``, or a 404 for an out-of-range
            chapter or part.
        :rtype: Response
        :raises BadIdError: If *bid* cannot be decoded.
        :raises ReaderError: If the book cannot be shelved.
        """
        opened = await _open_reader_book(request, bid)
        if isinstance(opened, Response):
            return opened
        rec, key, manifest = opened
        if chapter < 0 or chapter >= len(manifest.chapters):
            return _error_response(request, "Not found", "That chapter does not exist.", 404, back_url=f"/book/{bid}")
        first_chapter = first_readable_chapter(manifest.chapters)
        target = _split_target(request)
        blocks = load_chapter(cfg.cache_dir, key, chapter)
        parts = parts_for([len(b) for b in blocks], target)
        if part > len(parts) >= 1:
            # The part size changed under a reader deep in the chapter: land
            # on the last part that still exists rather than a 404. [P1]
            return RedirectResponse(f"/read/{bid}/{chapter}/{len(parts)}", status_code=303)
        if part < 1 or part > len(parts):
            return _error_response(request, "Not found", "That part does not exist.", 404, back_url=f"/book/{bid}")
        start, end = parts[part - 1]

        # Resolve same-chapter footnote/anchor links to the part that holds
        # the target block. The book-controlled anchor id is only ever this
        # lookup key — the emitted URL carries just server-side ints.
        anchors = load_chapter_anchors(cfg.cache_dir, key, chapter)

        def frag_resolver(anchor_id: str) -> str:
            target_block = anchors.get(anchor_id)
            if target_block is None:
                return f"/read/{bid}/{chapter}/1"
            return f"/read/{bid}/{chapter}/{part_containing(target_block, parts)}"

        content_html = _substitute_placeholders(
            "".join(blocks[start:end]), bid, frag_resolver
        )

        # Prev/Next skip chapters that sanitized to zero blocks (e.g. a
        # cover-only spine item shelved without Pillow), so page turns never
        # dead-end on a chapter whose only part would 404.
        def _adjacent_chapter(step: int) -> int | None:
            c = chapter + step
            while 0 <= c < len(manifest.chapters):
                if in_main_flow(manifest.chapters[c]):
                    return c
                c += step
            return None

        prev_url = None
        if part > 1:
            prev_url = f"/read/{bid}/{chapter}/{part - 1}"
        else:
            prev_chapter = _adjacent_chapter(-1)
            if prev_chapter is not None:
                # Point "Prev" at the *last* part of the previous chapter. A
                # corrupt/unreadable neighbour must not 502 this (readable)
                # page; fall back to its first part and let its own page
                # surface any real error when the reader follows the link.
                try:
                    prev_blocks = load_chapter(cfg.cache_dir, key, prev_chapter)
                    prev_parts = parts_for([len(b) for b in prev_blocks], target)
                    prev_url = f"/read/{bid}/{prev_chapter}/{max(1, len(prev_parts))}"
                except ReaderError:
                    prev_url = f"/read/{bid}/{prev_chapter}/1"

        next_url = None
        if part < len(parts):
            next_url = f"/read/{bid}/{chapter}/{part + 1}"
        else:
            next_chapter = _adjacent_chapter(1)
            if next_chapter is not None:
                next_url = f"/read/{bid}/{next_chapter}/1"

        pid = current_profile_id(request)
        device, new_device = _device_id(request), None
        if cfg.per_device_positions and device is None:
            device = new_device = secrets.token_hex(16)
        # No next page means the book is finished: report 100%, not the
        # percentage of the part's first block. [P2]
        is_end = next_url is None and in_main_flow(manifest.chapters[chapter])
        percent = 100 if is_end else percent_of(manifest, chapter, start)
        store(request).set_position(rec, chapter, start, percent,
                                    profile_id=pid, device=device)

        marks = store(request).bookmarks(key, profile_id=pid)
        already_bookmarked = any(
            m["chapter"] == chapter and m["block"] == start for m in marks
        )
        token = codec(request).site_token
        base = f"/read/{bid}"
        mark_verb = "unbookmark" if already_bookmarked else "bookmark"
        bookmark_url = (
            f"{base}/{mark_verb}?chapter={chapter}&block={start}&part={part}&t={token}"
        )

        # Comic ergonomics (gated on the manifest kind): the position line reads
        # "Page N of M" instead of "Ch N · part P of Q", and the split-size and
        # "Find in book" controls are hidden (a comic page is one image block —
        # split size is meaningless and there is no text to search). Bookmarks,
        # themes, and the ToC link stay useful and are kept. [cbz-reader]
        is_comic = manifest.kind == "comic"
        page = templates.TemplateResponse(request, "read.html", {
            "book_title": manifest.title, "bid": bid,
            "chapter": chapter, "part": part, "parts_count": len(parts),
            "chapter_title": manifest.chapters[chapter].title,
            "content_html": content_html,
            "prev_url": prev_url, "next_url": next_url,
            "bookmark_url": bookmark_url, "already_bookmarked": already_bookmarked,
            "bookmark_count": len(marks),
            "is_comic": is_comic, "is_end": is_end,
            "page_count": len(manifest.chapters),
            # Shelving notes, on the book's first page only.
            "notices": manifest.notices if (chapter, part) == (first_chapter, 1) else [],
        })
        if new_device:
            page.set_cookie(_DEVICE_COOKIE, new_device, max_age=31536000 * 5,
                            httponly=True, samesite="lax", path="/",
                            secure=_secure_for(cfg, request))
        return page


def _dir_usage(path: str, top_dirs: bool = False) -> tuple[int, int]:
    """``(count, bytes)`` under *path*: files, or with *top_dirs* the
    top-level directories (one per shelved book). Never raises."""
    count = total = 0
    try:
        with os.scandir(path) as it:
            for item in it:
                if item.name.startswith("."):
                    continue
                if top_dirs and item.is_dir():
                    count += 1
                    for root, _dirs, files in os.walk(item.path):
                        for f in files:
                            try:
                                total += os.path.getsize(os.path.join(root, f))
                            except OSError:
                                pass
                elif not top_dirs and item.is_file():
                    count += 1
                    try:
                        total += item.stat().st_size
                    except OSError:
                        pass
    except OSError:
        pass
    return count, total


def _clear_cache_dir(path: str) -> int:
    """Delete the entries of a cache directory; returns how many went.

    Skips dot-names (in-flight spools) and ``.tmp-`` build directories, so a
    book being shelved right now is not pulled from under it.
    """
    removed = 0
    try:
        with os.scandir(path) as it:
            for item in it:
                if item.name.startswith(".") or ".tmp-" in item.name:
                    continue
                try:
                    if item.is_dir(follow_symlinks=False):
                        shutil.rmtree(item.path, ignore_errors=True)
                    else:
                        os.remove(item.path)
                    removed += 1
                except OSError:
                    pass
    except OSError:
        pass
    return removed


def _avatar_url(profile: dict) -> str:
    """The static built-in avatar for *profile* (shape + its colour)."""
    shape = profile.get("avatar") if profile.get("avatar") in AVATAR_SHAPES else AVATAR_SHAPES[0]
    color = profile.get("color") if profile.get("color") in PROFILE_COLORS else PROFILE_COLORS[0]
    return f"/static/avatars/{shape}-{color}.png"


def _safe_path(candidate: str | None, default: str = "/") -> str:
    """Return *candidate* only when it is an unambiguous same-origin **path**.

    A ``Location:`` (or ``next=``) value that a visitor controls must never be
    able to leave this origin. A bare leading ``/`` is not sufficient: browsers
    read ``//evil.example`` as protocol-relative and ``/\\evil.example`` as the
    same thing, so both are open redirects. Accepted values therefore are a
    single leading ``/`` followed by something that is neither ``/`` nor ``\\``,
    with no control characters and no scheme.

    :param candidate: The untrusted redirect target.
    :param default: Path returned when *candidate* is not safe.
    :returns: A safe, relative, same-origin path.
    :rtype: str
    """
    value = (candidate or "").strip()
    if not value.startswith("/"):
        return default
    if value.startswith(("//", "/\\")):
        return default            # protocol-relative → another origin
    if any(ch in value for ch in "\r\n\t") or "\x00" in value:
        return default            # header/URL smuggling
    if ":" in value.split("/", 2)[1][:16]:
        return default            # a scheme hiding in the first segment
    return value


# Pages a "back" link may return to. Anchored so a crafted Referer such as
# ``/searchevil`` or ``/feed/../..`` cannot widen the set.
_BACK_PREFIXES = ("/feed/", "/search", "/book/", "/list")


def _back_to(request: Request, default: str = "/") -> str:
    """Return a same-site path to go "back" to, derived from the Referer.

    If the user arrived from a ``/feed/``, ``/search``, ``/book/`` or ``/list``
    page we return there; otherwise we fall back to *default*. Only the
    path+query is used (never the full referrer URL) and the result is run
    through :func:`_safe_path`, so it is always same-origin and safe.

    :param request: The incoming request.
    :param default: Path to use when there is no usable Referer.
    :returns: A relative path such as ``/feed/<id>`` or *default*.
    :rtype: str
    """
    ref = request.headers.get("referer", "")
    if ref:
        rp = urlsplit(ref)
        if rp.path.startswith(_BACK_PREFIXES):
            return _safe_path(rp.path + (f"?{rp.query}" if rp.query else ""), default)
    return default


def _human_size(n: int | None) -> str:
    """Return a compact human-readable size (e.g. ``"1.2 MB"``) or ``""``.

    :param n: A size in bytes, or ``None``.
    :rtype: str
    """
    if not n or n <= 0:
        return ""
    size = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" or size >= 100 else f"{size:.1f} {unit}"
        size /= 1024
    return ""


def _basename(url: str) -> str:
    """Return the final path segment of *url* (i.e. the filename part).

    :param url: An absolute URL whose path basename is required.
    :type url: str
    :returns: The last ``/``-delimited component of the URL's path, or the
        full path if it contains no ``/``.
    :rtype: str
    """
    path = urlsplit(url).path
    return path.rsplit("/", 1)[-1] if "/" in path else path


def _media_for_url(url: str, cfg: Config,
                   record_mime: str | None = None) -> tuple[str, str, str]:
    """Return ``(media_type, disposition, ext)`` inferred from the download URL's
    file extension.

    Kavita download URLs end in the real filename (e.g. ``book.epub`` or
    ``book.pdf``), so the extension is sufficient to determine the MIME type
    and Content-Disposition mode.  Anything that does not contain ``.pdf`` is
    treated as EPUB.

    :param url: The upstream download URL to inspect.
    :type url: str
    :param cfg: Application configuration supplying
        :attr:`~app.config.Config.epub_disposition` and
        :attr:`~app.config.Config.pdf_disposition`.
    :type cfg: Config
    :returns: A 3-tuple of ``(media_type, disposition, extension)`` where
        *media_type* is the MIME type string, *disposition* is either
        ``"inline"`` or ``"attachment"``, and *extension* is ``"pdf"`` or
        ``"epub"``.
    :rtype: tuple[str, str, str]
    """
    fmt = format_of(record_mime or "")
    if fmt == "pdf":
        return PDF_MIME, cfg.pdf_disposition, "pdf"
    if fmt == "epub":
        return EPUB_MIME, cfg.epub_disposition, "epub"
    # No usable MIME: look at the path and query only, never the host
    # (``pdfhost.example/book.epub`` is an EPUB).
    parts = urlsplit(url)
    if ".pdf" in f"{parts.path}?{parts.query}".lower():
        return PDF_MIME, cfg.pdf_disposition, "pdf"
    # Default to EPUB (the common case) for .epub or anything else.
    return EPUB_MIME, cfg.epub_disposition, "epub"


# Module-level app for `uvicorn app.main:app`. Built lazily-safe: if config is
# missing at import, defer to a clear error at startup rather than crashing import
# in tools that only introspect the module.
try:
    app = create_app()
except ConfigError as _cfg_exc:  # pragma: no cover - only when env unset
    _startup_error = _cfg_exc
    app = FastAPI(title="RetroShelf (unconfigured)")

    @app.get("/health")
    async def _health_unconfigured() -> PlainTextResponse:
        """GET ``/health`` — health check for the unconfigured fallback app.

        :returns: Plain-text ``"ok"`` with HTTP 200.
        :rtype: PlainTextResponse
        """
        return PlainTextResponse("ok")

    @app.get("/{_path:path}")
    async def _unconfigured(_path: str) -> PlainTextResponse:
        """Catch-all: explain that RetroShelf is missing its configuration.

        :param _path: The requested path (unused).
        :type _path: str
        :returns: A plain-text 500 response naming the configuration error.
        :rtype: PlainTextResponse
        """
        return PlainTextResponse(
            f"RetroShelf is not configured: {_startup_error}", status_code=500
        )
