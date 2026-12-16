"""Test: key_store (Fernet), binance_executor (order parameters), auto scan session (plan_id/log/off)."""
import os
import sqlite3
import tempfile

from cryptography.fernet import Fernet
import pytest

from execution import executor as binance_executor
from credentials import key_store
from core import analyze

_TMP = tempfile.mkdtemp()
_DB = os.path.join(_TMP, "exec_test.db")


def test_validate_api_credentials_checks_each_market_without_orders(monkeypatch):
    calls = []

    def fake_signed(base, api_key, secret, method, path, params):
        calls.append((base, method, path, params))
        if path == "/sapi/v1/account/apiRestrictions":
            return {"enableSpotAndMarginTrading": True, "enableFutures": True}
        return {"canTrade": True}

    monkeypatch.setattr(binance_executor, "signed_request", fake_signed)
    result = binance_executor.validate_api_credentials(
        ("api", "secret"), ("futures", "spot")
    )

    assert result["futures"]["ok"] is True
    assert result["spot"]["ok"] is True
    assert [call[2] for call in calls] == [
        "/sapi/v1/account/apiRestrictions",
        "/fapi/v2/account",
        "/api/v3/account",
    ]
    assert all(call[1] == "GET" and call[3] == {} for call in calls)


def test_api_key_permission_flags_gate_each_market(monkeypatch):
    """A read-only key still returns canTrade=true; the key toggles must decide."""

    def fake_signed(base, api_key, secret, method, path, params):
        if path == "/sapi/v1/account/apiRestrictions":
            return {"enableSpotAndMarginTrading": True, "enableFutures": False}
        return {"canTrade": True}

    monkeypatch.setattr(binance_executor, "signed_request", fake_signed)
    result = binance_executor.validate_api_credentials(
        ("api", "secret"), ("futures", "spot")
    )

    assert result["futures"] == {
        "ok": False,
        "key_valid": True,
        "error": "API key chưa bật quyền giao dịch Futures",
    }
    assert result["spot"]["ok"] is True
    assert result["spot"]["key_valid"] is True


def test_unreadable_api_restrictions_fall_back_to_account_can_trade(monkeypatch):
    def fake_signed(base, api_key, secret, method, path, params):
        if path == "/sapi/v1/account/apiRestrictions":
            raise binance_executor.ExecutorError(-2015, "restricted")
        return {"canTrade": True}

    monkeypatch.setattr(binance_executor, "signed_request", fake_signed)
    result = binance_executor.validate_api_credentials(
        ("api", "secret"), ("futures", "spot")
    )

    assert result["futures"]["ok"] is True
    assert result["spot"]["ok"] is True


def test_safe_log_encoding_fallback_does_not_raise(monkeypatch, capsys):
    def fail_unicode_print(value, flush=False):
        if "✅" in value:
            raise UnicodeEncodeError("cp1252", value, 0, 1, "test")
        return None

    monkeypatch.setattr("builtins.print", fail_unicode_print)
    binance_executor._safe_log("✅ lỗi tiếng Việt")


def test_validate_api_credentials_reports_permission_failure_without_leaking_secret(monkeypatch):
    def fake_signed(base, api_key, secret, method, path, params):
        if path == "/sapi/v1/account/apiRestrictions":
            return {"enableSpotAndMarginTrading": True, "enableFutures": True}
        if path == "/fapi/v2/account":
            return {"canTrade": False}
        raise binance_executor.ExecutorError(-2015, "sensitive response")

    monkeypatch.setattr(binance_executor, "signed_request", fake_signed)
    result = binance_executor.validate_api_credentials(
        ("api", "secret"), ("futures", "spot")
    )

    assert result["futures"] == {
        "ok": False,
        "key_valid": True,
        "error": "API key hợp lệ nhưng tài khoản chưa được phép giao dịch",
    }
    assert result["spot"]["ok"] is False
    assert "key_valid" not in result["spot"]
    assert "sensitive" not in result["spot"]["error"]


def test_binance_symbol_catalog_only_accepts_trading_usdt_pairs(monkeypatch):
    class _Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {"symbols": [
                {"symbol": "ETHUSDT", "status": "TRADING", "quoteAsset": "USDT"},
                {"symbol": "BTCUSDC", "status": "TRADING", "quoteAsset": "USDC"},
                {"symbol": "XRPUSDT", "status": "BREAK", "quoteAsset": "USDT"},
            ]}

    monkeypatch.setattr(analyze.requests, "get", lambda *args, **kwargs: _Response())
    analyze._BINANCE_SYMBOLS_CACHE.clear()
    try:
        assert analyze.get_binance_symbols("futures", refresh=True) == frozenset({"ETHUSDT"})
        assert analyze.check_binance_symbol("eth", "futures") == (True, "ETHUSDT")
        assert analyze.check_binance_symbol("btc", "futures")[0] is False
    finally:
        analyze._BINANCE_SYMBOLS_CACHE.clear()


# ─── key_store ───────────────────────────────────────────────────────────────

