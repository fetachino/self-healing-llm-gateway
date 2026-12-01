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
        ),
    )
    redis_state.StateStore.from_settings()
    assert called["url"] == "redis://redis:6379/0"
