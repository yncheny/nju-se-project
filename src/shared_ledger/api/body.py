"""Bound JSON request bodies before FastAPI parses them."""

import json

from starlette.requests import ClientDisconnect, Request
from starlette.types import ASGIApp, Receive, Scope, Send

from shared_ledger.application.common import RequestInfo
from shared_ledger.domain.errors import DomainError

from .responses import failure

_LIMIT = 256 * 1024
_JSON_POSTS = {"/api/v1/auth/register", "/api/v1/auth/login", "/api/v1/ledgers"}


def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = {}
    for name, value in pairs:
        if name in result:
            raise ValueError("Repeated JSON key.")
        result[name] = value
    return result


def _invalid_constant(_name: str) -> None:
    raise ValueError("Unsupported JSON constant.")


class RequestBoundary:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        info = RequestInfo()
        scope.setdefault("state", {})["info"] = info
        if scope["method"] != "POST" or scope["path"] not in _JSON_POSTS:
            await self.app(scope, receive, send)
            return

        request = Request(scope, receive)
        media_type = request.headers.get("content-type", "").split(";", 1)[0]
        if media_type.strip().lower() != "application/json":
            await failure(info, DomainError("UNSUPPORTED_MEDIA_TYPE"))(
                scope, receive, send
            )
            return
        body = bytearray()
        try:
            async for chunk in request.stream():
                if len(body) + len(chunk) > _LIMIT:
                    await failure(info, DomainError("PAYLOAD_TOO_LARGE"))(
                        scope, receive, send
                    )
                    return
                body.extend(chunk)
            json.loads(
                body.decode("utf-8"),
                object_pairs_hook=_unique_keys,
                parse_constant=_invalid_constant,
            )
        except ClientDisconnect:
            return
        except (ValueError, RecursionError):
            await failure(info, DomainError("MALFORMED_REQUEST"))(scope, receive, send)
            return

        delivered = False

        async def read_buffer():
            nonlocal delivered
            if delivered:
                return await receive()
            delivered = True
            return {"type": "http.request", "body": bytes(body), "more_body": False}

        await self.app(scope, read_buffer, send)
