import asyncio
import logging

import pytest

from src.api.middleware import (
    LoggingMiddleware,
    RateLimitMiddleware,
    current_rate_limit_state,
)


async def _request(
    app,
    body=b"{}",
    client=("203.0.113.10", 5000),
    read_allowed=True,
):
    messages = []
    receive_count = 0

    async def receive():
        nonlocal receive_count
        receive_count += 1
        if not read_allowed:
            raise AssertionError("body was read before rejection")
        return {"type": "http.request", "body": body, "more_body": False}

    async def send(message):
        messages.append(message)

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "scheme": "http",
        "path": "/work",
        "raw_path": b"/work",
        "query_string": b"",
        "headers": [(b"authorization", b"Bearer test-value")],
        "client": client,
        "server": ("testserver", 80),
    }

    await app(scope, receive, send)
    return messages, receive_count


def _status(messages):
    return next(
        message["status"]
        for message in messages
        if message["type"] == "http.response.start"
    )


def _headers(messages):
    start = next(
        message
        for message in messages
        if message["type"] == "http.response.start"
    )
    return {
        key.decode("latin1").lower(): value.decode("latin1")
        for key, value in start["headers"]
    }


def _body(messages):
    return b"".join(
        message.get("body", b"")
        for message in messages
        if message["type"] == "http.response.body"
    )


def test_rate_limit_allows_request_and_adds_safe_headers():
    body_reads = []
    seen_state = []

    async def app(scope, receive, send):
        seen_state.append(current_rate_limit_state())
        body_reads.append((await receive())["body"])
        await send({
            "type": "http.response.start",
            "status": 200,
            "headers": [],
        })
        await send({"type": "http.response.body", "body": b"ok"})

    limited_app = RateLimitMiddleware(app, max_requests=2, window=60)

    messages, receive_count = asyncio.run(
        _request(limited_app, body=b"normal")
    )

    headers = _headers(messages)
    assert _status(messages) == 200
    assert _body(messages) == b"ok"
    assert receive_count == 1
    assert body_reads == [b"normal"]
    assert seen_state[0].allowed is True
    assert headers["x-ratelimit-limit"] == "2"
    assert headers["x-ratelimit-remaining"] == "1"
    assert "authorization" not in headers
    assert current_rate_limit_state() is None


def test_rate_limit_rejects_before_body_is_read_and_logs_safely(caplog):
    body_reads = []

    async def app(scope, receive, send):
        body_reads.append((await receive())["body"])
        await send({
            "type": "http.response.start",
            "status": 200,
            "headers": [],
        })
        await send({"type": "http.response.body", "body": b"ok"})

    limited_app = RateLimitMiddleware(app, max_requests=1, window=60)
    first_messages, first_receive_count = asyncio.run(
        _request(limited_app, body=b"first")
    )

    with caplog.at_level(logging.WARNING, logger="src.api.middleware"):
        second_messages, second_receive_count = asyncio.run(
            _request(
                limited_app,
                body=b"card=4111111111111111",
                read_allowed=False,
            )
        )

    headers = _headers(second_messages)
    assert _status(first_messages) == 200
    assert first_receive_count == 1
    assert _status(second_messages) == 429
    assert second_receive_count == 0
    assert body_reads == [b"first"]
    assert headers["x-ratelimit-limit"] == "1"
    assert headers["x-ratelimit-remaining"] == "0"
    assert "retry-after" in headers
    assert b"card=4111111111111111" not in _body(second_messages)
    assert "4111111111111111" not in caplog.text
    assert "authorization" not in caplog.text.lower()
    assert current_rate_limit_state() is None


def test_rate_limit_state_is_cleared_when_downstream_raises():
    seen_state = []

    async def app(scope, receive, send):
        seen_state.append(current_rate_limit_state())
        raise RuntimeError("downstream failed")

    async def exercise():
        with pytest.raises(RuntimeError):
            await _request(
                RateLimitMiddleware(app, max_requests=2, window=60)
            )
        return current_rate_limit_state()

    leaked_state = asyncio.run(exercise())

    assert seen_state[0].allowed is True
    assert leaked_state is None
    assert current_rate_limit_state() is None


def test_create_app_places_rate_limit_first_in_user_middleware():
    from src.api.server import create_app

    app = create_app()
    middleware_classes = [middleware.cls for middleware in app.user_middleware]

    assert middleware_classes[0] is RateLimitMiddleware
    assert middleware_classes.index(
        RateLimitMiddleware
    ) < middleware_classes.index(LoggingMiddleware)
