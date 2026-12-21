"""Polish P1-P5: reader part-size redirect, finished progress, end of book,
HTML error pages for framework errors, and back links on reader errors."""
from __future__ import annotations

from tests.test_reader_cbz import CBZ_URL, make_cbz, make_cbz_handler
from tests.test_reader_routes import (
    _BIG_CHAPTER, _ONE_BLOCK_CHAPTER, _bid, _test_store, make_client, make_handler,
)
from tests.test_reader_shelve import make_epub


def _open(tmp_path, chapter_bytes, chapters=1):
    handler, _ = make_handler(make_epub(chapters=chapters, chapter_bytes=chapter_bytes))
    return make_client(handler, str(tmp_path / "cache"))


def test_part_beyond_new_split_redirects_to_last_part(tmp_path):
    with _open(tmp_path, {0: _BIG_CHAPTER}) as client:
        bid = _bid(client)
        client.get(f"/read/{bid}", follow_redirects=False)
        client.cookies.set("rs_split", "small")
        n = int(client.get(f"/read/{bid}/0/1").text.split("part 1 of ")[1].split("<")[0])
        assert n > 1
        client.cookies.set("rs_split", "whole")
        r = client.get(f"/read/{bid}/0/{n}", follow_redirects=False)
        assert r.status_code == 303
        assert r.headers["location"] == f"/read/{bid}/0/1"
        assert client.get(f"/read/{bid}/0/0").status_code == 404
        assert client.get(f"/read/{bid}/9/1").status_code == 404


def test_last_part_saves_100_percent_and_shows_the_end(tmp_path):
    with _open(tmp_path, {0: _BIG_CHAPTER}) as client:
        bid = _bid(client)
        client.get(f"/read/{bid}", follow_redirects=False)
        client.cookies.set("rs_split", "small")
        text = client.get(f"/read/{bid}/0/1").text
        assert "The End" not in text
        n = int(text.split("part 1 of ")[1].split("<")[0])
        r = client.get(f"/read/{bid}/0/{n}")
        assert "The End" in r.text
        assert f"/read/{bid}/toc" in r.text
        reading = client.app.state.store.reading_list()
        assert reading[0]["percent"] == 100


def test_unknown_url_is_html_error_page(tmp_path):
    with _open(tmp_path, None) as client:
        r = client.get("/nope")
        assert r.status_code == 404
        assert r.headers["content-type"].startswith("text/html")
        assert "Return to Main Menu" in r.text


def test_bad_param_is_html_422(tmp_path):
    with _open(tmp_path, None) as client:
        bid = _bid(client)
        r = client.get(f"/read/{bid}/abc/1")
        assert 400 <= r.status_code < 500
        assert r.headers["content-type"].startswith("text/html")


def test_wrong_method_is_html_405(tmp_path):
    with _open(tmp_path, None) as client:
        r = client.post("/health")
        assert r.status_code == 405
        assert r.headers["content-type"].startswith("text/html")
        assert "allow" in r.headers


def test_reader_error_has_back_link_and_ibooks_only_for_epub(tmp_path):
    bad = make_epub(chapters=1)[:200]  # truncated: not a zip
    handler, _ = make_handler(bad)
    with make_client(handler, str(tmp_path / "cache")) as client:
        bid = _bid(client)
        r = client.get(f"/read/{bid}/0/1")
        assert r.status_code == 502
        assert f'href="/book/{bid}"' in r.text
        assert "iBooks" in r.text


def test_cbz_reader_error_does_not_suggest_ibooks(tmp_path):
    handler, _ = make_cbz_handler(b"not a zip at all")
    with make_client(handler, str(tmp_path / "cache")) as client:
        bid = _bid(client, url=CBZ_URL, media="application/vnd.comicbook+zip")
        r = client.get(f"/read/{bid}/0/1")
        assert r.status_code >= 400
        assert "iBooks" not in r.text
        assert f'href="/book/{bid}"' in r.text


def test_nonlinear_final_chapter_is_not_the_end(tmp_path):
    from tests.test_reader_nonlinear import _nonlinear_epub
    handler, _ = make_handler(_nonlinear_epub(2))
    with make_client(handler, str(tmp_path / "cache")) as client:
        bid = _bid(client)
        client.get(f"/read/{bid}", follow_redirects=False)
        text = client.get(f"/read/{bid}/2/1").text
        assert "The End" not in text
        assert f"/read/{bid}/toc" in text  # still a way out
        assert client.get(f"/read/{bid}/1/1").text.count("The End") == 1
