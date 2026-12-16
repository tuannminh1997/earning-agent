"""The spot fill watcher must never cancel an entry that has not filled yet.

A GTC LIMIT entry stays NEW until the price comes back; the old watcher ran
cancel_spot_entry_remainder BEFORE the executed<=0 check, so it killed a fresh
entry on the very first poll. These tests pin the ordering: unfilled → wait,
partially filled → cancel the remainder, filled → attach OCO.
"""

import asyncio

from core import analyze
from execution import executor as binance_executor


class _Clock:
    """core.analyze.time stand-in: every read jumps forward so the loop ends fast."""

    def __init__(self, step=400.0):
        self.now = 1000.0
        self.step = step

    def time(self):
        self.now += self.step
        return self.now


def _watch(monkeypatch, state, *, oco_calls=None, cancel_result=None):
    polls = []
    cancels = []

    def fake_state(base, keys, symbol, client_order_id):
        polls.append(client_order_id)
        return dict(state)

    def fake_cancel(keys, symbol, order_id):
        cancels.append(order_id)
        if cancel_result is None:
            raise AssertionError("cancel_spot_entry_remainder must not run")
        return dict(cancel_result)

    monkeypatch.setattr(analyze, "time", _Clock())
    monkeypatch.setattr(analyze, "_plan_is_bot_managed", lambda *a, **k: True)
    monkeypatch.setenv("SPOT_OCO_DELAY_SECONDS", "1")
    monkeypatch.setattr(binance_executor, "spot_order_state", fake_state)
    monkeypatch.setattr(binance_executor, "cancel_spot_entry_remainder", fake_cancel)

    def fake_oco(*args, **kwargs):
        if oco_calls is None:
            raise AssertionError("attach_spot_oco must not run")
        oco_calls.append((args, kwargs))
        return {"oco_list_id": 11, "tp2_oco_list_id": None}

    monkeypatch.setattr(binance_executor, "attach_spot_oco", fake_oco)

    asyncio.run(analyze._watch_spot_fill_and_protect(
        user_id=77, symbol="ETHUSDT", plan_id="spot-watch-1",
        client_order_id="spot-watch-1-e", sl=99.0, tp1=101.0, tp2=None,
        tp1_share=0.8, prediction_id=None, keys=("k", "s"),
    ))
    return polls, cancels


def test_new_entry_with_no_fill_is_waited_on_never_canceled(monkeypatch):
    polls, cancels = _watch(
        monkeypatch, {"status": "NEW", "executed": "0", "order_id": 555})
    assert polls, "the watcher must poll the order at least once"
    assert cancels == [], "an unfilled GTC entry must stay on the book"


def test_partially_filled_entry_cancels_the_remainder(monkeypatch):
    oco_calls = []
    polls, cancels = _watch(
        monkeypatch,
        {"status": "PARTIALLY_FILLED", "executed": "0.004", "order_id": 555},
        oco_calls=oco_calls,
        cancel_result={"confirmed": True, "status": "CANCELED",
                       "executed": "0.004"},
    )
    assert polls and cancels == [555]
    assert len(oco_calls) == 1, "the filled part must be protected with an OCO"


def test_filled_entry_attaches_oco_without_cancel(monkeypatch):
    oco_calls = []
    polls, cancels = _watch(
        monkeypatch,
        {"status": "FILLED", "executed": "0.01", "order_id": 555,
         "sellable_qty": "0.01"},
        oco_calls=oco_calls,
    )
    assert polls and cancels == []
    assert len(oco_calls) == 1
