"""Shared HTTP parameters, authentication extraction and request metadata."""

import re
from typing import Annotated
from uuid import UUID

from fastapi import Depends, Header, Request, Security
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from shared_ledger.application.common import RequestInfo

PREFIX = "/api/v1"
_EPOCH = r"^[1-9][0-9]{0,18}$"
_BEARER = re.compile(r"Bearer ([A-Za-z0-9_-]{43})", re.IGNORECASE | re.ASCII)
_bearer_scheme = HTTPBearer(auto_error=False)


def info(request: Request) -> RequestInfo:
    return request.state.info


def bearer_token(
    request: Request,
    _credential: Annotated[
        HTTPAuthorizationCredentials | None, Security(_bearer_scheme)
    ],
) -> str | None:
    values = request.headers.getlist("authorization")
    matched = _BEARER.fullmatch(values[0]) if len(values) == 1 else None
    return matched[1] if matched is not None else None


BearerToken = Annotated[str | None, Depends(bearer_token)]
IdempotencyKey = Annotated[UUID, Header(alias="Idempotency-Key")]
BusinessEpoch = Annotated[str, Header(alias="X-Business-Epoch", pattern=_EPOCH)]
