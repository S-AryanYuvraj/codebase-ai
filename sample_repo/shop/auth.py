"""Password hashing and session tokens (demo-grade, stdlib only)."""
import hashlib
import secrets


def hash_password(password, salt=None):
    salt = salt or secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode(),
                                 salt.encode(), 100_000)
    return salt, digest.hex()


def verify_password(password, salt, expected_hex):
    _, actual = hash_password(password, salt)
    return secrets.compare_digest(actual, expected_hex)


def new_session_token():
    return secrets.token_urlsafe(32)
