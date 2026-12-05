"""Bounded, per-process login throttling for one development server worker."""

from collections import deque
from dataclasses import dataclass, field
from math import ceil
from threading import Lock
from time import monotonic

from shared_ledger.domain.errors import DomainError


@dataclass(slots=True)
class AccountAttempts:
    failures: deque[float] = field(default_factory=deque)
    pending: int = 0
    blocked_until: float = 0


class LoginThrottle:
    def __init__(self) -> None:
        self._lock = Lock()
        self._sources: dict[str, deque[float]] = {}
        self._accounts: dict[str, AccountAttempts] = {}
        self._next_prune = 0.0

    def _prune(self, now: float) -> None:
        self._sources = {
            key: attempts
            for key, attempts in self._sources.items()
            if attempts[-1] > now - 60
        }
        self._accounts = {
            key: state
            for key, state in self._accounts.items()
            if state.pending
            or state.blocked_until > now
            or (state.failures and state.failures[-1] > now - 600)
        }
        self._next_prune = now + 60

    def start(self, source: str, username: str) -> None:
        with self._lock:
            now = monotonic()
            if now >= self._next_prune:
                self._prune(now)
            if source not in self._sources and len(self._sources) >= 4096:
                raise DomainError("RATE_LIMITED", retry_after=60)
            attempts = self._sources.setdefault(source, deque())
            while attempts and attempts[0] <= now - 60:
                attempts.popleft()
            if len(attempts) >= 20:
                raise DomainError(
                    "RATE_LIMITED", retry_after=ceil(attempts[0] + 60 - now)
                )
            attempts.append(now)

            if username not in self._accounts and len(self._accounts) >= 4096:
                raise DomainError("RATE_LIMITED", retry_after=60)
            state = self._accounts.setdefault(username, AccountAttempts())
            while state.failures and state.failures[0] <= now - 600:
                state.failures.popleft()
            if state.blocked_until > now:
                raise DomainError(
                    "RATE_LIMITED", retry_after=ceil(state.blocked_until - now)
                )
            if len(state.failures) + state.pending >= 5:
                raise DomainError("RATE_LIMITED", retry_after=1)
            state.pending += 1

    def finish(self, username: str, *, failed: bool | None) -> None:
        with self._lock:
            state = self._accounts[username]
            state.pending -= 1
            if failed is False:
                state.failures.clear()
            elif failed is True:
                now = monotonic()
                state.failures.append(now)
                if len(state.failures) >= 5:
                    state.blocked_until = now + 300
                    state.failures.clear()
