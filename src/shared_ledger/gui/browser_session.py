"""Opaque browser sessions. API tokens are never sent to the browser."""

from dataclasses import dataclass
from datetime import UTC, datetime
from secrets import token_urlsafe
from time import monotonic

from fastapi import Request, Response
from nicegui import app

COOKIE = "shared_ledger_session"
_LIMIT = 2048
_TICKET_TTL = 30


@dataclass(frozen=True, slots=True)
class BrowserSession:
    token: str
    epoch: str
    expires_at: datetime


class Sessions:
    def __init__(self) -> None:
        self._sessions: dict[str, BrowserSession] = {}
        self._tickets: dict[str, tuple[float, str]] = {}

    def _prune(self) -> None:
        now, wall = monotonic(), datetime.now(UTC)
        for key, (deadline, session_id) in list(self._tickets.items()):
            if deadline <= now:
                self._tickets.pop(key)
                self.revoke(session_id)
        for key, session in list(self._sessions.items()):
            if session.expires_at <= wall:
                self.revoke(key)

    def issue(self, session: BrowserSession) -> tuple[str, str]:
        self._prune()
        if len(self._sessions) >= _LIMIT:
            raise OverflowError("Browser session capacity reached")
        session_id, ticket = token_urlsafe(32), token_urlsafe(32)
        self._sessions[session_id] = session
        self._tickets[ticket] = monotonic() + _TICKET_TTL, session_id
        return session_id, ticket

    def consume(self, ticket: str) -> str | None:
        self._prune()
        entry = self._tickets.pop(ticket, None)
        return entry[1] if entry and self.get(entry[1]) is not None else None

    def get(self, session_id: str | None) -> BrowserSession | None:
        if (
            session_id is not None
            and (session := self._sessions.get(session_id)) is not None
        ):
            if session.expires_at > datetime.now(UTC):
                return session
            self.revoke(session_id)
        return None

    def revoke(self, session_id: str | None) -> None:
        if session_id is not None:
            self._sessions.pop(session_id, None)


sessions = Sessions()


@app.post("/_ledger/session", include_in_schema=False)
async def bind_browser(request: Request) -> Response:
    # A custom header cannot be sent by a cross-origin HTML form or non-CORS fetch.
    ticket = request.headers.get("X-Ledger-Session-Ticket", "")
    session_id = sessions.consume(ticket) if len(ticket) == 43 else None
    session = sessions.get(session_id)
    if session is None:
        return Response(status_code=403, headers={"Cache-Control": "no-store"})
    previous = request.cookies.get(COOKIE)
    if previous != session_id:
        sessions.revoke(previous)
    result = Response(status_code=204, headers={"Cache-Control": "no-store"})
    result.set_cookie(
        COOKIE,
        session_id,
        max_age=max(0, int((session.expires_at - datetime.now(UTC)).total_seconds())),
        httponly=True,
        samesite="strict",
        secure=request.url.scheme == "https",
        path="/",
    )
    return result


@app.post("/_ledger/session/clear", include_in_schema=False)
async def clear_browser(request: Request) -> Response:
    if request.headers.get("X-Ledger-Session-Clear") != "1":
        return Response(status_code=403)
    result = Response(status_code=204, headers={"Cache-Control": "no-store"})
    # A stale tab must not delete a later login's cookie.
    if sessions.get(request.cookies.get(COOKIE)) is None:
        result.delete_cookie(COOKIE, httponly=True, samesite="strict", path="/")
    return result
