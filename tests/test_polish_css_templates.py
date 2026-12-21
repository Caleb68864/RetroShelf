"""Polish P6-P10, P13-P15: footer, link colours, tap targets, prefs next,
word wrap, stylesheet version, one h1 per page, labelled rename field."""
from __future__ import annotations

import hashlib
import re
from urllib.parse import parse_qs, unquote, urlsplit

from app.render import STATIC_DIR
from tests.test_reader_routes import _bid, _token, make_client, make_handler
from tests.test_reader_shelve import make_epub

CSS = (STATIC_DIR / "app.css").read_text()


def _client(tmp_path, env=None):
    handler, _ = make_handler(make_epub(chapters=2))
    return make_client(handler, str(tmp_path / "cache"), env)


def test_footer_has_no_fake_lib_status(tmp_path):
    with _client(tmp_path) as client:
        text = client.get("/").text
        assert "Lib:online" not in text
        assert "St:OK" in text


def test_readpage_links_win_in_green_and_white_themes():
    for theme in ("green", "white"):
        assert f"body.color-{theme} .readpage a" in CSS
    # the phosphor reader theme rule must still come later (it wins)
    assert CSS.rindex("body.reader-phosphor .readpage a") > CSS.index("body.color-green .readpage a")


def test_reader_pref_rows_are_tap_targets_with_active_marker(tmp_path):
    assert re.search(r"\.readfont a[^{]*\{[^}]*display: inline-block; padding: 11px 8px", CSS)
    assert ".readalign a.on" in CSS and ".readmarg a.on" in CSS
    with _client(tmp_path) as client:
        bid = _bid(client)
        client.get(f"/read/{bid}", follow_redirects=False)
        client.cookies.set("rs_reader_font", "mono")
        text = client.get(f"/read/{bid}/0/1").text
        assert re.search(r'<a class="on" href="/prefs\?font=mono', text)
        assert not re.search(r'<a class="on" href="/prefs\?font=sans', text)
        # default choices are marked when no cookie is set
        assert re.search(r'<a class="on" href="/prefs\?align=left', text)


def test_prefs_links_keep_the_query_string(tmp_path):
    with _client(tmp_path) as client:
        text = client.get("/search?q=abc").text
        m = re.search(r'href="(/prefs\?big=toggle[^"]*)"', text)
        assert m
        href = m.group(1).replace("&amp;", "&")
        nxt = parse_qs(urlsplit(href).query)["next"][0]
        assert nxt == "/search?q=abc"
        r = client.get(href, follow_redirects=False)
        assert r.status_code == 303
        assert r.headers["location"] == "/search?q=abc"


def test_prefs_next_never_carries_the_access_key(tmp_path):
    with _client(tmp_path, {"BRIDGE_ACCESS_KEY": "sekrit"}) as client:
        text = client.get("/search?q=abc&key=sekrit").text
        assert "sekrit" not in "".join(re.findall(r'href="/prefs[^"]*"', text))


def test_long_strings_wrap():
    assert re.search(r"\.wrap \{[^}]*word-wrap: break-word", CSS)
    assert re.search(r"\.readpage pre \{[^}]*white-space: pre-wrap; word-wrap: break-word", CSS)


def test_stylesheet_link_carries_content_hash(tmp_path):
    want = hashlib.sha1((STATIC_DIR / "app.css").read_bytes()).hexdigest()
    with _client(tmp_path) as client:
        m = re.search(r'/static/app\.css\?v=([0-9a-f]{8,})', client.get("/").text)
        assert m and want.startswith(m.group(1))
        assert client.get("/static/app.css?v=x").status_code == 200


def test_pages_have_exactly_one_h1(tmp_path):
    with _client(tmp_path) as client:
        bid = _bid(client)
        client.get(f"/read/{bid}", follow_redirects=False)
        for path in ("/", "/shelves", "/list", "/status", "/read/%s/toc" % bid,
                     "/read/%s/find" % bid, "/read/%s/bookmarks" % bid):
            r = client.get(path)
            assert r.status_code == 200, path
            assert len(re.findall(r"<h1[ >]", r.text)) == 1, path


def test_reader_page_title_is_an_h1(tmp_path):
    # Book content may carry its own headings, so only the page title is checked.
    with _client(tmp_path) as client:
        bid = _bid(client)
        client.get(f"/read/{bid}", follow_redirects=False)
        assert '<h1 class="chaptertitle">' in client.get(f"/read/{bid}/0/1").text


def test_rename_profile_field_is_labelled():
    t = (STATIC_DIR.parent / "templates" / "account.html").read_text()
    assert 'aria-label="New name for {{ p.name }}"' in t


def test_toc_entries_are_navlinks(tmp_path):
    with _client(tmp_path) as client:
        bid = _bid(client)
        client.get(f"/read/{bid}", follow_redirects=False)
        assert 'class="navlink" href="/read/%s/0/1"' % bid in client.get(f"/read/{bid}/toc").text
