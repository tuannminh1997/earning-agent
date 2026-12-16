# UD — config save validation (`/api/agent-settings`)

**AD refs**: [api_server](../AD/api_server.md), [fe_config_drawer](../AD/fe_config_drawer.md),
[capital_needs](capital_needs.md), [analyze_agent](../AD/analyze_agent.md)

## Signature
```python
_save_agent_settings(user_id: int, body: dict) -> tuple[str | None, dict | None]
```
Defined in `api/server.py` — returns `(error_message, payload)`; exactly one is `None`.

## Validation pipeline (order is part of the contract)
1. **Strict body shape (B4)** — `_unknown_fields(body, AGENT_SETTINGS_BODY_FIELDS)` and
   `_non_scalar_fields(...)` reject unknown keys or non-scalar values (`list` / `dict` / `bool`)
   with `"Dữ liệu gửi lên không hợp lệ."` before touching the DB or Binance.
2. **`market ∈ AGENT_DEFAULTS`** → `"Market không hợp lệ."`.
3. **`agent` in roster** → `"Agent không hợp lệ."`.
4. **Permission** (`_read_api_permissions`): distinguishes missing/broken key (`"Chưa có API key …"`)
   from a key without trade permission (`"API key chưa bật quyền giao dịch {Futures|Spot} …"`).
5. **Symbol** via `check_binance_symbol` → `"{SYM} không phải cặp USDT hợp lệ trên {MARKET}."`;
   an unreachable symbol list returns `"Không kiểm tra được coin lúc này, vui lòng thử lại."`.
6. **Leverage** (Futures only): integer `1..50` → `"Đòn bẩy phải là số nguyên từ 1 đến 50."`.
7. **Quantity** — `_capital_parse_qty` (shared across every layer): must satisfy `0 < qty <= 10000`
   USDT → `"Khối lượng phải là số dương, tối đa 10000 USDT."`.
8. **Exchange minimum** — `auto_scan_min_order_infos(symbol, market, leverage=leverage)` must return
   `usdt_min` and `qty >= usdt_min` → `"Khối lượng tối thiểu cho {SYM} là {min:.2f} USDT."`.
9. **TP1 share (legacy optional)** — omitted → defaults to `100 %` (`tp1_share = 1.0`, since the
   model picks the single exit via `muc_tieu_chot`); if sent by an older client, must be `0..100 %`,
   else `"Tỷ lệ chốt lời phải từ 0% đến 100%."`.
10. **Spot «Chế độ»** (`market == "spot"` only) — `mode` when provided must be in `SPOT_SCAN_MODES`
    (`"short"` / `"long"`), else `"Chế độ chỉ nhận Ngắn hạn hoặc Dài hạn."`; omitted keeps the
    stored mode (default `"long"`). Futures ignores `mode`.
11. **Unique coin per tab** — `_duplicate_coin_error` refuses a symbol already assigned to another
    agent in the same market tab.
12. **Unified capital gate (A9/A14/A18, fail-closed)** — runs `core.analyze.capital_save_plan`
    (the exact function `GET /api/capital-preview` calls, scoring the union of the candidate coin,
    any still-held `old_symbol`, and the enabled tab roster) and checks `total = plan["need"]` via
    `verify_order_balance`:
    * `-2019` (insufficient free balance) → `capital_short_message(total, plan["texts"], advice=True)`;
    * any other exchange/DB exception → `"Không kiểm tra được số dư lúc này, thử lại sau."`
      (fail-closed, nothing persisted).

## Postconditions
* On success: writes `set_miniapp_agent_settings(...)`, updates `save_auto_scan_market_config(...,
  update_sizing=False)`, clears `_reset_capital_preview_cache()`, and returns the fresh market
  snapshot (plus `mode` on Spot).
* On failure: **nothing is written**; the drawer stays open displaying the field/header error.

## Tests
`tests/test_agent_settings.py`, `tests/test_miniapp_input_validation.py`,
`tests/test_coin_change_scope.py`, `tests/test_coin_change_stale_session.py`,
`tests/test_capital_reserved.py`, `miniapp/src/test/config-drawer.test.tsx`,
`miniapp/src/test/config-drawer-capital-guards.test.tsx`.
