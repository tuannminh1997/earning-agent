"""Spot scan mode — the Mini App "Chế độ" selector ("Ngắn hạn" / "Dài hạn").

The mode belongs to ONE agent row on ONE market (``miniapp_agent_settings.mode``, see
``core/analyze_store.py``) and drives exactly two things for Spot:

  * ``short`` → the scan slot runs every 15 minutes (900 s) and the analysis is fed the SAME
    frame set Futures uses (``FUTURES_TIMEFRAMES`` = 4H/1H/15m).
  * ``long``  → today's behaviour: one scan per hour (3600 s) on ``SPOT_TIMEFRAMES``
    (1D/4H/1H).

A missing value means ``long`` — a row written before this feature keeps behaving exactly as it
did. Indicators, packet builders and prompts are NOT touched: only the cadence and which frames
are fetched (and therefore which labels the packet uses) change.

The Predictions tab ("Dự đoán") reuses the SAME short/long mapping through
``predict_analysis_frames`` / ``predict_analysis_roles`` (short = the Spot short set, long =
``PREDICT_LONG_TIMEFRAMES``/``SPOT_LONG_ROLES``) — it has no cadence of its own, and it never runs
the planner reviewer.
"""

SPOT_MODE_SHORT = "short"
SPOT_MODE_LONG = "long"

#: Every value the UI may store; anything else is read back as ``long``.
SPOT_SCAN_MODES = (SPOT_MODE_SHORT, SPOT_MODE_LONG)

#: Default when the row/JSON carries no mode at all (= today's behaviour).
SPOT_MODE_DEFAULT = SPOT_MODE_LONG

#: Seconds between two Spot scans, per mode.
SPOT_SCAN_INTERVAL_SECONDS = {
    SPOT_MODE_SHORT: 900,
    SPOT_MODE_LONG: 3600,
}


def normalize_spot_mode(value) -> str:
    """``"short"``/``"long"`` from anything; absent/unreadable → ``long``."""
    text = str(value or "").strip().lower()
    return SPOT_MODE_SHORT if text == SPOT_MODE_SHORT else SPOT_MODE_LONG


def spot_scan_interval_seconds(mode=None) -> int:
    """Scan interval (s) for a Spot agent mode: short = 900, long/absent = 3600."""
    return SPOT_SCAN_INTERVAL_SECONDS[normalize_spot_mode(mode)]


def spot_analysis_frames(mode=None) -> dict | None:
    """Frame set fed into the analysis, or ``None`` for today's Spot set.

    ``short`` reuses ``FUTURES_TIMEFRAMES`` — the very same constant Futures scans with —
    instead of keeping a second copy of 4H/1H/15m here.
    """
    if normalize_spot_mode(mode) != SPOT_MODE_SHORT:
        return None
    from core.analyze_config import FUTURES_TIMEFRAMES

    return FUTURES_TIMEFRAMES


def spot_analysis_roles(mode=None) -> tuple[str, str, str] | None:
    """(trigger, structure, context) labels for that frame set, or ``None``.

    Same function Futures uses (``_mode_frame_roles("futures")`` → 15m/1H/4H), so the packet
    sections are labelled in the frames actually fetched instead of the Spot labels 1H/4H/1D.
    """
    if normalize_spot_mode(mode) != SPOT_MODE_SHORT:
        return None
    from core.analyze_prompts import _mode_frame_roles

    return _mode_frame_roles("futures")


# ─── Predictions ("Dự đoán") horizons ────────────────────────────────────────
# The Predictions tab asks the user for the SAME two choices the Spot "Chế độ" selector offers
# ("Ngắn hạn" / "Dài hạn"), and each horizon maps onto the matching Spot agent flow:
#
#   * ``short`` → exactly the Spot ``short`` mode: the Futures frame set (4H/1H/15m, reused through
#     ``spot_analysis_frames``/``spot_analysis_roles`` so there is no second copy of the mapping).
#   * ``long``  → the long-term prediction set ``PREDICT_LONG_TIMEFRAMES`` (1D/1W/1M) with
#     ``SPOT_LONG_ROLES``. Product intent (not the Spot agent's hourly swing cadence): the tab is
#     "Dự đoán" and asks "ngắn hạn hay dài hạn" for a PREDICTION — the long branch is already wired
#     for 1D/1W/1M everywhere (prompt template roles, `long_insufficient_data_note`, the
#     `collect_timeframe_data` branch), so those frames are kept.
#
# Both horizons then run the ordinary Spot pipeline (`prepare_analysis_context` →
# `build_spot_packet`), so packet shape (per-candle rows, REGIME_CONTEXT, reference levels, facts)
# and the system prompt are identical to the Spot agents. The only difference is the reviewer pass:
# Predictions never runs it (see `core/analyze_analysis.py::predict_chat_analysis`).
PREDICT_HORIZON_SHORT = "short"
PREDICT_HORIZON_LONG = "long"

#: Every value the Predictions tab may ask for; anything else reads back as ``short``.
PREDICT_HORIZONS = (PREDICT_HORIZON_SHORT, PREDICT_HORIZON_LONG)

#: `predict_chat_analysis`'s own default.
PREDICT_HORIZON_DEFAULT = PREDICT_HORIZON_SHORT


def normalize_predict_horizon(value) -> str:
    """``"short"``/``"long"`` from anything; absent/unreadable → ``short`` (the API default)."""
    text = str(value or "").strip().lower()
    return PREDICT_HORIZON_LONG if text == PREDICT_HORIZON_LONG else PREDICT_HORIZON_SHORT


def predict_analysis_frames(horizon=None) -> dict:
    """Frame set for a Predictions horizon — the Spot agent's set for the same choice.

    ``short`` delegates to ``spot_analysis_frames("short")`` (so a Spot short agent and a short
    prediction fetch byte-for-byte the same labels/limits); ``long`` is ``PREDICT_LONG_TIMEFRAMES``.
    """
    if normalize_predict_horizon(horizon) == PREDICT_HORIZON_SHORT:
        return spot_analysis_frames(SPOT_MODE_SHORT)
    from core.analyze_config import PREDICT_LONG_TIMEFRAMES

    return PREDICT_LONG_TIMEFRAMES


def predict_analysis_roles(horizon=None) -> tuple[str, str, str]:
    """(trigger, structure, context) labels for a Predictions horizon.

    ``short`` delegates to ``spot_analysis_roles("short")`` → 15m/1H/4H; ``long`` is
    ``SPOT_LONG_ROLES`` → 1D/1W/1M (the set the Spot prompt template and
    `long_insufficient_data_note` already describe for long-term predictions).
    """
    if normalize_predict_horizon(horizon) == PREDICT_HORIZON_SHORT:
        return spot_analysis_roles(SPOT_MODE_SHORT)
    from core.analyze_config import SPOT_LONG_ROLES

    return SPOT_LONG_ROLES
