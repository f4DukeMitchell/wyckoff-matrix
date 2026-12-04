import os
import json
import threading

from data_paths import CONFIG_PATH  # runtime config lives outside the git tree
_config_lock = threading.Lock()

DEFAULT_CONFIG = {
    "strategy_version": "V13_HYBRID",
    "v13_migrated": True,
    "alloc_mode": "RISK_PARITY",          # "RISK_PARITY" (fixed $ 1R stop loss), "DYNAMIC_TRIM", "PERCENT_BP", or "FIXED_DOLLAR"
    "alloc_value": 33.3,                  # Legacy slot % baseline (used when alloc_mode != RISK_PARITY)
    "risk_per_trade_dlr": 5.0,            # V13 Fixed Dollar Risk (1R max stop-out loss per trade, default $5.00 pilot)
    "max_slot_bp_pct": 30.0,              # Margin-safe ceiling per slot (% of total buying power)
    "max_concurrent": 3,                  # Max concurrent active algo positions (3 slots)
    "min_stock_price": 50.0,              # Block sub-$50 whipsaw stocks (PF 0.18 historically)
    "max_intraday_stop_pct": 1.0,         # Max 1.0% stop width on 5m intraday setups so 1.5R TP fits intraday range
    "enable_swing_sleeve": True,          # Sleeve 1: 1D Stage-2 Uptrend Pullback Reclaim (2-5d hold, 68% WR / 1.51 PF)
    "enable_intraday_sleeve": True,       # Sleeve 2: 5m Morning Washout & Phase-D Reclaim (09:50-11:15 AM EST)
    "breakeven_guarded": True,            # Guard active runners
    "target_weighted_sizing": False,
    "min_r_units": 1.25,                  # Minimum reward-to-risk ratio on intraday setups
    "auto_buy_enabled": True,             # Master engine switch
    "stalker_auto_buy": False,            # 1m stalker real-money buys OFF
    "frank_mode": "SHADOW",               # Prevent unvalidated LLM guesses from vetoing deterministic V13 rules
    "ml_gate_mode": "WALK_FORWARD_PROVE_IT",  # ML only gates live trades when OOS Walk-Forward PF >= 1.25 (N >= 40)
    "min_ml_conf": 50.0,                  # Used only when Champion ML model passes OOS Walk-Forward gate
    "allowed_timeframes": ["5m", "1d"],   # 5m Intraday Sniper + 1d Stage-2 Swing (15m day trades disabled: 2W-10L, PF 0.05)
    "alpha_rotation_enabled": False,      # Disable premature mid-trade churn; let fixed-risk thesis play out
    "telegram_paper_alerts": False,       # Strictly live broker notifications only
    "min_rotation_gap": 8.0
}


def load_config() -> dict:
    """Loads configuration with thread safety and one-time V13 migration."""
    with _config_lock:
        if not os.path.exists(CONFIG_PATH):
            save_config_internal(DEFAULT_CONFIG)
            return dict(DEFAULT_CONFIG)
        try:
            with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            merged = dict(DEFAULT_CONFIG)
            merged.update(data)

            # One-time V13 migration: switch off 15m bleed & activate Risk-Parity $5 1R pilot sizing
            if not data.get("v13_migrated"):
                merged["v13_migrated"] = True
                merged["strategy_version"] = "V13_HYBRID"
                merged["alloc_mode"] = "RISK_PARITY"
                merged["risk_per_trade_dlr"] = float(data.get("risk_per_trade_dlr", 5.0))
                merged["min_stock_price"] = 50.0
                merged["max_intraday_stop_pct"] = 1.0
                merged["enable_swing_sleeve"] = True
                merged["enable_intraday_sleeve"] = True
                merged["allowed_timeframes"] = ["5m", "1d"]
                merged["ml_gate_mode"] = "WALK_FORWARD_PROVE_IT"
                merged["frank_mode"] = "SHADOW"
                merged["alpha_rotation_enabled"] = False
                save_config_internal(merged)
            return merged
        except Exception as e:
            print(f"[ConfigManager] Error reading {CONFIG_PATH}: {e}, using defaults.")
            return dict(DEFAULT_CONFIG)


def save_config_internal(cfg: dict) -> dict:
    with open(CONFIG_PATH, "w", encoding="utf-8") as f:
        json.dump(cfg, f, indent=2)
    return cfg


def save_config(updates: dict) -> dict:
    """Updates and saves persistent config."""
    with _config_lock:
        current = dict(DEFAULT_CONFIG)
        if os.path.exists(CONFIG_PATH):
            try:
                with open(CONFIG_PATH, "r", encoding="utf-8") as f:
                    current.update(json.load(f))
            except Exception:
                pass
        current.update(updates)
        save_config_internal(current)
        return dict(current)


