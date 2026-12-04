"""Slow down password guessing on the sign-in endpoints.

Each email address gets MAX_FAILURES password attempts per window. After the
last one fails, that address is refused for a full WINDOW_SECONDS, whatever
password is sent; a correct sign-in before then clears the count.

The count is kept per email address, not per IP. Behind Traefik every request
arrives from the proxy's address, so a per-IP count would lump every user
together. It applies to addresses with no account too, so a refusal says
nothing about which emails are registered. The cost: someone who knows a
staff email can keep that account locked by repeatedly entering wrong passwords.

Counts live in Redis so every API worker shares them. If Redis cannot be
reached the count falls back to this process's memory rather than failing the
sign-in, and Redis is retried after a minute.
"""
from __future__ import annotations

import hashlib
import math
import sys
import threading
import time
from typing import Optional

import redis
from fastapi import HTTPException

from app.logging_config import get_logger
from app.tasks.locks import get_redis

log = get_logger(__name__)

MAX_FAILURES = 5
WINDOW_SECONDS = 15 * 60
_REDIS_RETRY_SECONDS = 60

_memory: dict[str, tuple[int, float]] = {}  # key -> (attempts, monotonic expiry)
_memory_lock = threading.Lock()
_client: Optional[redis.Redis] = None
_redis_down_until = 0.0


def _key(email: str) -> str:
    # Hashed so Redis never holds a list of the addresses people tried.
    digest = hashlib.sha256(email.strip().lower().encode("utf-8")).hexdigest()
    return f"login-attempts:{digest}"


def _redis() -> Optional[redis.Redis]:
    """The shared Redis, or None to count in memory (tests, or Redis down)."""
    global _client
    if "pytest" in sys.modules or time.monotonic() < _redis_down_until:
        return None
    if _client is None:
        _client = get_redis()
    return _client


def _redis_failed(exc: Exception) -> None:
    global _redis_down_until
    _redis_down_until = time.monotonic() + _REDIS_RETRY_SECONDS
    log.warning("Login limiter: Redis unavailable, counting in memory for now (%s)", exc)


def _count_attempt(key: str) -> tuple[int, int]:
    """Add one attempt; return (attempts in this window, seconds the window has left)."""
    client = _redis()
    if client is not None:
        try:
            pipe = client.pipeline()
            pipe.incr(key)
            pipe.ttl(key)
            attempts, ttl = pipe.execute()
            if ttl < 0:  # a new key, or one somehow left without an expiry
                client.expire(key, WINDOW_SECONDS)
                ttl = WINDOW_SECONDS
            return int(attempts), int(ttl)
        except redis.RedisError as exc:
            _redis_failed(exc)
    now = time.monotonic()
    with _memory_lock:
        attempts, expires = _memory.get(key, (0, 0.0))
        if expires <= now:
            attempts, expires = 0, now + WINDOW_SECONDS
        _memory[key] = (attempts + 1, expires)
        return attempts + 1, math.ceil(expires - now)


def _restart_window(key: str) -> None:
    """Make the lockout that starts now last a full window."""
    client = _redis()
    if client is not None:
        try:
            client.expire(key, WINDOW_SECONDS)
            return
        except redis.RedisError as exc:
            _redis_failed(exc)
    with _memory_lock:
        if key in _memory:
            _memory[key] = (_memory[key][0], time.monotonic() + WINDOW_SECONDS)


def _clear(key: str) -> None:
    client = _redis()
    if client is not None:
        try:
            client.delete(key)
        except redis.RedisError as exc:
            _redis_failed(exc)
    with _memory_lock:
        _memory.pop(key, None)


def authenticate(users, email: str, password: str):
    """`users.authenticate(email, password)`, refused with 429 while `email` is locked.

    The attempt is counted before the password is checked, so a burst of
    parallel requests cannot squeeze in more than MAX_FAILURES guesses.
    """
    key = _key(email)
    attempts, seconds_left = _count_attempt(key)
    if attempts > MAX_FAILURES:
        minutes = max(1, math.ceil(seconds_left / 60))
        raise HTTPException(
            status_code=429,
            detail=(
                "Too many wrong passwords for this email. "
                f"Try again in {minutes} minute{'s' if minutes != 1 else ''}."
            ),
            headers={"Retry-After": str(max(seconds_left, 1))},
        )
    user = users.authenticate(email, password)
    if user is not None:
        _clear(key)
    elif attempts == MAX_FAILURES:
        _restart_window(key)
    return user


def reset() -> None:
    """Forget every in-memory count. For tests."""
    with _memory_lock:
        _memory.clear()
