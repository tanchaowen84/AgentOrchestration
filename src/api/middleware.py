"""API middleware components."""

import logging
import time
import zlib
from typing import Awaitable, Callable, Dict, List, MutableMapping, Tuple

from starlette.middleware.base import BaseHTTPMiddleware
from starlette.requests import Request
from starlette.responses import Response

logger = logging.getLogger(__name__)

Scope = MutableMapping[str, object]
Message = MutableMapping[str, object]
Receive = Callable[[], Awaitable[Message]]
Send = Callable[[Message], Awaitable[None]]
HeaderList = List[Tuple[bytes, bytes]]


class BodyGuardRejection(Exception):
    def __init__(self, status_code: int, reason: str):
        super().__init__(reason)
        self.status_code = status_code
        self.reason = reason


class BodyGuardMiddleware:
    """Reject unsafe gzip bodies before the app handler runs."""

    state_key = "_body_guard_active"

    def __init__(
        self,
        app,
        max_compressed_bytes: int = 2 * 1024 * 1024,
        max_decompressed_bytes: int = 8 * 1024 * 1024,
        max_expansion_ratio: int = 30,
    ):
        if max_compressed_bytes <= 0:
            raise ValueError("max_compressed_bytes must be positive")
        if max_decompressed_bytes <= 0:
            raise ValueError("max_decompressed_bytes must be positive")
        if max_expansion_ratio <= 0:
            raise ValueError("max_expansion_ratio must be positive")

        self.app = app
        self.max_compressed_bytes = max_compressed_bytes
        self.max_decompressed_bytes = max_decompressed_bytes
        self.max_expansion_ratio = max_expansion_ratio

    async def __call__(
        self,
        scope: Scope,
        receive: Receive,
        send: Send,
    ) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        state = self._request_state(scope)
        state[self.state_key] = True

        try:
            if not self._is_gzip_request(scope):
                await self.app(scope, receive, send)
                return

            try:
                decompressed_body = await self._decompress_request_body(
                    receive,
                )
            except BodyGuardRejection as exc:
                logger.warning("Rejected gzip request body: %s", exc.reason)
                await self._send_rejection(send, exc.status_code)
                return

            guarded_scope = self._scope_for_decompressed_body(
                scope,
                len(decompressed_body),
            )
            replay_receive = self._receive_from_body(decompressed_body)
            await self.app(
                guarded_scope,
                replay_receive,
                self._guarded_send(send, "accepted"),
            )
        finally:
            state.pop(self.state_key, None)

    def _request_state(self, scope: Scope) -> Dict[str, object]:
        state = scope.setdefault("state", {})
        if not isinstance(state, dict):
            return {}
        return state

    def _is_gzip_request(self, scope: Scope) -> bool:
        encodings: List[bytes] = []
        for name, value in self._headers(scope):
            if name.lower() == b"content-encoding":
                encodings.extend(
                    part.strip().lower() for part in value.split(b",")
                )
        return b"gzip" in encodings

    async def _decompress_request_body(self, receive: Receive) -> bytes:
        decompressor = zlib.decompressobj(zlib.MAX_WBITS | 16)
        chunks: List[bytes] = []
        compressed_size = 0
        decompressed_size = 0

        while True:
            message = await receive()
            message_type = message.get("type")

            if message_type == "http.disconnect":
                raise BodyGuardRejection(400, "client_disconnected")
            if message_type != "http.request":
                raise BodyGuardRejection(400, "invalid_asgi_message")

            chunk = message.get("body", b"") or b""
            if not isinstance(chunk, bytes):
                raise BodyGuardRejection(400, "invalid_body_chunk")

            compressed_size += len(chunk)
            if compressed_size > self.max_compressed_bytes:
                raise BodyGuardRejection(413, "compressed_size_exceeded")

            try:
                remaining = self.max_decompressed_bytes - decompressed_size + 1
                data = decompressor.decompress(chunk, remaining)
            except zlib.error:
                raise BodyGuardRejection(400, "invalid_gzip")

            chunks.append(data)
            decompressed_size += len(data)
            if (
                decompressed_size > self.max_decompressed_bytes
                or decompressor.unconsumed_tail
            ):
                raise BodyGuardRejection(413, "decompressed_size_exceeded")

            if not message.get("more_body", False):
                break

        try:
            flushed = decompressor.flush()
        except zlib.error:
            raise BodyGuardRejection(400, "invalid_gzip")

        chunks.append(flushed)
        decompressed_size += len(flushed)

        if decompressed_size > self.max_decompressed_bytes:
            raise BodyGuardRejection(413, "decompressed_size_exceeded")
        if not decompressor.eof or decompressor.unused_data:
            raise BodyGuardRejection(400, "invalid_gzip")
        max_expanded = compressed_size * self.max_expansion_ratio
        if compressed_size and decompressed_size > max_expanded:
            raise BodyGuardRejection(413, "expansion_ratio_exceeded")

        return b"".join(chunks)

    def _scope_for_decompressed_body(
        self,
        scope: Scope,
        content_length: int,
    ) -> Scope:
        guarded_scope = dict(scope)
        headers: HeaderList = [
            (name, value)
            for name, value in self._headers(scope)
            if name.lower() not in {b"content-encoding", b"content-length"}
        ]
        encoded_length = str(content_length).encode("ascii")
        headers.append((b"content-length", encoded_length))
        guarded_scope["headers"] = headers
        return guarded_scope

    def _receive_from_body(self, body: bytes) -> Receive:
        sent = False

        async def receive() -> Message:
            nonlocal sent
            if sent:
                return {
                    "type": "http.request",
                    "body": b"",
                    "more_body": False,
                }
            sent = True
            return {
                "type": "http.request",
                "body": body,
                "more_body": False,
            }

        return receive

    def _guarded_send(self, send: Send, result: str) -> Send:
        async def guarded(message: Message) -> None:
            if message.get("type") == "http.response.start":
                headers = list(message.get("headers", []))
                headers.append((b"x-body-guard", result.encode("ascii")))
                message = dict(message)
                message["headers"] = headers
            await send(message)

        return guarded

    async def _send_rejection(self, send: Send, status_code: int) -> None:
        body = b"Request body rejected"
        await send(
            {
                "type": "http.response.start",
                "status": status_code,
                "headers": [
                    (b"content-type", b"text/plain; charset=utf-8"),
                    (b"content-length", str(len(body)).encode("ascii")),
                    (b"x-body-guard", b"rejected"),
                ],
            }
        )
        await send(
            {
                "type": "http.response.body",
                "body": body,
                "more_body": False,
            }
        )

    def _headers(self, scope: Scope) -> HeaderList:
        return list(scope.get("headers") or [])


