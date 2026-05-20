import asyncio
import gzip
import importlib.util
import logging
from pathlib import Path

import pytest

_MODULE_PATH = (
    Path(__file__).resolve().parents[1] / "src" / "api" / "middleware.py"
)
_SPEC = importlib.util.spec_from_file_location("api_middleware", _MODULE_PATH)
_MODULE = importlib.util.module_from_spec(_SPEC)
assert _SPEC and _SPEC.loader
_SPEC.loader.exec_module(_MODULE)
BodyGuardMiddleware = _MODULE.BodyGuardMiddleware


def _gzip(payload: bytes) -> bytes:
    return gzip.compress(payload, mtime=0)


def _headers(messages):
    start = next(
        message
        for message in messages
        if message["type"] == "http.response.start"
    )
    return {name.lower(): value for name, value in start["headers"]}


def _body(messages):
    return b"".join(
        message.get("body", b"")
        for message in messages
        if message["type"] == "http.response.body"
    )


async def _call_middleware(middleware, scope, body):
    sent = False
    messages = []

    async def receive():
        nonlocal sent
        if sent:
            return {"type": "http.request", "body": b"", "more_body": False}
        sent = True
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message):
        messages.append(message)

    await middleware(scope, receive, send)
    return messages


def _scope(path="/submit", headers=None):
    return {
        "type": "http",
        "asgi": {"version": "3.0", "spec_version": "2.3"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": path,
        "raw_path": path.encode("ascii"),
        "query_string": b"",
        "headers": headers or [],
        "client": ("127.0.0.1", 1234),
        "server": ("testserver", 80),
        "state": {},
    }


def test_safe_gzip_body_is_decompressed_and_cleans_state():
    payload = b'{"message":"safe gzip body"}'
    compressed = _gzip(payload)
    scope = _scope(
        headers=[
            (b"content-type", b"application/json"),
            (b"content-encoding", b"gzip"),
            (b"content-length", str(len(compressed)).encode("ascii")),
        ]
    )

    async def app(inner_scope, receive, send):
        assert inner_scope["state"][BodyGuardMiddleware.state_key] is True
        headers = _headers(
            [
                {
                    "type": "http.response.start",
                    "headers": inner_scope["headers"],
                }
            ]
        )
        assert b"content-encoding" not in headers
        assert headers[b"content-length"] == str(len(payload)).encode("ascii")

        message = await receive()
        assert message["body"] == payload
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [],
            }
        )
        await send({"type": "http.response.body", "body": b"ok"})

    middleware = BodyGuardMiddleware(app, max_expansion_ratio=100)
    messages = asyncio.run(_call_middleware(middleware, scope, compressed))

    assert scope["state"] == {}
    assert _headers(messages)[b"x-body-guard"] == b"accepted"
    assert _body(messages) == b"ok"


def test_gzip_bomb_rejects_before_handler_without_body_leaks(caplog):
    secret_payload = b"secret-request-body-" + (b"a" * 4096)
    compressed = _gzip(secret_payload)
    scope = _scope(headers=[(b"content-encoding", b"gzip")])
    seen = {"handler_calls": 0}

    async def app(inner_scope, receive, send):
        seen["handler_calls"] += 1
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [],
            }
        )
        await send({"type": "http.response.body", "body": b"handler ran"})

    middleware = BodyGuardMiddleware(app, max_expansion_ratio=3)

    with caplog.at_level(logging.WARNING, logger="src.api.middleware"):
        messages = asyncio.run(_call_middleware(middleware, scope, compressed))

    start = next(
        message
        for message in messages
        if message["type"] == "http.response.start"
    )
    serialized_headers = b"\n".join(
        name + b":" + value for name, value in start["headers"]
    )

    assert start["status"] == 413
    assert seen["handler_calls"] == 0
    assert scope["state"] == {}
    assert _body(messages) == b"Request body rejected"
    assert _headers(messages)[b"x-body-guard"] == b"rejected"
    assert secret_payload not in serialized_headers
    assert secret_payload not in _body(messages)
    assert "secret-request-body" not in caplog.text


def test_oversized_compressed_gzip_body_is_rejected_before_handler():
    payload = b"small safe body"
    compressed = _gzip(payload)
    scope = _scope(headers=[(b"content-encoding", b"gzip")])
    seen = {"handler_calls": 0}

    async def app(inner_scope, receive, send):
        seen["handler_calls"] += 1
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [],
            }
        )
        await send({"type": "http.response.body", "body": b"handler ran"})

    middleware = BodyGuardMiddleware(app, max_compressed_bytes=1)
    messages = asyncio.run(_call_middleware(middleware, scope, compressed))
    start = next(
        message
        for message in messages
        if message["type"] == "http.response.start"
    )

    assert start["status"] == 413
    assert seen["handler_calls"] == 0
    assert scope["state"] == {}


def test_oversized_decompressed_gzip_body_is_rejected_before_handler():
    payload = b"decompressed body over limit"
    compressed = _gzip(payload)
    scope = _scope(headers=[(b"content-encoding", b"gzip")])
    seen = {"handler_calls": 0}

    async def app(inner_scope, receive, send):
        seen["handler_calls"] += 1
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [],
            }
        )
        await send({"type": "http.response.body", "body": b"handler ran"})

    middleware = BodyGuardMiddleware(
        app,
        max_decompressed_bytes=5,
        max_expansion_ratio=100,
    )
    messages = asyncio.run(_call_middleware(middleware, scope, compressed))
    start = next(
        message
        for message in messages
        if message["type"] == "http.response.start"
    )

    assert start["status"] == 413
    assert seen["handler_calls"] == 0
    assert scope["state"] == {}


def test_downstream_exception_still_cleans_request_state():
    payload = b'{"message":"safe before downstream error"}'
    compressed = _gzip(payload)
    scope = _scope(headers=[(b"content-encoding", b"gzip")])

    async def app(inner_scope, receive, send):
        assert inner_scope["state"][BodyGuardMiddleware.state_key] is True
        assert (await receive())["body"] == payload
        raise RuntimeError("downstream exploded")

    middleware = BodyGuardMiddleware(app, max_expansion_ratio=100)

    with pytest.raises(RuntimeError, match="downstream exploded"):
        asyncio.run(_call_middleware(middleware, scope, compressed))

    assert scope["state"] == {}


def test_non_gzip_request_passes_through_without_response_header():
    payload = b"plain request body"
    scope = _scope(headers=[(b"content-type", b"text/plain")])

    async def app(inner_scope, receive, send):
        assert inner_scope["headers"] == scope["headers"]
        assert (await receive())["body"] == payload
        await send(
            {
                "type": "http.response.start",
                "status": 204,
                "headers": [],
            }
        )
        await send({"type": "http.response.body", "body": b""})

    middleware = BodyGuardMiddleware(app)
    messages = asyncio.run(_call_middleware(middleware, scope, payload))

    assert scope["state"] == {}
    start = next(
        message
        for message in messages
        if message["type"] == "http.response.start"
    )
    assert start["status"] == 204
    assert b"x-body-guard" not in _headers(messages)
