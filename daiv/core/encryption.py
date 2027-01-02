"""
Encryption of the secrets DAIV stores in its database.

New values are written as ``daiv2.aes256gcm.<urlsafe-b64(nonce || ciphertext || tag)>``: AES-256-GCM
with a random 96-bit nonce, the ``daiv2.aes256gcm`` header bound as associated data. Values without
a header are legacy Fernet tokens (AES-128-CBC + HMAC-SHA256), which stay readable; urlsafe base64
never contains a dot, so the header can't be mistaken for one. ``DAIV_ENCRYPTION_ALGORITHM=fernet``
switches writes back to Fernet, and the ``reencrypt_secrets`` command rewrites stored values in the
configured format.

Both keys come from the same secret, ``DAIV_ENCRYPTION_KEY`` or else ``DJANGO_SECRET_KEY``, through
separate HKDF derivations, except that a raw Fernet key in ``DAIV_ENCRYPTION_KEY`` is the Fernet key.
``keyed_code`` derives a third key from it, for codes that recognize a value DAIV must not keep.
"""

from __future__ import annotations

import base64
import hmac
import logging
import os
from functools import lru_cache

from django.conf import settings

from cryptography.exceptions import InvalidTag
from cryptography.fernet import Fernet, InvalidToken
from cryptography.hazmat.primitives.ciphers.aead import AESGCM
from cryptography.hazmat.primitives.hashes import SHA256, SHA384
from cryptography.hazmat.primitives.kdf.hkdf import HKDF

logger = logging.getLogger("daiv.core")

AES256GCM = "aes256gcm"
FERNET = "fernet"

_AES256GCM_HEADER = f"daiv2.{AES256GCM}"
_NONCE_BYTES = 12
_HKDF_SALT = b"daiv-site-configuration"

_fernet: Fernet | None = None
_aesgcm: AESGCM | None = None


def _secret_material() -> bytes:
    """
    Return the secret both keys derive from: ``DAIV_ENCRYPTION_KEY`` when set, else ``DJANGO_SECRET_KEY``.
    """
    from core.conf import settings as core_settings

    if core_settings.ENCRYPTION_KEY is not None:
        raw = core_settings.ENCRYPTION_KEY.get_secret_value()
        return raw.encode() if isinstance(raw, str) else raw

    secret = settings.SECRET_KEY
    if not secret:
        raise RuntimeError("Neither DAIV_ENCRYPTION_KEY nor DJANGO_SECRET_KEY is set.")
    return secret.encode() if isinstance(secret, str) else secret


def get_encryption_key() -> bytes:
    """
    Get the Fernet encryption key.

    Uses ``DAIV_ENCRYPTION_KEY`` from ``core.conf`` when set (either a raw
    Fernet key or an arbitrary passphrase), otherwise derives a deterministic
    key from ``DJANGO_SECRET_KEY`` via HKDF.

    Returns:
        A URL-safe base64-encoded Fernet key (44 bytes, encoding 32 raw bytes).
    """
    from core.conf import settings as core_settings

    material = _secret_material()
    if core_settings.ENCRYPTION_KEY is not None:
        try:
            Fernet(material)
            return material
        except ValueError:
            logger.info("DAIV_ENCRYPTION_KEY is not a raw Fernet key; deriving via HKDF.")
    return _derive_key(material)


def _derive_key(source: bytes) -> bytes:
    """Derive a Fernet key from arbitrary bytes using HKDF-SHA256."""
    hkdf = HKDF(algorithm=SHA256(), length=32, salt=_HKDF_SALT, info=b"fernet-key")
    return base64.urlsafe_b64encode(hkdf.derive(source))


def get_fernet() -> Fernet:
    """
    Return a cached :class:`Fernet` instance for reading and writing legacy Fernet tokens.
    """
    global _fernet  # noqa: PLW0603
    if _fernet is None:
        _fernet = Fernet(get_encryption_key())
    return _fernet


def _get_aesgcm() -> AESGCM:
    """
    Return a cached AES-256-GCM cipher keyed by HKDF-SHA384 over the configured secret.
    """
    global _aesgcm  # noqa: PLW0603
    if _aesgcm is None:
        hkdf = HKDF(algorithm=SHA384(), length=32, salt=_HKDF_SALT, info=b"aes256gcm-key")
        _aesgcm = AESGCM(hkdf.derive(_secret_material()))
    return _aesgcm