class AuthMiddleware(BaseHTTPMiddleware):
    async def dispatch(
        self,
        request: Request,
        call_next: Callable,
    ) -> Response:
        if (
            request.url.path.startswith("/api/v2")
            and request.url.path != "/api/v2/auth/token"
        ):
            token = request.headers.get("Authorization", "")
            if not token.startswith("Bearer "):
                return Response(status_code=401, content="Unauthorized")
        return await call_next(request)


class RateLimitMiddleware(BaseHTTPMiddleware):
    def __init__(self, app, max_requests: int = 100, window: int = 60):
        super().__init__(app)
        self.max_requests = max_requests
        self.window = window
        self._requests = {}

    async def dispatch(
        self,
        request: Request,
        call_next: Callable,
    ) -> Response:
        client_ip = request.client.host if request.client else "unknown"
        now = time.time()

        if client_ip not in self._requests:
            self._requests[client_ip] = []

        self._requests[client_ip] = [
            t for t in self._requests[client_ip] if now - t < self.window
        ]

        if len(self._requests[client_ip]) >= self.max_requests:
            return Response(status_code=429, content="Too many requests")

        self._requests[client_ip].append(now)
        return await call_next(request)


class LoggingMiddleware(BaseHTTPMiddleware):
    async def dispatch(
        self,
        request: Request,
        call_next: Callable,
    ) -> Response:
        start = time.time()
        response = await call_next(request)
        duration = time.time() - start
        logger.info(
            "%s %s %s %.3fs",
            request.method,
            request.url.path,
            response.status_code,
            duration,
        )
        return response

# 2019-03-01T18:35:19 update

# 2019-04-03T13:22:05 update

# 2019-04-30T17:18:49 update

# 2019-08-20T09:29:03 update

# 2019-08-30T15:52:06 update

# 2019-11-23T16:58:42 update

# 2020-02-18T10:04:07 update

# 2020-04-21T17:35:30 update

# 2020-05-22T11:10:34 update

# 2020-07-02T12:31:26 update

# 2020-07-05T13:52:59 update

# 2020-08-21T20:36:45 update

# 2021-01-19T09:17:15 update

# 2021-01-29T11:34:24 update

# 2021-02-04T15:21:21 update

# 2021-04-19T19:23:15 update

# 2021-05-20T16:50:15 update

# 2021-06-22T19:23:44 update

# 2021-09-09T13:44:55 update

# 2021-09-16T09:30:20 update

# 2021-10-14T20:42:33 update

# 2021-12-28T16:39:14 update

# 2022-01-26T19:07:27 update

# 2022-01-28T08:03:41 update

# 2022-03-23T12:17:02 update

# 2022-04-06T12:12:27 update

# 2022-04-21T14:53:01 update

# 2022-06-30T08:37:32 update

# 2022-07-06T10:44:45 update

# 2022-11-02T11:12:47 update

# 2022-11-15T20:54:21 update

# 2022-11-23T14:13:34 update

# 2023-01-26T10:03:44 update

# 2023-02-09T17:08:10 update

# 2023-02-16T10:04:00 update

# 2023-03-14T11:52:03 update

# 2023-04-10T12:42:07 update

# 2023-04-26T10:43:39 update

# 2023-06-27T08:18:07 update

# 2023-08-30T15:30:40 update

# 2023-08-30T14:10:05 update

# 2023-10-09T18:32:46 update

# 2023-11-21T20:35:55 update

# 2024-03-07T19:17:39 update

# 2024-04-01T18:06:19 update

# 2024-07-18T15:37:34 update

# 2024-07-25T09:21:53 update

# 2024-08-12T14:24:22 update

# 2024-11-18T08:50:54 update

# 2025-04-08T12:43:05 update

# 2025-06-03T08:10:47 update

# 2025-06-12T08:37:52 update

# 2025-06-17T08:36:56 update

# 2025-07-02T18:09:42 update

# 2025-07-22T12:39:21 update

# 2025-10-13T12:13:46 update

# 2025-12-05T09:44:22 update

# 2025-12-22T18:34:47 update

# 2026-01-26T15:36:23 update

# 2026-02-13T12:36:40 update

# 2026-02-26T11:07:15 update

# 2026-03-19T11:00:17 update

# 2026-03-27T12:58:53 update

# 2026-05-12T17:19:36 update