def test_key_store_roundtrip_and_fail_closed(monkeypatch):
    monkeypatch.setattr(key_store, "DB_PATH", _DB)
    # No env key yet → fail-closed, write nothing.
    monkeypatch.delenv("DATA_ENCRYPTION_KEY", raising=False)
    monkeypatch.delenv("DATA_ENCRYPTION_KEY_FILE", raising=False)
    try:
        key_store.save_api_keys(1, "k" * 30, "s" * 30)
        assert False, "phải raise khi thiếu DATA_ENCRYPTION_KEY"
    except key_store.KeyError_:
        pass

    monkeypatch.setenv("DATA_ENCRYPTION_KEY", Fernet.generate_key().decode())
    # 1 key SHARED by futures and spot → only 1 row per user, no per-market split.
    key_store.save_api_keys(1, "APIKEY" + "x" * 30, "SECRET" + "y" * 30)
    assert key_store.has_api_keys(1) is True
    assert key_store.has_api_keys(999) is False, "key của user này không được thấy key user khác"
    api, secret = key_store.get_api_keys(1)
    assert api.startswith("APIKEY") and secret.startswith("SECRET")

    # The DB must hold a Fernet token (not the raw key).
    conn = sqlite3.connect(_DB)
    stored = conn.execute("SELECT api_key_enc FROM user_api_keys").fetchone()[0]
    cols = [row[1] for row in conn.execute('PRAGMA table_info("user_api_keys")')]
    conn.close()
    assert not stored.startswith("APIKEY")
    assert "market" not in cols, "bảng phải chuyển sang schema 1 key/user (không còn cột market)"

    # Wrong key → cannot decrypt → raise (fail-closed).
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", Fernet.generate_key().decode())
    try:
        key_store.get_api_keys(1)
        assert False, "phải raise khi khóa đổi"
    except key_store.KeyError_:
        pass


def test_key_store_uses_external_key_file_and_rejects_world_readable(tmp_path, monkeypatch):
    db = str(tmp_path / "keys.db")
    key_file = tmp_path / "data_encryption_key"
    key_file.write_text(Fernet.generate_key().decode() + "\n", encoding="ascii")
    monkeypatch.setattr(key_store, "DB_PATH", db)
    monkeypatch.delenv("DATA_ENCRYPTION_KEY", raising=False)
    monkeypatch.setenv("DATA_ENCRYPTION_KEY_FILE", str(key_file))
    key_store.save_api_keys(42, "APIKEY" + "x" * 30, "SECRET" + "y" * 30)
    assert key_store.get_api_keys(42) == ("APIKEY" + "x" * 30, "SECRET" + "y" * 30)
    if os.name == "posix":
        key_file.chmod(0o644)
        with pytest.raises(key_store.KeyError_):
            key_store.get_api_keys(42)


def test_delete_api_keys(monkeypatch):
    monkeypatch.setattr(key_store, "DB_PATH", _DB)
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", Fernet.generate_key().decode())
    key_store.save_api_keys(9, "APIKEY" + "x" * 30, "SECRET" + "y" * 30)
    assert key_store.has_api_keys(9)
    assert key_store.delete_api_keys(9) is True
    assert not key_store.has_api_keys(9)
    # Removing a second time → nothing left, returns False.
    assert key_store.delete_api_keys(9) is False


def test_key_store_rejects_short_key(monkeypatch):
    monkeypatch.setattr(key_store, "DB_PATH", _DB)
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", Fernet.generate_key().decode())
    try:
        key_store.save_api_keys(2, "short", "short")
        assert False, "key quá ngắn phải bị từ chối"
    except key_store.KeyError_:
        pass


def test_legacy_per_market_key_is_migrated_to_shared(monkeypatch, tmp_path):
    """The old DB stored keys per (user_id, market) → the migration must merge to 1 key/user,
    keeping the NEWEST row of each user (without losing the key the user entered)."""
    legacy = str(tmp_path / "legacy_keys.db")
    monkeypatch.setattr(key_store, "DB_PATH", legacy)
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", Fernet.generate_key().decode())

    conn = sqlite3.connect(legacy)
    conn.execute("""
        CREATE TABLE user_api_keys (
            user_id INTEGER NOT NULL, market TEXT NOT NULL,
            api_key_enc TEXT NOT NULL, secret_enc TEXT NOT NULL,
            updated_at TEXT NOT NULL, PRIMARY KEY(user_id, market)
        )
    """)
    f = Fernet(os.environ["DATA_ENCRYPTION_KEY"].encode())
    enc = lambda s: f.encrypt(s.encode()).decode()
    conn.executemany(
        "INSERT INTO user_api_keys VALUES (?,?,?,?,?)",
        [
            (1, "futures", enc("OLD_FUTU_KEY_xxxxxxxxxxxxxxxxxxxx"),
             enc("OLD_FUTU_SEC_yyyyyyyyyyyyyyyyyyyyy"), "2026-01-01T00:00:00+00:00"),
            (1, "spot", enc("NEW_SPOT_KEY_xxxxxxxxxxxxxxxxxxxx"),
             enc("NEW_SPOT_SEC_yyyyyyyyyyyyyyyyyyyyy"), "2026-06-01T00:00:00+00:00"),
            (2, "futures", enc("USER2_KEY_xxxxxxxxxxxxxxxxxxxxxx"),
             enc("USER2_SEC_yyyyyyyyyyyyyyyyyyyyy"), "2026-03-01T00:00:00+00:00"),
        ],
    )
    conn.commit()
    conn.close()

    key_store.init_key_db()   # trigger migration

    conn = sqlite3.connect(legacy)
    cols = [row[1] for row in conn.execute('PRAGMA table_info("user_api_keys")')]
    rows = conn.execute("SELECT user_id, api_key_enc FROM user_api_keys ORDER BY user_id").fetchall()
    conn.close()

    assert "market" not in cols, "phải đổi sang schema 1 key/user"
    assert [r[0] for r in rows] == [1, 2], "mỗi user giữ đúng 1 dòng"
    api1, _ = key_store.get_api_keys(1)
    assert api1 == "NEW_SPOT_KEY_xxxxxxxxxxxxxxxxxxxx", "giữ dòng MỚI NHẤT của user 1"
    api2, _ = key_store.get_api_keys(2)
    assert api2 == "USER2_KEY_xxxxxxxxxxxxxxxxxxxxxx", "key user 2 giữ nguyên"


