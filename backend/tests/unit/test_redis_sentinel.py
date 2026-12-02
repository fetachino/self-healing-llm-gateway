"""Redis Sentinel discovery configuration tests."""

from __future__ import annotations

from types import SimpleNamespace

from app import redis_state


class FakeClient:
    def register_script(self, _script: str):
        return object()


class FakeSentinel:
    def __init__(self, hosts, **kwargs) -> None:
        self.hosts = hosts
        self.kwargs = kwargs

    def master_for(self, master, **kwargs):
        self.master = master
        self.master_kwargs = kwargs
        return FakeClient()


def test_sentinel_hosts_are_parsed_and_used(monkeypatch) -> None:
    captured: dict = {}

    class RecordingSentinel(FakeSentinel):
        def __init__(self, hosts, **kwargs) -> None:
            super().__init__(hosts, **kwargs)
            captured["sentinel"] = self

    monkeypatch.setattr(redis_state, "Sentinel", RecordingSentinel)
    monkeypatch.setattr(
        redis_state,
        "get_settings",
        lambda: SimpleNamespace(
            redis_url="redis://:secret@redis:6379/3",
            redis_sentinel_hosts="sentinel-a:26379, sentinel-b:26380",
            redis_sentinel_master="shg-master",
            redis_sentinel_password="sentinel-secret",
            redis_sentinel_socket_timeout_seconds=1.5,
            redis_ssl_ca_cert="",
            redis_ssl_client_cert="",
            redis_ssl_client_key="",
        ),
    )
    store = redis_state.StateStore.from_settings()
    sentinel = captured["sentinel"]
    assert store.client.__class__ is FakeClient
    assert sentinel.hosts == [("sentinel-a", 26379), ("sentinel-b", 26380)]
    assert sentinel.master == "shg-master"
    assert sentinel.master_kwargs["db"] == 3
    assert sentinel.master_kwargs["password"] == "secret"
    assert sentinel.kwargs["sentinel_kwargs"] == {"password": "sentinel-secret"}
    assert sentinel.kwargs["socket_timeout"] == 1.5


def test_empty_sentinel_hosts_uses_redis_url(monkeypatch) -> None:
    called: dict = {}

    def fake_from_url(url: str, **kwargs):
        called["url"] = url
        called["kwargs"] = kwargs
        return FakeClient()

    monkeypatch.setattr(redis_state.redis, "from_url", fake_from_url)
    monkeypatch.setattr(
        redis_state,
        "get_settings",
        lambda: SimpleNamespace(
            redis_url="redis://redis:6379/0",
            redis_sentinel_hosts="",
            redis_sentinel_master="shg-master",
            redis_sentinel_password="",
            redis_sentinel_socket_timeout_seconds=1.0,
            redis_ssl_ca_cert="",
            redis_ssl_client_cert="",
            redis_ssl_client_key="",
        ),
    )
    redis_state.StateStore.from_settings()
    assert called["url"] == "redis://redis:6379/0"


def test_sentinel_tls_is_enabled_with_verifying_client_certificate(monkeypatch, tmp_path) -> None:
    captured: dict = {}
    ca = tmp_path / "ca.crt"
    cert = tmp_path / "client.crt"
    key = tmp_path / "client.key"
    for path in (ca, cert, key):
        path.write_text("test")

    class RecordingSentinel(FakeSentinel):
        def __init__(self, hosts, **kwargs) -> None:
            super().__init__(hosts, **kwargs)
            captured["sentinel"] = self

    monkeypatch.setattr(redis_state, "Sentinel", RecordingSentinel)
    monkeypatch.setattr(
        redis_state,
        "get_settings",
        lambda: SimpleNamespace(
            redis_url="redis://:secret@redis:6379/0",
            redis_sentinel_hosts="a:26379,b:26379,c:26379",
            redis_sentinel_master="shg-master",
            redis_sentinel_password="sentinel-secret",
            redis_sentinel_socket_timeout_seconds=1.0,
            redis_ssl_ca_cert=str(ca),
            redis_ssl_client_cert=str(cert),
            redis_ssl_client_key=str(key),
        ),
    )
    store = redis_state.StateStore.from_settings()
    assert store.client.__class__ is FakeClient
    sentinel = captured["sentinel"]
    assert sentinel.kwargs["ssl"] is True
    assert sentinel.kwargs["ssl_ca_certs"] == str(ca)
    assert sentinel.kwargs["ssl_certfile"] == str(cert)
    assert sentinel.kwargs["ssl_keyfile"] == str(key)
    assert sentinel.kwargs["ssl_cert_reqs"] == "required"
    assert sentinel.kwargs["ssl_check_hostname"] is True
    assert sentinel.kwargs["sentinel_kwargs"]["ssl"] is True
