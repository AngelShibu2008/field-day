"""Symmetric encryption for secrets at rest (OAuth tokens, PKCE verifiers)."""

import logging
import os
from functools import lru_cache

from cryptography.fernet import Fernet, InvalidToken

from ..config import BACKEND_DIR, get_settings

log = logging.getLogger(__name__)
DEV_KEY_FILE = BACKEND_DIR / ".token_key"


@lru_cache
def _fernet() -> Fernet:
    key = get_settings().token_encryption_key.strip()
    if not key:
        if DEV_KEY_FILE.exists():
            key = DEV_KEY_FILE.read_text().strip()
        else:
            key = Fernet.generate_key().decode()
            DEV_KEY_FILE.write_text(key)
            os.chmod(DEV_KEY_FILE, 0o600)
            log.warning("TOKEN_ENCRYPTION_KEY not set; generated a development key in %s", DEV_KEY_FILE.name)
    return Fernet(key.encode())


def encrypt(value: str) -> str:
    return _fernet().encrypt(value.encode()).decode()


def decrypt(value: str) -> str:
    try:
        return _fernet().decrypt(value.encode()).decode()
    except InvalidToken:
        raise ValueError("Stored credential can't be decrypted (was TOKEN_ENCRYPTION_KEY changed?)") from None