# ─── binance_executor ────────────────────────────────────────────────────────

def _recorder(hedge: bool, fail_first_duplicate: bool = False):
    """Record the parameters of each call; return a valid fake response."""
    calls = []
    state = {"order_calls": 0}

    def fake(base, api_key, secret, method, path, params):
        calls.append((path, dict(params)))
        if path.endswith("positionSide/dual"):
            return {"dualSidePosition": hedge}
        if path.endswith("/fapi/v1/leverage"):
            return {"leverage": params.get("leverage"), "symbol": params.get("symbol")}
        if path.endswith("/fapi/v1/algoOrder"):
            return {"algoId": 1000 + len(calls)}
        if path.endswith("/fapi/v1/order") and method == "POST":
            state["order_calls"] += 1
            if fail_first_duplicate and state["order_calls"] == 1:
                raise binance_executor.ExecutorError(-2010, "Duplicate order sent.")
            return {"orderId": 555}
        return {}

    return calls, fake


def test_futures_params_hedge_mode(monkeypatch):
    monkeypatch.setattr(
        binance_executor, "_market_filters",
        lambda *a, **k: {"tick": 0.01, "step": 0.001, "min_notional": 5},
    )
    calls, fake = _recorder(hedge=True)
    monkeypatch.setattr(binance_executor, "signed_request", fake)

    result = binance_executor.place_futures_plan(
        "ETHUSDT", "LONG", 2700.0, 2750.0, 2680.0, 0.01, 20,
        ("k", "s"), "futu-eth-1", defer_protection=False,
    )
    paths = [p for p, _ in calls]
    order_params = next(p for path, p in calls if path.endswith("/fapi/v1/order") and p.get("newClientOrderId"))
    tp_params = next(p for path, p in calls if path.endswith("/fapi/v1/algoOrder") and p.get("type") == "TAKE_PROFIT_MARKET")
    sl_params = next(p for path, p in calls if path.endswith("/fapi/v1/algoOrder") and p.get("type") == "STOP_MARKET")

    assert any(p.endswith("/fapi/v1/leverage") for p in paths), "phải set đòn bẩy"
    assert order_params["newClientOrderId"] == "futu-eth-1-e"
    assert order_params["positionSide"] == "LONG"
    assert order_params["type"] == "LIMIT"
    # Hedge: do NOT pass reduceOnly, exit on the same side as LONG (side SELL + positionSide LONG).
    assert "reduceOnly" not in tp_params and "reduceOnly" not in sl_params
    assert tp_params["clientAlgoId"] == "futu-eth-1-tp"
    assert sl_params["clientAlgoId"] == "futu-eth-1-sl"
    assert tp_params["triggerPrice"] == "2750"
    assert sl_params["triggerPrice"] == "2680"
    assert tp_params["algoType"] == "CONDITIONAL"
    assert tp_params["positionSide"] == "LONG" and tp_params["side"] == "SELL"
    assert result["plan_id"] == "futu-eth-1"
    assert result["entry_order_id"] == 555
    assert isinstance(result["tp_algo_id"], int)


def test_futures_params_one_way_mode(monkeypatch):
    monkeypatch.setattr(
        binance_executor, "_market_filters",
        lambda *a, **k: {"tick": 0.01, "step": 0.001, "min_notional": 5},
    )
    calls, fake = _recorder(hedge=False)
    monkeypatch.setattr(binance_executor, "signed_request", fake)

    binance_executor.place_futures_plan(
        "ETHUSDT", "SHORT", 2700.0, 2650.0, 2760.0, 0.01, 20,
        ("k", "s"), "futu-eth-1", defer_protection=False,
    )
    order_params = next(p for path, p in calls if path.endswith("/fapi/v1/order") and p.get("newClientOrderId"))
    tp_params = next(p for path, p in calls if path.endswith("/fapi/v1/algoOrder") and p.get("type") == "TAKE_PROFIT_MARKET")
    assert order_params["positionSide"] == "BOTH"
    assert tp_params["reduceOnly"] == "true"
    assert tp_params["positionSide"] == "BOTH"


def test_futures_default_defers_all_protection_until_entry_fill(monkeypatch):
    monkeypatch.setattr(
        binance_executor, "_market_filters",
        lambda *a, **k: {"tick": 0.01, "step": 0.001, "min_notional": 5},
    )
    calls, fake = _recorder(hedge=False)
    monkeypatch.setattr(binance_executor, "signed_request", fake)

    result = binance_executor.place_futures_plan(
        "ETHUSDT", "LONG", 2700.0, 2750.0, 2680.0, 0.009, 20,
        ("k", "s"), "futu-eth-deferred", tp2=2800.0,
    )

    assert result["protection_pending"] is True
    assert result["entry_status"] == "NEW"
    assert result["executed"] == 0
    assert result["tp_algo_id"] is None
    assert not [p for path, p in calls if path.endswith("/fapi/v1/algoOrder")]


def test_futures_protection_filled_entry_creates_tp1_tp2_and_split_sl_legs(monkeypatch):
    monkeypatch.setattr(
        binance_executor, "_market_filters",
        lambda *a, **k: {"tick": 0.01, "step": 0.001, "min_notional": 5},
    )
    calls, fake = _recorder(hedge=False)
    monkeypatch.setattr(binance_executor, "signed_request", fake)

    result = binance_executor.place_futures_protection(
        "ETHUSDT", "SHORT", 2376.18, 2442.15, 0.009,
        ("k", "s"), "futu-filled", tp2=2333.18, tp1_share=0.8,
    )

    algos = [p for path, p in calls if path.endswith("/fapi/v1/algoOrder")]
    assert [p["clientAlgoId"] for p in algos] == [
        "futu-filled-tp", "futu-filled-tp2", "futu-filled-sl", "futu-filled-sl2"
    ]
    assert [float(p["quantity"]) for p in algos] == [0.007, 0.002, 0.007, 0.002]
    assert all(p["reduceOnly"] == "true" for p in algos)
    assert algos[2]["triggerPrice"] == "2442.15"
    assert algos[3]["triggerPrice"] == "2442.15"
    assert result["tp_algo_id"] and result["tp2_algo_id"]
    assert result["sl_algo_id"] and result["sl2_algo_id"]