def encryption_algorithm(ciphertext: str) -> str:
    """
    Return the algorithm a stored value was encrypted with.

    Raises:
        InvalidToken: If the value carries a header DAIV doesn't know.
    """
    header, dot, _body = ciphertext.rpartition(".")
    if not dot:
        return FERNET
    if header == _AES256GCM_HEADER:
        return AES256GCM
    raise InvalidToken


def encrypt_value(plaintext: str) -> str:
    """
    Encrypt a plaintext string with the algorithm ``DAIV_ENCRYPTION_ALGORITHM`` selects.

    Args:
        plaintext: The string to encrypt.

    Returns:
        The ciphertext as a UTF-8 string.
    """
    from core.conf import settings as core_settings

    if core_settings.ENCRYPTION_ALGORITHM == FERNET:
        return get_fernet().encrypt(plaintext.encode()).decode()

    nonce = os.urandom(_NONCE_BYTES)
    sealed = _get_aesgcm().encrypt(nonce, plaintext.encode(), _AES256GCM_HEADER.encode())
    return f"{_AES256GCM_HEADER}.{base64.urlsafe_b64encode(nonce + sealed).decode()}"


def decrypt_value(ciphertext: str) -> str:
    """
    Decrypt a value written by :func:`encrypt_value`, in either format.

    Args:
        ciphertext: The stored ciphertext string.

    Returns:
        The decrypted plaintext string.

    Raises:
        InvalidToken: If the value is invalid, corrupted, tampered with or carries an unknown header.
    """
    if encryption_algorithm(ciphertext) == FERNET:
        return get_fernet().decrypt(ciphertext.encode()).decode()

    try:
        raw = base64.b64decode(ciphertext.rpartition(".")[2], altchars=b"-_", validate=True)
        plaintext = _get_aesgcm().decrypt(raw[:_NONCE_BYTES], raw[_NONCE_BYTES:], _AES256GCM_HEADER.encode())
    except (InvalidTag, ValueError) as err:
        raise InvalidToken from err
    return plaintext.decode()


@lru_cache(maxsize=2)
def _code_key(material: bytes) -> tuple[bytes, str]:
    """
    Return the key of the codes made under ``material``, and that key's public ID.
    """
    key = HKDF(algorithm=SHA384(), length=48, salt=_HKDF_SALT, info=b"keyed-code-key").derive(material)
    key_id = HKDF(algorithm=SHA384(), length=8, salt=_HKDF_SALT, info=b"keyed-code-key-id").derive(material)
    return key, key_id.hex()


def keyed_code(value: str) -> str:
    """
    Return ``<key ID>.<HMAC-SHA-384>`` of a value, which recognizes it without the value being kept.

    Nobody can confirm a guessed value without the configured secret, and another secret gives another key ID.
    """
    key, key_id = _code_key(_secret_material())
    return f"{key_id}.{hmac.digest(key, value.encode(), 'sha384').hex()}"


def is_current_code(code: str) -> bool:
    """
    Return whether :func:`keyed_code` made ``code`` with the secret configured now.
    """
    return code.partition(".")[0] == _code_key(_secret_material())[1]


class DecryptionError(Exception):
    """Raised when an encrypted column cannot be decrypted (key rotation, corruption).

    Distinct from "value not set" — callers that round-trip through encrypted
    fields (read-modify-write) must catch this to avoid overwriting still-valid
    ciphertext with placeholder/empty content.
    """


def mask_secret(value: str, *, visible_prefix: int = 3, visible_suffix: int = 3) -> str:
    """
    Return a masked version of a secret for display purposes.

    Args:
        value: The secret value to mask.
        visible_prefix: Number of characters to show at the start.
        visible_suffix: Number of characters to show at the end.

    Returns:
        A masked string like ``sk-...abc``, or bullet characters for very short values.
    """
    if len(value) <= visible_prefix + visible_suffix + 3:
        return "•" * min(len(value), 8)
    return f"{value[:visible_prefix]}...{value[-visible_suffix:]}"
