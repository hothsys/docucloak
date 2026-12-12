"""Request policy tests using synthetic headers, without opening a listener."""

from email.message import Message
from http.server import SimpleHTTPRequestHandler
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from lib.web import Handler, _allows_local_request


def _headers(hosts=(), origins=()):
    headers = Message()
    for host in hosts:
        headers["Host"] = host
    for origin in origins:
        headers["Origin"] = origin
    return headers


@pytest.mark.parametrize("name", ["localhost", "127.0.0.1", "[::1]"])
def test_same_origin_at_configured_port(name):
    host = f"{name}:6123"
    assert _allows_local_request("GET", _headers([host]), 6123)
    assert _allows_local_request("POST", _headers([host], [f"http://{host}"]), 6123)


@pytest.mark.parametrize(
    "hosts",
    [[], ["example.invalid:6123"], ["localhost:5903"], ["localhost:6123", "localhost:6123"]],
)
def test_only_one_local_host_at_configured_port(hosts):
    assert not _allows_local_request("GET", _headers(hosts), 6123)


@pytest.mark.parametrize(
    "origin",
    ["http://example.invalid:6123", "null", "http://localhost:5903", "http://127.0.0.1:6123"],
)
def test_post_origin_must_match_host(origin):
    assert not _allows_local_request("POST", _headers(["localhost:6123"], [origin]), 6123)


def test_local_non_browser_post_stays_compatible():
    assert _allows_local_request("POST", _headers(["localhost:6123"]), 6123)


def test_rejected_headers_stop_dispatch(monkeypatch):
    monkeypatch.setattr(SimpleHTTPRequestHandler, "parse_request", lambda self: True)
    handler = object.__new__(Handler)
    handler.command = "POST"
    handler.headers = _headers(["localhost:6123"], ["http://example.invalid:6123"])
    handler.server = SimpleNamespace(server_address=("127.0.0.1", 6123))
    handler.send_error = Mock()
    assert not handler.parse_request()
    assert handler.close_connection
    handler.send_error.assert_called_once_with(403, "Forbidden")