def test_futures_protection_without_tp2_creates_full_qty_tp_and_sl(monkeypatch):
    monkeypatch.setattr(
        binance_executor, "_market_filters",
        lambda *a, **k: {"tick": 0.01, "step": 0.001, "min_notional": 5},
    )
    calls, fake = _recorder(hedge=False)
    monkeypatch.setattr(binance_executor, "signed_request", fake)

    result = binance_executor.place_futures_protection(
        "ETHUSDT", "LONG", 2750.0, 2680.0, 0.009,
        ("k", "s"), "futu-single",
    )
    algos = [p for path, p in calls if path.endswith("/fapi/v1/algoOrder")]
    assert [p["clientAlgoId"] for p in algos] == ["futu-single-tp", "futu-single-sl"]
    assert [float(p["quantity"]) for p in algos] == [0.009, 0.009]
    assert result["tp2_algo_id"] is None and result["sl2_algo_id"] is None


def test_futures_protection_failure_removes_every_partial_leg(monkeypatch):
    monkeypatch.setattr(
        binance_executor, "_market_filters",
        lambda *a, **k: {"tick": 0.01, "step": 0.001, "min_notional": 5},
    )
    calls = []
    posted = {"n": 0}

    def fake(base, api_key, secret, method, path, params):
        calls.append((method, path, dict(params)))
        if path.endswith("positionSide/dual"):
            return {"dualSidePosition": False}
        if path.endswith("/fapi/v1/algoOrder") and method == "POST":
            posted["n"] += 1
            if posted["n"] == 3:
                raise binance_executor.ExecutorError(-2021, "invalid trigger")
            return {"algoId": 700 + posted["n"]}
        if path.endswith("/fapi/v1/algoOrder") and method == "DELETE":
            return {}
        return {}

    monkeypatch.setattr(binance_executor, "signed_request", fake)
    with pytest.raises(binance_executor.ExecutorError, match="invalid trigger"):
        binance_executor.place_futures_protection(
            "ETHUSDT", "LONG", 2750.0, 2680.0, 0.009,
            ("k", "s"), "futu-clean", tp2=2800.0, tp1_share=0.8,
        )

    deleted = [p["algoId"] for m, path, p in calls
               if m == "DELETE" and path.endswith("/fapi/v1/algoOrder")]
    assert deleted == [701, 702]


def test_futures_protection_duplicate_client_algo_id_reuses_existing_order(monkeypatch):
    """A stale open-order read must not turn an accepted duplicate into emergency close."""
    monkeypatch.setattr(
        binance_executor, "_market_filters",
        lambda *a, **k: {"tick": 0.01, "step": 0.001, "min_notional": 5},
    )
    calls = []
    open_rows = []
    post_count = {"n": 0}

    def fake(base, api_key, secret, method, path, params):
        calls.append((method, path, dict(params)))
        if path.endswith("positionSide/dual"):
            return {"dualSidePosition": False}
        if method == "GET" and path.endswith("/fapi/v1/openAlgoOrders"):
            return list(open_rows)
        if method == "POST" and path.endswith("/fapi/v1/algoOrder"):
            post_count["n"] += 1
            coid = params["clientAlgoId"]
            if post_count["n"] == 1:
                open_rows.append({"clientAlgoId": coid, "algoId": 9001,
                                  "algoStatus": "NEW"})
                raise binance_executor.ExecutorError(-4116, "ClientOrderId is duplicated.")
            return {"algoId": 9000 + post_count["n"]}
        if method == "DELETE" and path.endswith("/fapi/v1/algoOrder"):
            return {}
        return {}

    monkeypatch.setattr(binance_executor, "signed_request", fake)
    result = binance_executor.place_futures_protection(
        "ETHUSDT", "LONG", 2372.46, 2331.78, 0.084,
        ("k", "s"), "futu-duplicate", tp2=2389.47, tp1_share=0.8,
    )
    assert result["tp_algo_id"] == 9001
    assert result["tp2_algo_id"] and result["sl_algo_id"]
    assert result["sl2_algo_id"]
    assert not [x for x in calls if x[0] == "DELETE" and x[1].endswith("/fapi/v1/algoOrder")]


def test_emergency_close_uses_confirmed_qty_and_reduce_only(monkeypatch):
    monkeypatch.setattr(
        binance_executor, "_market_filters",
        lambda *a, **k: {"tick": 0.01, "step": 0.001, "min_notional": 5},
    )
    calls, fake = _recorder(hedge=False)
    monkeypatch.setattr(binance_executor, "signed_request", fake)

    binance_executor.emergency_close_futures_quantity(
        "ETHUSDT", "SHORT", 0.0098, ("k", "s"),
    )
    close = next(p for path, p in calls if path.endswith("/fapi/v1/order") and
                 p.get("type") == "MARKET")
    assert close["side"] == "BUY"
    assert close["quantity"] == "0.009"
    assert close["positionSide"] == "BOTH"
    assert close["reduceOnly"] == "true"


