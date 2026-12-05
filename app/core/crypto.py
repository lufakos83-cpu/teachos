"""Κρυπτογράφηση αρχείων backup πριν φύγουν από τον υπολογιστή.

Μορφή: MAGIC (6) | salt (16) | nonce (12) | AES-256-GCM(ciphertext + tag)
Το κλειδί παράγεται από τον κωδικό backup με scrypt. Χωρίς τον κωδικό το αρχείο
δεν ανοίγει, ούτε από τη Google ούτε από κανέναν άλλον.
"""

from __future__ import annotations

import os

from cryptography.exceptions import InvalidTag
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.kdf.scrypt import Scrypt

MAGIC = b"TOSB1\n"
MIN_PASSPHRASE = 12


class CryptoError(Exception):
    pass


def _key(passphrase: str, salt: bytes) -> bytes:
    return Scrypt(salt=salt, length=32, n=2**15, r=8, p=1).derive(passphrase.encode("utf-8"))


def encrypt(data: bytes, passphrase: str) -> bytes:
    if len(passphrase) < MIN_PASSPHRASE:
        raise CryptoError(f"Ο κωδικός backup πρέπει να έχει τουλάχιστον {MIN_PASSPHRASE} "
                          "χαρακτήρες")
    salt, nonce = os.urandom(16), os.urandom(12)
    return MAGIC + salt + nonce + AESGCM(_key(passphrase, salt)).encrypt(nonce, data, MAGIC)


def decrypt(blob: bytes, passphrase: str) -> bytes:
    if not blob.startswith(MAGIC) or len(blob) < len(MAGIC) + 28 + 16:
        raise CryptoError("Το αρχείο δεν είναι κρυπτογραφημένο backup του TeachOS")
    salt = blob[len(MAGIC):len(MAGIC) + 16]
    nonce = blob[len(MAGIC) + 16:len(MAGIC) + 28]
    try:
        return AESGCM(_key(passphrase, salt)).decrypt(nonce, blob[len(MAGIC) + 28:], MAGIC)
    except InvalidTag as exc:
        raise CryptoError("Λάθος κωδικός backup ή αλλοιωμένο αρχείο") from exc