def calculate_risk_parity_allocation(
    buying_power: float,
    entry_price: float,
    stop_price: float,
    active_count: int = 0,
    cfg: dict = None
) -> dict:
    """
    V13 Universal Risk-Parity Position Sizing:
      Dollar Allocation = min( Fixed_Dollar_Risk / Stop_Pct , Margin_Safe_Slot_Cap )

    Guarantees that a full stop-out NEVER loses more than `risk_per_trade_dlr` (1R),
    while never exceeding the FINRA Rule 4210 margin-safe slot ceiling.
    """
    if cfg is None:
        cfg = load_config()

    risk_dlr = max(1.0, float(cfg.get("risk_per_trade_dlr", 5.0)))
    slot_pct = float(cfg.get("max_slot_bp_pct", 30.0)) / 100.0

    # Margin-safe slot cap based on remaining buying power and active slot index (30% / 43% of rem / 75% of rem)
    if active_count <= 0:
        slot_cap = buying_power * slot_pct
    elif active_count == 1:
        slot_cap = buying_power * min(0.45, slot_pct / max(0.30, 1.0 - slot_pct))
    else:
        slot_cap = buying_power * 0.75

    slot_cap = max(0.0, round(slot_cap, 2))

    if entry_price <= 0 or stop_price <= 0 or abs(entry_price - stop_price) <= 1e-6:
        stop_pct = 0.01  # Safe 1.0% fallback
    else:
        stop_pct = abs(entry_price - stop_price) / entry_price

    stop_pct = max(0.002, stop_pct)  # Floor at 0.20% stop distance to prevent runaway leverage
    raw_risk_notional = round(risk_dlr / stop_pct, 2)
    final_alloc = round(min(raw_risk_notional, slot_cap, buying_power), 2)
    actual_dlr_risk = round(final_alloc * stop_pct, 2)

    return {
        "final_alloc": final_alloc,
        "raw_risk_notional": raw_risk_notional,
        "slot_cap": slot_cap,
        "risk_per_trade_dlr": risk_dlr,
        "actual_dlr_risk": actual_dlr_risk,
        "stop_pct": round(stop_pct * 100.0, 3),
        "alloc_mode": "RISK_PARITY"
    }


def calculate_sizing_allocation(buying_power: float, target_r: float = 1.0, entry_price: float = 0.0, stop_price: float = 0.0) -> dict:
    """
    Computes dollar allocation based on current user configuration.
    Supports V13 RISK_PARITY as well as legacy DYNAMIC_TRIM / PERCENT_BP / FIXED_DOLLAR.
    """
    cfg = load_config()
    alloc_mode = cfg.get("alloc_mode", "RISK_PARITY")
    alloc_val = float(cfg.get("alloc_value", 33.3))
    target_weighted = bool(cfg.get("target_weighted_sizing", False))

    if alloc_mode == "RISK_PARITY":
        if entry_price > 0 and stop_price > 0:
            rp = calculate_risk_parity_allocation(buying_power, entry_price, stop_price, active_count=0, cfg=cfg)
            base_alloc = rp["final_alloc"]
        else:
            # UI preview estimate assuming a typical 0.85% stop distance
            risk_dlr = float(cfg.get("risk_per_trade_dlr", 5.0))
            base_alloc = round(min(risk_dlr / 0.0085, buying_power * 0.30), 2)
        return {
            "final_alloc": max(5.0, min(base_alloc, buying_power)) if buying_power >= 5.0 else round(buying_power, 2),
            "base_alloc": base_alloc,
            "multiplier": 1.0,
            "alloc_mode": "RISK_PARITY",
            "alloc_value": float(cfg.get("risk_per_trade_dlr", 5.0)),
            "risk_per_trade_dlr": float(cfg.get("risk_per_trade_dlr", 5.0)),
            "target_weighted": False,
            "target_r": target_r,
            "max_concurrent": int(cfg.get("max_concurrent", 3)),
            "breakeven_guarded": bool(cfg.get("breakeven_guarded", True))
        }

    if alloc_mode == "DYNAMIC_TRIM":
        base_alloc = round(buying_power * 0.30, 2)
    elif alloc_mode == "PERCENT_BP":
        base_alloc = round(buying_power * (alloc_val / 100.0), 2)
    else:
        base_alloc = round(alloc_val, 2)

    base_alloc = max(5.0, base_alloc)
    if target_weighted:
        multiplier = 1.25 if target_r >= 1.20 else (1.00 if target_r >= 0.55 else 0.60)
    else:
        multiplier = 1.00

    final_alloc = round(base_alloc * multiplier, 2)
    if buying_power > 0:
        final_alloc = min(final_alloc, buying_power)
        base_alloc = min(base_alloc, buying_power)

    return {
        "final_alloc": final_alloc,
        "base_alloc": base_alloc,
        "multiplier": multiplier,
        "alloc_mode": alloc_mode,
        "alloc_value": alloc_val,
        "target_weighted": target_weighted,
        "target_r": target_r,
        "max_concurrent": int(cfg.get("max_concurrent", 3)),
        "breakeven_guarded": bool(cfg.get("breakeven_guarded", True))
    }