def test_short_stop_trigger_rounds_up_not_toward_entry(monkeypatch):
    """A SHORT SL above the Entry must not be floored down, which would shrink the distance."""
    monkeypatch.setattr(
        binance_executor, "_market_filters",
        lambda *a, **k: {"tick": 0.01, "step": 0.001, "min_notional": 5},
    )
    calls, fake = _recorder(hedge=False)
    monkeypatch.setattr(binance_executor, "signed_request", fake)

    binance_executor.place_futures_plan(
        "ETHUSDT", "SHORT", 2700.0, 2650.0, 2760.003, 0.01, 20,
        ("k", "s"), "futu-eth-rounding", defer_protection=False,
    )
    sl_params = next(
        p for path, p in calls
        if path.endswith("/fapi/v1/algoOrder") and p.get("type") == "STOP_MARKET"
    )
    assert sl_params["triggerPrice"] == "2760.01"


def test_futures_duplicate_client_order_id_bumps_plan(monkeypatch):
    monkeypatch.setattr(
        binance_executor, "_market_filters",
        lambda *a, **k: {"tick": 0.01, "step": 0.001, "min_notional": 5},
    )
    calls, fake = _recorder(hedge=False, fail_first_duplicate=True)
    monkeypatch.setattr(binance_executor, "signed_request", fake)

    result = binance_executor.place_futures_plan(
        "ETHUSDT", "LONG", 2700.0, 2750.0, 2680.0, 0.01, 20,
        ("k", "s"), "futu-eth-1", defer_protection=False,
    )
    # First attempt hits a duplicate clientOrderId → bump the counter automatically, TP/SL follow the new plan_id.
    assert result["plan_id"] == "futu-eth-2"
    order_params = [p for path, p in calls if path.endswith("/fapi/v1/order") and p.get("newClientOrderId")]
    assert [p["newClientOrderId"] for p in order_params] == ["futu-eth-1-e", "futu-eth-2-e"]
    tp_params = next(p for path, p in calls if path.endswith("/fapi/v1/algoOrder") and p.get("type") == "TAKE_PROFIT_MARKET")
    assert tp_params["clientAlgoId"] == "futu-eth-2-tp"


def test_plan_id_bump_helper():
    assert binance_executor._bump_plan_id("futu-eth-1") == "futu-eth-2"
    assert binance_executor._bump_plan_id("spot-btc-12") == "spot-btc-13"


def test_cancel_pending_futures_keeps_filled_cancels_open(monkeypatch):
    """Autoscan off: entry OPEN → cancel entry + TP/SL; entry FILLED → touch nothing;
    entry gone (-2011) → cancel the orphaned TP/SL."""
    calls = []

    def fake(base, api_key, secret, method, path, params):
        calls.append((method, path, dict(params)))
        oid = params.get("orderId")
        if method == "GET" and path.endswith("/fapi/v1/order"):
            if oid == 1:      # still open
                return {"status": "NEW", "executedQty": "0"}
            if oid == 2:      # already filled
                return {"status": "FILLED", "executedQty": "0.01"}
            raise binance_executor.ExecutorError(-2011, "Order does not exist.")
        return {"status": "CANCELED"}

    monkeypatch.setattr(binance_executor, "signed_request", fake)
    rows = [
        {"user_id": 7, "mode": "futures", "symbol": "ETHUSDT",
         "entry_order_id": 1, "tp_algo_id": 11, "sl_algo_id": 12},
        {"user_id": 7, "mode": "futures", "symbol": "ETHUSDT",
         "entry_order_id": 2, "tp_algo_id": 21, "sl_algo_id": 22},
        {"user_id": 7, "mode": "futures", "symbol": "ETHUSDT",
         "entry_order_id": 3, "tp_algo_id": 31, "sl_algo_id": 32},
    ]
    cancelled = binance_executor.cancel_pending_plan_orders(("k", "s"), "futures", rows)

    del_orders = [p["orderId"] for m, path, p in calls
                  if m == "DELETE" and path.endswith("/fapi/v1/order")]
    del_algos = [p["algoId"] for m, path, p in calls
                  if m == "DELETE" and path.endswith("/fapi/v1/algoOrder")]
    assert sorted(del_algos) == [11, 12, 31, 32]   # skip every algo of the filled entry (21,22)
    assert len(cancelled) == 5               # entry1 + algo11/12 + orphan algos 31/32
    assert {c["kind"] for c in cancelled} == {"entry", "algo"}


def test_cancel_pending_futures_rechecks_before_killing_algos(monkeypatch):
    """Entry is OPEN but fills midway after the attempt was cancelled → KEEP TP/SL (no naked position)."""
    calls = []
    state = {"gets": 0}

    def fake(base, api_key, secret, method, path, params):
        calls.append((method, path, dict(params)))
        if method == "GET" and path.endswith("/fapi/v1/order"):
            state["gets"] += 1
            if state["gets"] == 1:
                return {"status": "NEW", "executedQty": "0"}   # attempt 1: still open
            return {"status": "FILLED", "executedQty": "0.01"}  # re-check: filled in between
        return {"status": "CANCELED"}

    monkeypatch.setattr(binance_executor, "signed_request", fake)
    rows = [{"user_id": 7, "mode": "futures", "symbol": "ETHUSDT",
             "entry_order_id": 5, "tp_algo_id": 51, "sl_algo_id": 52}]
    binance_executor.cancel_pending_plan_orders(("k", "s"), "futures", rows)
    del_algos = [p["algoId"] for m, path, p in calls if m == "DELETE" and "algoOrder" in path]
    assert del_algos == [], "entry vừa khớp lén thì TP/SL phải được GIỮ"


