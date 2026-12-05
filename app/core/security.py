"""Κωδικοί (Argon2) και απλή προστασία από επαναλαμβανόμενες αποτυχημένες συνδέσεις."""

from __future__ import annotations

import time

from argon2 import PasswordHasher
from argon2.exceptions import VerificationError, VerifyMismatchError

_hasher = PasswordHasher()

MIN_PASSWORD_LENGTH = 10
MAX_FAILURES = 5
LOCKOUT_SECONDS = 300


def hash_password(password: str) -> str:
    if len(password) < MIN_PASSWORD_LENGTH:
        raise ValueError(f"Ο κωδικός πρέπει να έχει τουλάχιστον {MIN_PASSWORD_LENGTH} χαρακτήρες")
    return _hasher.hash(password)


def verify_password(password_hash: str, password: str) -> bool:
    try:
        return _hasher.verify(password_hash, password)
    except (VerifyMismatchError, VerificationError):
        return False


class LoginThrottle:
    """Μετά από 5 αποτυχίες, κλείδωμα 5 λεπτών. Κρατιέται στη μνήμη (ένας χρήστης, ένας server)."""

    def __init__(self, clock=time.monotonic) -> None:
        self._clock = clock
        self._failures: list[float] = []
        self._locked_until = 0.0

    def is_locked(self) -> bool:
        return self._clock() < self._locked_until

    def seconds_left(self) -> int:
        return max(0, int(self._locked_until - self._clock()))

    def fail(self) -> None:
        now = self._clock()
        self._failures = [t for t in self._failures if now - t < LOCKOUT_SECONDS]
        self._failures.append(now)
        if len(self._failures) >= MAX_FAILURES:
            self._locked_until = now + LOCKOUT_SECONDS
            self._failures.clear()

    def success(self) -> None:
        self._failures.clear()
