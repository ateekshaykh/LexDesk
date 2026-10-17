"""
secrets_box.py — encrypt small secrets (a lawyer's own Brevo API key) at rest.

The key comes from CREDENTIALS_KEY if set, otherwise it is derived from
SECRET_KEY. Changing either one makes already-saved secrets unreadable; they
then count as "not set" and the lawyer simply enters them again.
"""

import base64
import hashlib
import os

from cryptography.fernet import Fernet, InvalidToken


def _fernet():
    seed = os.environ.get("CREDENTIALS_KEY") or os.environ.get("SECRET_KEY", "change-me-in-production")
    key = base64.urlsafe_b64encode(hashlib.sha256(("lexdesk-credentials:" + seed).encode()).digest())
    return Fernet(key)


def encrypt(plain: str) -> str:
    return _fernet().encrypt(plain.encode()).decode()


def decrypt(token: str) -> str:
    """The original text, or "" if the token is missing, damaged or from another key."""
    if not token:
        return ""
    try:
        return _fernet().decrypt(token.encode()).decode()
    except (InvalidToken, ValueError):
        return ""