def test_cancel_pending_spot(monkeypatch):
    calls = []

    def fake(base, api_key, secret, method, path, params):
        calls.append((method, path, dict(params)))
        if method == "GET" and path.endswith("/api/v3/order"):
            if params.get("orderId") == 9:
                return {"status": "NEW", "executedQty": "0"}
            return {"status": "FILLED", "executedQty": "1"}
        return {"status": "CANCELED"}

    monkeypatch.setattr(binance_executor, "signed_request", fake)
    rows = [
        {"user_id": 7, "mode": "spot", "symbol": "ETHUSDT",
         "entry_order_id": 9, "tp_algo_id": None, "sl_algo_id": None},
        {"user_id": 7, "mode": "spot", "symbol": "ETHUSDT",
         "entry_order_id": 10, "tp_algo_id": 777, "sl_algo_id": None},
    ]
    binance_executor.cancel_pending_plan_orders(("k", "s"), "spot", rows)
    del_entries = [p["orderId"] for m, path, p in calls if m == "DELETE" and path.endswith("/api/v3/order")]
    del_oco = [p["orderListId"] for m, path, p in calls if path.endswith("/api/v3/orderList")]
    assert del_entries == [9]        # the open entry is cancelled; the filled entry (10) is kept (OCO 777 kept too)
    assert del_oco == []


def test_futures_enables_multimargin_for_non_usdt_asset(monkeypatch):
    """The symbol's margin asset is not USDT (e.g. USDC/BNFCR) → turn on Multi-Assets Mode automatically."""
    monkeypatch.setattr(
        binance_executor, "_market_filters",
        lambda *a, **k: {"tick": 0.01, "step": 0.001, "min_notional": 5, "margin_asset": "USDC"},
    )
    calls, fake = _recorder(hedge=True)
    monkeypatch.setattr(binance_executor, "signed_request", fake)

    binance_executor.place_futures_plan(
        "ETHUSDC", "LONG", 2700.0, 2750.0, 2680.0, 0.01, 20, ("k", "s"), "futu-ethusdc-1")
    multi = [p for path, p in calls if path.endswith("multiAssetsMargin")]
    assert multi, "phải bật multiAssetsMargin cho symbol margin asset != USDT"
    assert multi[0]["multiAssetsMargin"] == "true"


def test_futures_no_multimargin_for_usdt_symbol(monkeypatch):
    """USDT-margined symbol (ETHUSDT) → do NOT touch multiAssetsMargin."""
    monkeypatch.setattr(
        binance_executor, "_market_filters",
        lambda *a, **k: {"tick": 0.01, "step": 0.001, "min_notional": 5, "margin_asset": "USDT"},
    )
    calls, fake = _recorder(hedge=True)
    monkeypatch.setattr(binance_executor, "signed_request", fake)

    binance_executor.place_futures_plan(
        "ETHUSDT", "LONG", 2700.0, 2750.0, 2680.0, 0.01, 20, ("k", "s"), "futu-eth-1")
    assert [p for path, p in calls if path.endswith("multiAssetsMargin")] == []


def _tp_fail_fake(calls, executed_qty: str, hedge: bool = True):
    """Entry OK → the TP algo throws -2021 → GET order returns executedQty depending on the case."""
    def fake(base, api_key, secret, method, path, params):
        calls.append((method, path, dict(params)))
        if path.endswith("/fapi/v1/algoOrder"):
            raise binance_executor.ExecutorError(-2021, "Order would immediately trigger.")
        if path.endswith("positionSide/dual"):
            return {"dualSidePosition": hedge}
        if method == "GET" and path.endswith("/fapi/v1/order"):
            return {"executedQty": executed_qty,
                    "status": "FILLED" if float(executed_qty) > 0 else "NEW"}
        if method == "POST" and path.endswith("/fapi/v1/order"):
            return {"orderId": 555}
        return {}
    return fake


def test_futures_entry_filled_when_tp_fails_closes_market(monkeypatch):
    """Entry ALREADY FILLED but TP/SL failed → close at market immediately, do not leave a naked position."""
    monkeypatch.setattr(
        binance_executor, "_market_filters",
        lambda *a, **k: {"tick": 0.01, "step": 0.001, "min_notional": 5},
    )
    calls = []
    monkeypatch.setattr(binance_executor, "signed_request", _tp_fail_fake(calls, "0.01"))

    try:
        binance_executor.place_futures_plan(
            "ETHUSDT", "LONG", 2700.0, 2750.0, 2680.0, 0.01, 20, ("k", "s"), "futu-eth-1",
            defer_protection=False)
        assert False, "phải raise ExecutorError"
    except binance_executor.ExecutorError as exc:
        assert exc.code == -2021
        assert "ĐÓNG NGAY" in exc.msg

    closes = [c for c in calls if c[0] == "POST" and c[2].get("type") == "MARKET"]
    assert len(closes) == 1, "phải đóng market đúng 1 lần"
    assert closes[0][2]["side"] == "SELL"
    assert closes[0][2]["positionSide"] == "LONG"
    assert float(closes[0][2]["quantity"]) == 0.01
    # Once the entry is filled the DELETE cancel is pointless — it may only be closed.
    assert [c for c in calls if c[0] == "DELETE"] == []


def test_futures_entry_unfilled_when_tp_fails_cancels_by_order_id(monkeypatch):
    """Entry NOT filled yet but TP/SL failed → cancel the entry by orderId, no order left hanging."""
    monkeypatch.setattr(
        binance_executor, "_market_filters",
        lambda *a, **k: {"tick": 0.01, "step": 0.001, "min_notional": 5},
    )
    calls = []
    monkeypatch.setattr(binance_executor, "signed_request", _tp_fail_fake(calls, "0"))

    try:
        binance_executor.place_futures_plan(
            "ETHUSDT", "LONG", 2700.0, 2750.0, 2680.0, 0.01, 20, ("k", "s"), "futu-eth-1",
            defer_protection=False)
        assert False, "phải raise ExecutorError"
    except binance_executor.ExecutorError as exc:
        assert exc.code == -2021
        assert "ĐÓNG NGAY" not in exc.msg

    deletes = [c for c in calls if c[0] == "DELETE"]
    assert len(deletes) == 1
    assert deletes[0][2]["orderId"] == 555
    assert [c for c in calls if c[0] == "POST" and c[2].get("type") == "MARKET"] == []


