from streams import futures_user_stream
from streams import spot_user_stream
def test_futures_stop_deletes_current_listen_key(monkeypatch):
    calls = []
    futures_user_stream._LISTEN_KEYS[101] = "futu-listen-key"
    monkeypatch.setattr(
        futures_user_stream.requests,
        "delete",
        lambda *args, **kwargs: calls.append((args, kwargs)),
    )
    futures_user_stream.stop_futures_user_stream(101, ("api-key", "secret"))
    assert calls[0][1]["params"] == {"listenKey": "futu-listen-key"}
    assert 101 not in futures_user_stream._LISTEN_KEYS


def test_spot_stop_deletes_current_listen_key(monkeypatch):
    calls = []
    spot_user_stream._LISTEN_KEYS[102] = "spot-listen-key"
    monkeypatch.setattr(
        spot_user_stream.requests,
        "delete",
        lambda *args, **kwargs: calls.append((args, kwargs)),
    )
    spot_user_stream.stop_spot_user_stream(102, ("api-key", "secret"))
    assert calls[0][1]["params"] == {"listenKey": "spot-listen-key"}
    assert 102 not in spot_user_stream._LISTEN_KEYS


def test_shutdown_background_tasks_stops_both_user_streams(monkeypatch):
    import asyncio
    from core.analyze_tasks import shutdown_background_tasks

    stopped = []
    monkeypatch.setattr(futures_user_stream, "stop_all_user_streams", lambda: stopped.append("futures"))
    monkeypatch.setattr(spot_user_stream, "stop_all_user_streams", lambda: stopped.append("spot"))
    asyncio.run(shutdown_background_tasks())
    assert stopped == ["futures", "spot"]

