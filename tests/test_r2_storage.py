import pytest

import r2_storage


def test_r2_is_optional_when_credentials_are_absent(monkeypatch):
    for name in (
        "CLOUDFLARE_R2_BUCKET",
        "CLOUDFLARE_R2_ACCESS_KEY_ID",
        "CLOUDFLARE_R2_SECRET_ACCESS_KEY",
    ):
        monkeypatch.delenv(name, raising=False)
    assert r2_storage.enabled() is False


def test_partial_r2_configuration_fails_closed(monkeypatch):
    monkeypatch.setenv("CLOUDFLARE_R2_BUCKET", "private-media")
    monkeypatch.delenv("CLOUDFLARE_R2_ACCESS_KEY_ID", raising=False)
    monkeypatch.delenv("CLOUDFLARE_R2_SECRET_ACCESS_KEY", raising=False)
    monkeypatch.setenv("CLOUDFLARE_ACCOUNT_ID", "account")
    with pytest.raises(r2_storage.R2ConfigurationError):
        r2_storage.enabled()


def test_r2_keys_cannot_escape_output_root(tmp_path):
    with pytest.raises(ValueError):
        r2_storage._key(tmp_path.parent / "outside.jpg", tmp_path)