# ─── Auto scan session: plan_id / log / off / migration ────────────────────────

def _analyze(monkeypatch):
    from core import analyze
    monkeypatch.setattr(analyze, "DB_PATH", _DB)
    monkeypatch.setattr(analyze, "_prediction_db_initialized", False)
    monkeypatch.setattr(analyze, "_auto_scan_db_initialized", False)
    return analyze


def test_session_plan_id_sequence_and_off_wipe(monkeypatch):
    analyze = _analyze(monkeypatch)
    analyze.init_auto_scan_db()

    p1 = analyze.next_session_plan_id(77, "futures", "ETHUSDT")
    analyze._record_auto_scan_signal(77, 1, "ETHUSDT", "futures", "LONG", 70, 101,
                                     p1, entry_low=2690.0, entry_high=2710.0, sl=2680.0, tp1=2750.0)
    p2 = analyze.next_session_plan_id(77, "futures", "ETHUSDT")
    assert (p1, p2) == ("futu-eth-77-1", "futu-eth-77-2")
    analyze._record_auto_scan_signal(77, 1, "ETHUSDT", "futures", "SHORT", 65, 102,
                                     p2, entry_low=2700.0, entry_high=2720.0, sl=2730.0, tp1=2650.0)
    # A different symbol counts separately.
    b1 = analyze.next_session_plan_id(77, "futures", "BTCUSDT")
    assert b1 == "futu-btc-77-1"
    # A different market has a different prefix and they do not affect each other.
    s1 = analyze.next_session_plan_id(77, "spot", "ETHUSDT")
    assert s1 == "spot-eth-77-1"
    analyze._record_auto_scan_signal(77, 1, "ETHUSDT", "spot", "BUY", 60, 103,
                                     s1, entry_low=2690.0, entry_high=2710.0, sl=2680.0, tp1=2750.0)

    rows = analyze.list_session_signals(77, "futures")
    assert len(rows) == 2
    assert rows[0]["entry_low"] == 2690.0 and rows[0]["sl"] == 2680.0 and rows[0]["tp1"] == 2750.0
    assert rows[0]["order_status"] == "pending"

    # Remove the API key / clean the session: delete exactly the futures session, keep spot untouched.
    deleted = analyze.delete_session_signals(77, "futures")
    assert deleted == 2
    assert len(analyze.list_session_signals(77, "futures")) == 0
    assert len(analyze.list_session_signals(77, "spot")) == 1
    # After the session is deleted, a new session starts over from 1.
    assert analyze.next_session_plan_id(77, "futures", "ETHUSDT") == "futu-eth-77-1"


def test_plan_id_unique_across_users(monkeypatch):
    """Two users scanning the same symbol must NOT share a plan_id — both used to end up as 'futu-eth-1'."""
    analyze = _analyze(monkeypatch)
    analyze.init_auto_scan_db()
    conn = sqlite3.connect(analyze.DB_PATH)
    conn.execute("DELETE FROM auto_scan_signals")
    conn.commit()
    conn.close()

    a = analyze.next_session_plan_id(101, "futures", "ETHUSDT")
    b = analyze.next_session_plan_id(202, "futures", "ETHUSDT")
    assert a != b, "plan_id phải unique giữa các user"
    assert a == "futu-eth-101-1" and b == "futu-eth-202-1"


def test_plan_id_not_regenerated_after_executor_bump(monkeypatch):
    """The executor bumps plan_id on a duplicate clientOrderId and writes it back to the DB → COUNT(*)+1 regenerates
    exactly the id just bumped (duplicate). MAX suffix + 1 does not."""
    analyze = _analyze(monkeypatch)
    analyze.init_auto_scan_db()
    conn = sqlite3.connect(analyze.DB_PATH)
    conn.execute("DELETE FROM auto_scan_signals")
    conn.commit()
    conn.close()

    p1 = analyze.next_session_plan_id(77, "futures", "ETHUSDT")
    assert p1 == "futu-eth-77-1"
    analyze._record_auto_scan_signal(77, 1, "ETHUSDT", "futures", "LONG", 70, 101, p1)
    # The executor hits a duplicate clientOrderId → bumps to -2 and writes it back to the DB (real behaviour).
    bumped = binance_executor._bump_plan_id(p1)
    assert bumped == "futu-eth-77-2"
    analyze.update_signal_orders(p1, prediction_id=101, plan_id_used=bumped)

    p2 = analyze.next_session_plan_id(77, "futures", "ETHUSDT")
    assert p2 == "futu-eth-77-3", "phải lấy MAX hậu tố+1, không được trả lại id vừa bump"


def test_plan_id_reads_legacy_rows_without_user_segment(monkeypatch):
    """A legacy row with the old format 'futu-eth-1' must still be counted in MAX (no crash)."""
    analyze = _analyze(monkeypatch)
    analyze.init_auto_scan_db()
    conn = sqlite3.connect(analyze.DB_PATH)
    conn.execute("DELETE FROM auto_scan_signals")
    conn.execute(
        "INSERT INTO auto_scan_signals (user_id, chat_id, symbol, mode, direction, sent_at,"
        " prediction_id, plan_id, order_status) VALUES (77,1,'ETHUSDT','futures','LONG',"
        " '2026-10-06T00:00:00+00:00', 9401, 'futu-eth-1', 'pending')"
    )
    conn.commit()
    conn.close()
    assert analyze.next_session_plan_id(77, "futures", "ETHUSDT") == "futu-eth-77-2"


