"""INF-05: validation for the optional SETUP_TOKEN bootstrap secret."""

import pytest
from pydantic import ValidationError

from app.config import Settings

_VALID_JWT = "jwt-secret-key-at-least-32-characters-long-000"
_VALID_TOKEN = "a" * 32


def _settings(**overrides) -> Settings:
    base = {"_env_file": None, "jwt_secret_key": _VALID_JWT}
    base.update(overrides)
    return Settings(**base)


def test_defaults_to_unset() -> None:
    assert _settings().setup_token == ""


@pytest.mark.parametrize("length", [32, 256])
def test_supported_token_length_accepted(length: int) -> None:
    token = "!~" * (length // 2)
    assert _settings(setup_token=token).setup_token == token


def test_too_long_rejected() -> None:
    with pytest.raises(ValidationError, match="SETUP_TOKEN must be at most 256 characters"):
        _settings(setup_token="a" * 257)


def test_too_short_rejected() -> None:
    with pytest.raises(ValidationError, match="SETUP_TOKEN must be at least 32 characters"):
        _settings(setup_token="a" * 31)


@pytest.mark.parametrize(
    "token",
    [f" {_VALID_TOKEN}", f"{_VALID_TOKEN}\n", f"{_VALID_TOKEN} x", "\U00010000" * 129, f"{_VALID_TOKEN}\x7f"],
    ids=["leading-space", "trailing-newline", "internal-space", "non-ascii", "delete"],
)
def test_non_printable_or_non_ascii_token_rejected(token: str) -> None:
    with pytest.raises(ValidationError, match="SETUP_TOKEN must contain only printable ASCII characters") as exc:
        _settings(setup_token=token)
    assert token not in exc.value.errors()[0]["msg"]
