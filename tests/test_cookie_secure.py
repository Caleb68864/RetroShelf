"""Secure attributes on bridge cookies when the public URL uses HTTPS."""

from tests.test_reader_routes import _bid, _token, make_client, make_handler
from tests.test_reader_shelve import make_epub


HTTPS = {"x-forwarded-proto": "https"}


def _cookies(response):
    return response.headers.get_list("set-cookie")


def test_01_rs_key_cookie_is_secure_for_https_public_url(tmp_path):
    handler, _ = make_handler(make_epub(chapters=2))
    env = {
        "BRIDGE_PUBLIC_URL": "https://shelf.example.test",
        "BRIDGE_ACCESS_KEY": "test-key",
    }
    with make_client(handler, str(tmp_path), env) as client:
        response = client.get("/?key=test-key", follow_redirects=False, headers=HTTPS)
        assert any("rs_key=" in value and "Secure" in value
                   for value in _cookies(response))


def test_02_display_preference_cookie_is_secure_for_https_public_url(tmp_path):
    handler, _ = make_handler(make_epub(chapters=2))
    env = {
        "BRIDGE_PUBLIC_URL": "https://shelf.example.test",
        "BRIDGE_ACCESS_KEY": "test-key",
    }
    with make_client(handler, str(tmp_path), env) as client:
        client.get("/?key=test-key", follow_redirects=False, headers=HTTPS)
        token = _token(client)
        response = client.get(
            f"/prefs?big=toggle&next=/&t={token}&key=test-key",
            follow_redirects=False, headers=HTTPS,
        )
        assert any("rs_big=" in value and "Secure" in value
                   for value in _cookies(response))


def test_03_device_cookie_is_secure_for_https_public_url(tmp_path):
    handler, _ = make_handler(make_epub(chapters=2))
    env = {
        "BRIDGE_PUBLIC_URL": "https://shelf.example.test",
        "BRIDGE_ACCESS_KEY": "test-key",
        "PER_DEVICE_POSITIONS": "1",
    }
    with make_client(handler, str(tmp_path), env) as client:
        client.get("/?key=test-key", follow_redirects=False, headers=HTTPS)
        bid = _bid(client)
        response = client.get(f"/read/{bid}/1/1?key=test-key",
                              follow_redirects=False, headers=HTTPS)
        assert any("rs_device=" in value and "Secure" in value
                   for value in _cookies(response))


def test_04_bridge_cookies_are_not_secure_without_https_public_url(tmp_path):
    handler, _ = make_handler(make_epub(chapters=2))
    env = {"BRIDGE_ACCESS_KEY": "test-key", "PER_DEVICE_POSITIONS": "1"}
    with make_client(handler, str(tmp_path), env) as client:
        response = client.get("/?key=test-key", follow_redirects=False)
        assert any("rs_key=" in value for value in _cookies(response))
        assert all("Secure" not in value for value in _cookies(response))

        token = _token(client)
        response = client.get(
            f"/prefs?big=toggle&next=/&t={token}&key=test-key",
            follow_redirects=False,
        )
        assert any("rs_big=" in value for value in _cookies(response))
        assert all("Secure" not in value for value in _cookies(response))

        bid = _bid(client)
        response = client.get(f"/read/{bid}/1/1?key=test-key",
                              follow_redirects=False)
        assert any("rs_device=" in value for value in _cookies(response))
        assert all("Secure" not in value for value in _cookies(response))


def test_05_https_public_url_but_plain_http_lan_request_gets_usable_cookies(tmp_path):
    """An old iPad on http://LAN-ip must not get Secure cookies it would drop."""
    handler, _ = make_handler(make_epub(chapters=2))
    env = {"BRIDGE_PUBLIC_URL": "https://shelf.example.test",
           "BRIDGE_ACCESS_KEY": "test-key", "PER_DEVICE_POSITIONS": "1"}
    with make_client(handler, str(tmp_path), env) as client:
        response = client.get("/?key=test-key", follow_redirects=False)
        assert any("rs_key=" in v for v in _cookies(response))
        assert all("Secure" not in v for v in _cookies(response))
        bid = _bid(client)
        response = client.get(f"/read/{bid}/1/1?key=test-key", follow_redirects=False)
        assert any("rs_device=" in v for v in _cookies(response))
        assert all("Secure" not in v for v in _cookies(response))


def test_06_https_public_url_and_public_host_header_is_secure(tmp_path):
    handler, _ = make_handler(make_epub(chapters=2))
    env = {"BRIDGE_PUBLIC_URL": "https://shelf.example.test",
           "BRIDGE_ACCESS_KEY": "test-key"}
    with make_client(handler, str(tmp_path), env) as client:
        response = client.get("/?key=test-key", follow_redirects=False,
                              headers={"host": "shelf.example.test"})
        assert any("rs_key=" in v and "Secure" in v for v in _cookies(response))


def test_07_forwarded_proto_http_is_not_secure(tmp_path):
    handler, _ = make_handler(make_epub(chapters=2))
    env = {"BRIDGE_PUBLIC_URL": "https://shelf.example.test",
           "BRIDGE_ACCESS_KEY": "test-key"}
    with make_client(handler, str(tmp_path), env) as client:
        response = client.get("/?key=test-key", follow_redirects=False,
                              headers={"host": "shelf.example.test",
                                       "x-forwarded-proto": "http"})
        assert any("rs_key=" in v for v in _cookies(response))
        assert all("Secure" not in v for v in _cookies(response))


def test_08_session_and_prefs_cookies_not_secure_on_plain_http_lan(tmp_path):
    handler, _ = make_handler(make_epub(chapters=2))
    env = {"BRIDGE_PUBLIC_URL": "https://shelf.example.test",
           "BRIDGE_ACCESS_KEY": "test-key"}
    with make_client(handler, str(tmp_path), env) as client:
        client.get("/?key=test-key", follow_redirects=False)
        token = _token(client)
        response = client.get(f"/prefs?big=toggle&next=/&t={token}&key=test-key",
                              follow_redirects=False)
        assert any("rs_big=" in v for v in _cookies(response))
        assert all("Secure" not in v for v in _cookies(response))


def test_09_public_url_with_port_and_userinfo_matches_host_header(tmp_path):
    handler, _ = make_handler(make_epub(chapters=2))
    for public, host in (("https://shelf.example.test:443", "shelf.example.test"),
                         ("https://shelf.example.test:8443", "shelf.example.test:8443")):
        env = {"BRIDGE_PUBLIC_URL": public, "BRIDGE_ACCESS_KEY": "test-key"}
        with make_client(handler, str(tmp_path), env) as client:
            response = client.get("/?key=test-key", follow_redirects=False,
                                  headers={"host": host})
            assert any("rs_key=" in v and "Secure" in v for v in _cookies(response)), public


def test_10_other_host_without_forwarded_proto_is_not_secure(tmp_path):
    handler, _ = make_handler(make_epub(chapters=2))
    env = {"BRIDGE_PUBLIC_URL": "https://shelf.example.test",
           "BRIDGE_ACCESS_KEY": "test-key"}
    with make_client(handler, str(tmp_path), env) as client:
        response = client.get("/?key=test-key", follow_redirects=False,
                              headers={"host": "192.168.1.5:8099"})
        assert all("Secure" not in v for v in _cookies(response))