def test_night_sleep_keeps_session_history_once(monkeypatch):
    """Entering the sleep window only cancels open orders; session/P&L history must be kept."""
    from datetime import datetime, timedelta, timezone

    analyze = _analyze(monkeypatch)
    analyze.init_auto_scan_db()
    import sqlite3
    conn = sqlite3.connect(analyze.DB_PATH)
    conn.execute("DELETE FROM auto_scan_signals")
    conn.commit()
    conn.close()
    tz7 = timezone(timedelta(hours=7))

    analyze._record_auto_scan_signal(77, 1, "ETHUSDT", "futures", "LONG", 70, 201, "futu-eth-1")
    analyze._record_auto_scan_signal(88, 1, "BTCUSDT", "spot", "BUY", 60, 202, "spot-btc-1")

    night1 = datetime(2026, 10, 7, 1, 0, tzinfo=tz7)   # 01:00 VN — inside the sleep window
    w1 = analyze.maintain_auto_scan_daily_window(night1)
    assert w1["in_sleep_window"] is True
    assert w1["signals_wiped"] == 0
    assert len(analyze.list_session_signals(77, "futures")) == 1

    # The scheduler ticks again the same night → do NOT wipe a second time (idempotent per day).
    analyze._record_auto_scan_signal(77, 1, "ETHUSDT", "futures", "SHORT", 65, 203, "futu-eth-1")
    w2 = analyze.maintain_auto_scan_daily_window(night1)
    assert w2["signals_wiped"] == 0
    assert len(analyze.list_session_signals(77, "futures")) == 1

    # The next night → wipe again.
    night2 = datetime(2026, 10, 8, 1, 0, tzinfo=tz7)
    w3 = analyze.maintain_auto_scan_daily_window(night2)
    assert w3["signals_wiped"] == 0
    assert len(analyze.list_session_signals(77, "futures")) == 1

    # Daytime → never wipe.
    day = datetime(2026, 10, 8, 10, 0, tzinfo=tz7)
    w4 = analyze.maintain_auto_scan_daily_window(day)
    assert w4["in_sleep_window"] is False
    assert w4["signals_wiped"] == 0


def test_market_settings_enable_roundtrip(monkeypatch):
    analyze = _analyze(monkeypatch)
    analyze.init_auto_scan_db()
    result = analyze.set_auto_scan_market_enabled(88, 1, "futures", True, "ETHUSDT", qty="0.01", leverage=20)
    assert result["enabled"] is True
    cfg = analyze.get_auto_scan_market_settings(88, "futures")
    assert cfg["symbol"] == "ETHUSDT" and cfg["qty"] == "0.01" and cfg["leverage"] == 20 and cfg["enabled"]

    users = analyze.get_auto_scan_enabled_users()
    me = [u for u in users if u["user_id"] == 88]
    assert me and me[0]["market"] == "futures"

    # Enabling Spot independently does not override futures.
    analyze.set_auto_scan_market_enabled(88, 1, "spot", True, "ETHUSDT", qty="0.5", leverage=1)
    assert analyze.get_auto_scan_market_settings(88, "futures")["qty"] == "0.01"
    users = analyze.get_auto_scan_enabled_users()
    assert {u["market"] for u in users if u["user_id"] == 88} == {"futures", "spot"}

    # Turning futures off does not affect spot.
    analyze.delete_session_signals(88, "futures")
    analyze.set_auto_scan_market_enabled(88, 1, "futures", False, "ETHUSDT")
    assert analyze.get_auto_scan_market_settings(88, "futures")["enabled"] is False
    assert analyze.get_auto_scan_market_settings(88, "spot")["enabled"] is True


def test_automatic_autoscan_enable_skips_balance_check(monkeypatch):
    """Enabling an agent does NOT check the balance — the user may enable freely; the check happens in the Save popup and before scanning."""
    analyze = _analyze(monkeypatch)
    analyze.init_auto_scan_db()
    monkeypatch.setattr(key_store, "get_api_keys", lambda _uid: ("k", "s"))
    monkeypatch.setattr(
        binance_executor, "verify_order_balance",
        lambda *args, **kwargs: (_ for _ in ()).throw(
            binance_executor.ExecutorError(
                -2019, "không đủ số dư khả dụng USDT: cần ít nhất 10, hiện có 0"
            )
        ),
    )
    result = analyze.set_auto_scan_market_enabled(
        89, 1, "futures", True, "ETHUSDT", qty="10", leverage=20,
    )
    assert result["enabled"] is True
    assert analyze.get_auto_scan_market_settings(89, "futures")["enabled"] is True


def test_export_snapshot_strips_api_keys(monkeypatch):
    from storage import evaluation_store
    _analyze(monkeypatch).init_auto_scan_db()
    monkeypatch.setattr(evaluation_store, "DB_PATH", _DB)
    monkeypatch.setattr(key_store, "DB_PATH", _DB)
    monkeypatch.setenv("DATA_ENCRYPTION_KEY", Fernet.generate_key().decode())
    key_store.save_api_keys(5, "APIKEY" + "x" * 30, "SECRET" + "y" * 30)

    dest = os.path.join(_TMP, "snapshot.db")
    evaluation_store.export_database_snapshot(dest)
    conn = sqlite3.connect(dest)
    count = conn.execute("SELECT COUNT(*) FROM user_api_keys").fetchone()[0]
    snap_rows = conn.execute("SELECT COUNT(*) FROM auto_scan_market_settings").fetchone()[0]
    conn.close()
    assert count == 0, "bản export phải không còn API key"
    assert snap_rows >= 0  # other tables are still backed up normally
    os.remove(dest)
