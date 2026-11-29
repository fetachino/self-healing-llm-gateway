"""API-key format and parsing contracts."""

from __future__ import annotations

from app.security import KEY_PREFIX_LENGTH, extract_key_prefix, generate_api_key, hash_api_key


def test_generated_keys_round_trip_through_the_prefix_parser() -> None:
    plaintext, prefix, hashed = generate_api_key()
    assert plaintext.startswith("shg_live_")
    assert len(prefix) == KEY_PREFIX_LENGTH
    assert extract_key_prefix(plaintext) == prefix
    assert hashed == hash_api_key(plaintext)
    assert len(hashed) == 64


def test_generated_keys_are_unique() -> None:
    keys = {generate_api_key()[0] for _ in range(20)}
    assert len(keys) == 20


def test_malformed_prefixes_are_rejected() -> None:
    assert extract_key_prefix("not-a-key") is None
    assert extract_key_prefix("shg_live_short_secret") is None
    assert extract_key_prefix("shg_test_7e570001_secret") is None
