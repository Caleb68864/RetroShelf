"""Request paths written to the logs cannot forge lines or flood them."""
import logging

from app.main import _log_path
from tests.test_reader_routes import make_client, make_handler
from tests.test_reader_shelve import make_epub


def test_log_path_escapes_control_characters_and_clips():
    out = _log_path("/book/x\nFAKE LINE\r\x00")
    assert "\n" not in out and "\r" not in out and "\x00" not in out
    assert len(_log_path("/" + "a" * 5000)) < 260


def test_bad_id_log_line_is_a_single_clean_line(tmp_path, caplog):
    handler, _ = make_handler(make_epub(chapters=1))
    with make_client(handler, str(tmp_path / "cache")) as client:
        with caplog.at_level(logging.WARNING):
            r = client.get("/book/zz%0aFORGED%20line")
        assert r.status_code == 404
    msgs = [m for m in caplog.messages if "BadIdError" in m]
    assert msgs and all("\n" not in m for m in msgs)
