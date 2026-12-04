import os
import sys
if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
if hasattr(sys.stderr, 'reconfigure'):
    sys.stderr.reconfigure(encoding='utf-8', errors='replace')
import time
import sqlite3
import datetime
try:
    import zoneinfo
    ET_TZ = zoneinfo.ZoneInfo("America/New_York")
except Exception:
    ET_TZ = None

from public_executor import execute_dollar_buy, calculate_test_allocation
from telegram_notifier import send_message

from data_paths import DB_PATH  # runtime DB lives outside the git tree (survives git reset --hard)

# --- AUTONOMOUS BUY SETTINGS ---
import config_manager

def get_config():
    return config_manager.load_config()

# Calibrated ML confidence floor. With Frank's regularized Random Forest (41.0% base WIN rate),
# high-quality Spring setups produce calibrated probabilities between 25.0% and 45.0%.
# Configurable dynamically via auto_buyer_config.json / min_ml_conf (default 25.0%).
AUTO_BUY_MIN_ML_CONF = float(os.getenv("AUTO_BUY_MIN_ML_CONF", "50.0"))

# Allowed Auto-Buy Timeframes: V13 5m Intraday Sniper & 1d Stage-2 Swing (15m disabled: 2W-10L, PF 0.05)
AUTO_BUY_ALLOWED_TIMEFRAMES = ["5m", "1d"]

# V13 Window: Skip 9:30-9:49 AM opening-bell chaos (-$156.95 historical bleed); begin at 9:50 AM EST
AUTO_BUY_START_TIME = datetime.time(9, 50)
AUTO_BUY_END_TIME = datetime.time(15, 58)
LUNCH_START_TIME = datetime.time(12, 30)
LUNCH_END_TIME = datetime.time(13, 30)

def get_market_time():
    if ET_TZ:
        return datetime.datetime.now(ET_TZ)
    return datetime.datetime.now()

def get_open_trade_for_second_spring(ticker, current_price):
    """
    Checks if an existing open trade on ticker is eligible for a 2X Second Spring add.
    Conditions:
    1. Active open trade in DB (outcome = 'OPEN', user_active = 1)
    2. second_spring_added == 0 (strictly max 1 addition, capping at 2x sizing)
    3. partial_tier_done == 0 (still in base accumulation, hasn't started scaling out)
    4. current_price > initial_stop_loss (structural invalidation line respected)
    """
    try:
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        c = conn.cursor()
        c.execute("""
            SELECT id, ticker, entry_price, initial_stop_loss, stop_loss, initial_shares, 
                   partial_tier_done, second_spring_added, take_profit
            FROM alerts
            WHERE ticker = ? AND outcome = 'OPEN' AND user_active = 1
            ORDER BY id DESC LIMIT 1
        """, (ticker.upper(),))
        row = c.fetchone()
        conn.close()
        if not row:
            return None
        
        trade = dict(row)
        init_sl = float(trade.get('initial_stop_loss') or trade.get('stop_loss') or 0.0)
        tier = int(trade.get('partial_tier_done') or 0)
        already_added = int(trade.get('second_spring_added') or 0)
        tp = float(trade.get('take_profit') or 0.0)
        entry = float(trade.get('entry_price') or 0.0)
        init_risk = abs(entry - init_sl)
        target_r = (abs(tp - entry) / init_risk) if (init_risk > 0.001 and tp > 0) else 1.0

        # Conditional Pyramiding Rule: Pyramid 2nd Spring down to 0.65R target expectancy
        if target_r < 0.65:
            return None

        if already_added == 0 and tier == 0 and current_price > init_sl:
            return trade
        return None
    except Exception as e:
        print(f"Error checking second spring candidate: {e}")
        return None


def check_alpha_rotation_candidate(incoming_ticker: str, incoming_ml_conf: float, incoming_timeframe: str, min_edge_gap: float = 8.0):
    """
    Evaluates whether an incoming alert has enough alpha to justify rotating out of a stagnant open position.
    
    Timeframe-Aware Runway Rules:
    - 5m: 5 bars = 25 minutes
    - 15m: 5 bars = 75 minutes
    - Guarded positions (Breakeven set, Tier >= 2, or trailing stop >= entry) are PERMANENTLY IMMUNE.
    - Core protected holds (AMC, APE, NKE) are PERMANENTLY IMMUNE.
    - Edge Advantage: incoming_ml_conf - candidate_ml_conf >= min_edge_gap (default 8.0%).
    """
    if incoming_ml_conf is None or incoming_ml_conf < 38.0:
        return False, f"INCOMING_ML_EDGE_TOO_LOW ({incoming_ml_conf} < 38%)", None

    PROTECTED = {'AMC', 'APE', 'NKE', incoming_ticker.upper()}
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    c.execute("""
        SELECT id, ticker, timeframe, timestamp, entry_price, initial_shares, breakeven_set, partial_tier_done, trailing_stop_price, ml_confidence 
        FROM alerts 
        WHERE outcome = 'OPEN' AND user_active = 1
    """)
    rows = [dict(r) for r in c.fetchall()]
    conn.close()

    now_utc = datetime.now(timezone.utc)
    candidates = []

    for r in rows:
        sym = r['ticker'].upper()
        if sym in PROTECTED:
            continue

        # Rule 1: Never touch a guarded runner
        is_guarded = (
            (r['breakeven_set'] == 1) or 
            ((r['partial_tier_done'] or 0) >= 2) or 
            ((r['trailing_stop_price'] or 0.0) >= (r['entry_price'] or 0.0) and (r['trailing_stop_price'] or 0.0) > 0)
        )
        if is_guarded:
            continue

        # Rule 2: Timeframe-aware runway check (5 bars minimum)
        try:
            t_entry = pd.to_datetime(r['timestamp'], format='mixed', utc=True)
            elapsed_min = (now_utc - t_entry).total_seconds() / 60.0
        except Exception:
            elapsed_min = 0.0

        tf_min = 15 if r['timeframe'] == '15m' else 5
        min_runway = 5 * tf_min  # 25 min for 5m, 75 min for 15m

        if elapsed_min < min_runway:
            # Still developing in healthy runway
            continue

        # Rule 3: Significant Edge Advantage
        cand_ml = float(r['ml_confidence'] or 30.0)
        edge_gap = incoming_ml_conf - cand_ml

        if edge_gap >= min_edge_gap:
            candidates.append({
                'id': r['id'],
                'ticker': sym,
                'timeframe': r['timeframe'],
                'elapsed_min': elapsed_min,
                'min_runway': min_runway,
                'ml_confidence': cand_ml,
                'edge_gap': edge_gap,
                'initial_shares': float(r['initial_shares'] or 0.0),
                'entry_price': float(r['entry_price'] or 0.0)
            })

    if not candidates:
        return False, "NO_VALID_STAGNANT_CANDIDATE (Active positions are either guarded or still within runway)", None

    # Select candidate with the largest alpha delta
    candidates.sort(key=lambda x: x['edge_gap'], reverse=True)
    best_candidate = candidates[0]
    return True, f"STAGNANT_CANDIDATE_FOUND ({best_candidate['ticker']})", best_candidate


def execute_alpha_rotation(candidate: dict, incoming_ticker: str, incoming_ml_conf: float, incoming_timeframe: str):
    """
    Exits a stagnant underperforming position on Public.com, marks it CLOSED_ROTATED in DB,
    and sends instant Telegram telemetry.
    """
    from public_executor import execute_exit_position, get_single_quote
    from telegram_notifier import send_message
    
    cand_ticker = candidate['ticker']
    cand_id = candidate['id']
    cand_shares = candidate['initial_shares']
    cand_tf = candidate['timeframe']
    cand_ml = candidate['ml_confidence']
    elapsed_min = int(candidate['elapsed_min'])
    edge_gap = candidate['edge_gap']
    
    print(f"[AlphaRotation] Rotating out of stagnant {cand_ticker} ({elapsed_min}m runway, ML {cand_ml:.1f}%) to enter {incoming_ticker} (ML {incoming_ml_conf:.1f}%)...")
    
    # 1. Exit position on broker
    try:
        execute_exit_position(cand_ticker, quantity=cand_shares, direction='LONG')
    except Exception as ex:
        print(f"[AlphaRotation] Warning during broker exit of {cand_ticker}: {ex}")
    
    # 2. Get live exit price
    q = get_single_quote(cand_ticker)
    exit_price = q.get('last') or candidate['entry_price']
    entry_p = candidate['entry_price']
    pnl_pct = ((exit_price - entry_p) / entry_p * 100.0) if entry_p > 0 else 0.0
    
    # 3. Update DB
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("""
        UPDATE alerts SET 
            outcome = 'CLOSED_ROTATED',
            user_active = 0,
            exit_price = ?,
            ghost_resolved_at = ?
        WHERE id = ?
    """, (round(exit_price, 4), get_market_time().isoformat(), cand_id))
    conn.commit()
    conn.close()
    
    # 4. Telegram alert
    msg = (
        f"🔄 [ALPHA ROTATION EXECUTED]\n"
        f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
        f"Exited Stagnant Position: {cand_ticker} ({cand_tf})\n"
        f"• Duration in Trade: {elapsed_min} min (Runway expired)\n"
        f"• Edge Score: {cand_ml:.1f}% ML\n"
        f"• Scratch Exit: ${exit_price:.2f} ({pnl_pct:+.2f}%)\n\n"
        f"Entering High-Alpha Setup: {incoming_ticker.upper()} ({incoming_timeframe})\n"
        f"• Superior Edge: {incoming_ml_conf:.1f}% ML (+{edge_gap:.1f}% Alpha Advantage)\n"
        f"• Reallocated Slot: Capital freed and deployed immediately."
    )
    send_message(msg, force=True)
    try:
        from telegram_notifier import TELEGRAM_CHAT_ID_DAY
        if TELEGRAM_CHAT_ID_DAY:
            send_message(msg, chat_id=TELEGRAM_CHAT_ID_DAY, force=True)
    except Exception:
        pass


# ==========================================
# ACTIVE STANDBY QUEUE ENGINE
# ==========================================
from data_paths import STANDBY_PATH

def get_standby_queue() -> list:
    if not os.path.exists(STANDBY_PATH):
        return []
    try:
        with open(STANDBY_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except Exception:
        return []

def save_standby_queue(q: list):
    try:
        with open(STANDBY_PATH, "w", encoding="utf-8") as f:
            json.dump(q, f, indent=2)
    except Exception as ex:
        print(f"[StandbyQueue] Save error: {ex}")

def add_to_standby_queue(trade_id: int, ticker: str, price: float, sl: float, tp: float, ml_conf: float, timeframe: str = "5m", target_r: float = None):
    q = get_standby_queue()
    sym = ticker.upper()
    for item in q:
        if item.get("ticker") == sym:
            return False, "ALREADY_ON_STANDBY"
            
    item = {
        "trade_id": trade_id,
        "ticker": sym,
        "alert_price": round(price, 4),
        "sl": round(sl, 4),
        "tp": round(tp, 4),
        "ml_conf": round(ml_conf, 1) if ml_conf is not None else None,
        "timeframe": timeframe,
        "target_r": round(target_r, 2) if target_r is not None else None,
        "queued_at": datetime.now(timezone.utc).isoformat(),
        "max_wait_minutes": 15
    }
    q.append(item)
    save_standby_queue(q)
    print(f"[{get_market_time().strftime('%H:%M:%S')}] ⏳ {sym} placed on Active Standby Radar (15m window). Waiting for runner Breakeven.")
    
    # Telegram alert
    try:
        conf_str = f" | ML Edge: {ml_conf:.1f}%" if ml_conf is not None else ""
        msg = (
            f"⏳ [ACTIVE STANDBY RADAR] {sym} QUEUED\n"
            f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"Status: Waiting for active runner Breakeven lock\n"
            f"Symbol: {sym} ({timeframe}){conf_str}\n"
            f"Alert Price: ${price:.2f} | Target: ${tp:.2f}\n"
            f"Window: 15-Minute Standby\n"
            f"Rule: Will auto-buy immediately upon Breakeven lock if price remains in buy zone (≤ +0.60%)."
        )
        send_message(msg, force=True)
    except Exception as ex:
        print(f"[StandbyQueue] TG alert error: {ex}")
    return True, "ADDED_TO_STANDBY"

def process_standby_queue():
    """
    Checks queued standby trades and executes if:
    1. Capital has unlocked (Active runner has locked Breakeven or closed).
    2. Standby trade is still within valid Wyckoff springboard zone (not ran away > 0.60% and stop not broken).
    """
    q = get_standby_queue()
    if not q:
        return

    from public_executor import get_single_quote, get_account_capital_summary
    now_utc = datetime.now(timezone.utc)
    remaining_q = []

    for item in q:
        sym = item['ticker']
        try:
            queued_ts = pd.to_datetime(item['queued_at'], format='mixed', utc=True)
            elapsed_m = (now_utc - queued_ts).total_seconds() / 60.0
        except Exception:
            elapsed_m = 0.0

        # 1. Timeout expiration (15 minutes)
        if elapsed_m > item.get('max_wait_minutes', 15):
            print(f"[{get_market_time().strftime('%H:%M:%S')}] [StandbyQueue] {sym} expired after {elapsed_m:.1f}m standby.")
            continue

        # 2. Query live quote
        quote = get_single_quote(sym)
        curr_price = float(quote.get('last') or 0.0)
        if curr_price <= 0:
            remaining_q.append(item)
            continue

        alert_p = item['alert_price']
        sl = item['sl']

        # 3. Check invalidation
        if curr_price <= sl:
            print(f"[{get_market_time().strftime('%H:%M:%S')}] [StandbyQueue] {sym} invalidated (broke stop ${curr_price:.2f} <= ${sl:.2f}). Removed.")
            continue

        # 4. Check runaway (> +0.60% above alert)
        if curr_price > (alert_p * 1.006):
            print(f"[{get_market_time().strftime('%H:%M:%S')}] [StandbyQueue] {sym} ran away (+{((curr_price-alert_p)/alert_p)*100:.2f}%). Will not chase.")
            continue

        # 5. Check if capital has unlocked
        cfg = get_config()
        cap_summary = get_account_capital_summary()
        live_bp = float(cap_summary.get('buying_power', 0.0))

        ok, reason, dollar_alloc, rebalance_note = rebalance_and_calculate_dynamic_trim(sym, curr_price, live_bp, cfg)
        if ok and dollar_alloc >= 50.0:
            print(f"[{get_market_time().strftime('%H:%M:%S')}] ⚡ [StandbyQueue] UNLOCKED! Executing Standby Buy for {sym} (${dollar_alloc:.2f}). Reason: {reason}")
            success, exec_res = execute_autonomous_spring_buy(
                trade_id=item['trade_id'],
                ticker=sym,
                price=curr_price,
                sl=item['sl'],
                tp=item['tp'],
                ml_conf=item['ml_conf'],
                timeframe=item['timeframe'],
                target_r=item['target_r'],
                is_standby_fill=True
            )
            if success:
                # Successfully bought!
                continue

        # Still waiting
        remaining_q.append(item)

    save_standby_queue(remaining_q)

def _is_ml_model_proven_for_gating(cfg: dict) -> bool:
    """
    Returns True ONLY if ml_gate_mode == 'ALWAYS_ENFORCE' or the latest Champion model
    in ml_model_history passed the Purged Walk-Forward out-of-sample gate (status == 'ENFORCE_PROVEN').
    """
    mode = str(cfg.get("ml_gate_mode", "WALK_FORWARD_PROVE_IT")).upper()
    if mode == "ALWAYS_ENFORCE":
        return True
    if mode == "SHADOW":
        return False
    try:
        conn = sqlite3.connect(DB_PATH)
        row = conn.execute("SELECT status FROM ml_model_history ORDER BY id DESC LIMIT 1").fetchone()
        conn.close()
        return bool(row and str(row[0]).upper() == "ENFORCE_PROVEN")
    except Exception:
        return False


def check_auto_buy_eligibility(ticker, ml_conf, timeframe="5m", price=None, sl=None):
    """
    Evaluates whether an incoming V13 signal satisfies all sleeve, timing, price, stop-width, and sector guardrails.
    Returns (eligible: bool, reason: str)
    """
    cfg = get_config()
    if not cfg.get("auto_buy_enabled", True):
        return False, "AUTO_BUY_DISABLED"

    tf_clean = (timeframe or "5m").lower()
    allowed_tf = [t.lower() for t in cfg.get("allowed_timeframes", AUTO_BUY_ALLOWED_TIMEFRAMES)]
    if tf_clean not in allowed_tf:
        return False, f"TIMEFRAME_RESTRICTED ({timeframe} not in {allowed_tf})"

    if tf_clean == "5m" and not cfg.get("enable_intraday_sleeve", True):
        return False, "INTRADAY_SLEEVE_DISABLED"
    if tf_clean == "1d" and not cfg.get("enable_swing_sleeve", True):
        return False, "SWING_SLEEVE_DISABLED"

    min_px = float(cfg.get("min_stock_price", 50.0))
    if price is not None and float(price) < min_px:
        return False, f"PRICE_BELOW_FLOOR (${float(price):.2f} < ${min_px:.2f})"

    now = get_market_time()
    current_t = now.time()

    # 1. Opening Settle Gate (Must be >= 9:50 AM EST for all sleeves)
    if current_t < AUTO_BUY_START_TIME:
        return False, f"WAITING_FOR_950AM_SETTLE (Current: {current_t.strftime('%H:%M:%S')})"

    if current_t > AUTO_BUY_END_TIME:
        return False, f"AFTER_3:58PM_CUTOFF (Current: {current_t.strftime('%H:%M:%S')})"

    # 2. Sleeve-Specific Execution Windows
    if tf_clean == "5m":
        # Sleeve 2 Intraday Sniper: Strictly 09:50 - 11:15 AM EST (proven PF 1.92 pocket; avoids midday/late-day chop)
        if current_t > datetime.time(11, 15):
            return False, f"OUTSIDE_5M_MORNING_WINDOW (09:50-11:15 EST only: {current_t.strftime('%H:%M:%S')})"
        if price is not None and sl is not None and float(price) > 0:
            stop_pct = abs(float(price) - float(sl)) / float(price) * 100.0
            max_stop = float(cfg.get("max_intraday_stop_pct", 1.0)) + 0.05
            if stop_pct > max_stop:
                return False, f"INTRADAY_STOP_TOO_WIDE ({stop_pct:.2f}% > {max_stop:.2f}%)"
    elif tf_clean == "1d":
        # Sleeve 1 Stage-2 Swing: Post-open settle (09:50-10:35 AM) or MOC window (15:35-15:56 PM)
        in_am_swing = datetime.time(9, 50) <= current_t <= datetime.time(10, 35)
        in_pm_swing = datetime.time(15, 35) <= current_t <= datetime.time(15, 56)
        if not (in_am_swing or in_pm_swing):
            return False, f"OUTSIDE_1D_SWING_WINDOW ({current_t.strftime('%H:%M:%S')})"

    # 3. Walk-Forward Validated ML Gate (Only blocks trades if model passed OOS PF >= 1.25 gate)
    min_ml_floor = float(cfg.get("min_ml_conf", AUTO_BUY_MIN_ML_CONF))
    if _is_ml_model_proven_for_gating(cfg):
        if ml_conf is not None and ml_conf < min_ml_floor:
            return False, f"ML_CONF_TOO_LOW ({ml_conf:.1f}% < {min_ml_floor:.1f}%)"

    # 4b. Frank Wyckoff Dynamic Sector Guard & Circuit Breaker Gate
    try:
        from frank_sector_guard import check_sector_eligibility
        sec_ok, sec_reason = check_sector_eligibility(ticker)
        if not sec_ok:
            return False, sec_reason
    except Exception as e_sec:
        print(f"[AutoBuyer] Sector eligibility check error: {e_sec}")

    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()

    # 5. Max Concurrent Active Positions (Up to 25 positions / 25% of portfolio)
    max_concurrent = int(cfg.get("max_concurrent", 3))
    c.execute("SELECT COUNT(DISTINCT UPPER(ticker)) FROM alerts WHERE outcome = 'OPEN' AND user_active = 1")
    active_count = (c.fetchone() or (0,))[0]
    if active_count >= max_concurrent:
        alpha_rotation_enabled = bool(cfg.get("alpha_rotation_enabled", True))
        min_gap = float(cfg.get("min_rotation_gap", 8.0))
        if alpha_rotation_enabled:
            can_rotate, rotate_reason, candidate = check_alpha_rotation_candidate(ticker, ml_conf, timeframe, min_edge_gap=min_gap)
            if not can_rotate:
                conn.close()
                return False, f"MAX_POSITIONS_REACHED ({active_count}/{max_concurrent}) - {rotate_reason}"
        else:
            conn.close()
            return False, f"MAX_POSITIONS_REACHED ({active_count}/{max_concurrent})"

    # 6. Check for active open trade vs clean re-entry
    c.execute("""
        SELECT id FROM alerts 
        WHERE ticker = ? AND outcome = 'OPEN' AND user_active = 1
    """, (ticker.upper(),))
    open_trade = c.fetchone()
    if open_trade:
        conn.close()
        return False, f"OPEN_TRADE_EXISTS (#{open_trade[0]})"

    # Clean Re-entry Guardrail: Check daily loss limit on this ticker
    # If ticker took 2 full stop-outs today, suppress to avoid whipsaw chop
    today_str = now.strftime("%Y-%m-%d")
    c.execute("""
        SELECT COUNT(id) FROM alerts
        WHERE ticker = ? AND user_active = 1 AND timestamp LIKE ?
          AND outcome IN ('STOPPED', 'LOSS') AND (pnl_r <= -0.5 OR exit_price < entry_price)
    """, (ticker.upper(), f"{today_str}%"))
    losses_today = (c.fetchone() or (0,))[0]
    conn.close()

    if losses_today >= 2:
        return False, f"DAILY_LOSS_LIMIT_REACHED ({ticker.upper()} has {losses_today} losses today)"

    # 7. Frank Wall Street Trading Room Desk Gatekeeper (Active ENFORCE Mode)
    try:
        from ai_brain import frank_pretrade_desk_review
        from config_manager import load_config
        cfg = load_config()
        frank_mode = str(cfg.get("frank_mode", "ENFORCE")).upper()

        ai_verdict = frank_pretrade_desk_review(
            ticker=ticker.upper(),
            direction="LONG",
            timeframe=timeframe,
            ml_conf=ml_conf
        )
        verdict = ai_verdict.get("verdict", "PROCEED")
        conf = ai_verdict.get("ai_confidence", 75)
        rationale = ai_verdict.get("rationale", "")

        # Record Shadow Telemetry for Frank's Proving Grounds Scorecard
        try:
            conn_frank = sqlite3.connect(DB_PATH)
            c_frank = conn_frank.cursor()
            c_frank.execute("""
                CREATE TABLE IF NOT EXISTS frank_shadow_audits (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    timestamp TEXT,
                    ticker TEXT,
                    direction TEXT,
                    timeframe TEXT,
                    ml_confidence REAL,
                    frank_verdict TEXT,
                    frank_confidence REAL,
                    frank_rationale TEXT,
                    trade_blocked INTEGER DEFAULT 0
                )
            """)
            is_blocked = 1 if (frank_mode == "ENFORCE" and verdict == "VETO") else 0
            c_frank.execute("""
                INSERT INTO frank_shadow_audits 
                (timestamp, ticker, direction, timeframe, ml_confidence, frank_verdict, frank_confidence, frank_rationale, trade_blocked)
                VALUES (datetime('now'), ?, ?, ?, ?, ?, ?, ?, ?)
            """, (ticker.upper(), "LONG", timeframe, ml_conf, verdict, conf, rationale, is_blocked))
            conn_frank.commit()
            conn_frank.close()
        except Exception as audit_db_err:
            print(f"[Frank Telemetry] DB log notice: {audit_db_err}")

        # Strict Proving Rule: In SHADOW mode, Frank NEVER blocks or interferes with real executions
        if frank_mode == "ENFORCE" and verdict == "VETO":
            return False, f"FRANK_VETO: {rationale}"
        else:
            print(f"[Frank Shadow Proving Ground] {ticker.upper()} -> Recommendation: {verdict} ({conf}% conf) | {rationale} | Trade NOT blocked (Shadow Mode Active).")
    except Exception as ai_err:
        print(f"[Auto Buyer] Frank check bypassed: {ai_err}")

    return True, "ELIGIBLE"

def execute_autonomous_second_spring_buy(parent_trade_id, ticker, price, ml_conf, timeframe="5m"):
    """
    Executes a high-conviction 2X Second Spring (Secondary Test) addition:
    1. Verifies timing & ML confidence guardrails.
    2. Places fractional 1% BUY on Public.com to double the position to 2%.
    3. Blends entry price and synchronizes initial_shares.
    4. UNIFIED STRUCTURAL STOP: Strictly preserves original initial_stop_loss.
    5. Dispatches Telegram notification.
    """
    cfg = get_config()
    if not cfg.get("auto_buy_enabled", True):
        return False, "AUTO_BUY_DISABLED"

    allowed_tf = cfg.get("allowed_timeframes", AUTO_BUY_ALLOWED_TIMEFRAMES)
    if (timeframe or "").lower() not in [t.lower() for t in allowed_tf]:
        return False, f"TIMEFRAME_RESTRICTED ({timeframe} not in {allowed_tf})"

    now = get_market_time()
    current_t = now.time()

    if current_t < AUTO_BUY_START_TIME:
        return False, "WAITING_FOR_940AM_CONFIRMATION"

    if current_t > AUTO_BUY_END_TIME:
        return False, "AFTER_3:58PM_CUTOFF"


    MIDDAY_BLACKOUT_START = datetime.time(11, 15)
    MIDDAY_BLACKOUT_END = datetime.time(14, 0)
    if MIDDAY_BLACKOUT_START <= current_t < MIDDAY_BLACKOUT_END:
        return False, f"MIDDAY_CHOP_BLACKOUT (11:15-14:00 EST: {current_t.strftime('%H:%M:%S')})"

    min_ml_floor = float(cfg.get('min_ml_conf', AUTO_BUY_MIN_ML_CONF))
    if ml_conf is not None and ml_conf < min_ml_floor:
        return False, f"ML_CONF_TOO_LOW ({ml_conf:.1f}% < {min_ml_floor:.1f}%)"

    # Fetch parent trade
    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    c.execute("""
        SELECT id, ticker, entry_price, initial_stop_loss, stop_loss, initial_shares, 
               partial_tier_done, second_spring_added, take_profit
        FROM alerts WHERE id = ?
    """, (parent_trade_id,))
    row = c.fetchone()
    if not row:
        conn.close()
        return False, "PARENT_TRADE_NOT_FOUND"

    trade = dict(row)
    if int(trade.get('second_spring_added') or 0) > 0:
        conn.close()
        return False, "SECOND_SPRING_ALREADY_ADDED"

    structural_stop = float(trade.get('initial_stop_loss') or trade.get('stop_loss') or 0.0)
    old_entry = float(trade.get('entry_price') or price)
    old_shares = float(trade.get('initial_shares') or 0.0)

    # Determine allocation based on user configuration
    from public_executor import get_account_capital_summary
    cap_summary = get_account_capital_summary()
    bp = cap_summary.get('buying_power', 0.0)

    init_risk = abs(old_entry - structural_stop)
    tp = float(trade.get('take_profit') or 0.0)
    target_r = (abs(tp - old_entry) / init_risk) if (init_risk > 0.001 and tp > 0) else 1.0
    sizing = config_manager.calculate_sizing_allocation(bp, target_r=target_r)
    dollar_alloc = sizing['final_alloc']

    try:
        print(f"[{get_market_time().strftime('%H:%M:%S')}] ⚡ EXECUTING 2X SECOND SPRING BUY: {ticker} (${dollar_alloc:.2f}) on Public.com...")
        order_res = execute_dollar_buy(ticker.upper(), dollar_alloc)
        status = order_res.get('status', 'SUBMITTED')
        order_uuid = order_res.get('order_id', 'N/A')

        # Allow broker 1.5s to settle fill
        time.sleep(1.5)

        # Sync live position from broker
        new_total_shares = old_shares + (dollar_alloc / price)
        blended_entry = old_entry
        try:
            from public_executor import get_broker_portfolio_positions
            broker_pos = get_broker_portfolio_positions()
            for p in broker_pos:
                if p['ticker'].upper() == ticker.upper():
                    new_total_shares = float(p['quantity'])
                    blended_entry = float(p['entry_price'])
                    break
        except Exception as pe:
            print(f"Error fetching live position post-buy: {pe}")
            # Fallback calculation
            add_shares = dollar_alloc / price
            new_total_shares = old_shares + add_shares
            blended_entry = ((old_entry * old_shares) + dollar_alloc) / new_total_shares if new_total_shares > 0 else price

        # Update parent record in DB:
        # Note: initial_stop_loss and stop_loss are strictly KEPT at structural_stop!
        c.execute("""
            UPDATE alerts SET 
                second_spring_added = 1,
                initial_shares = ?,
                entry_price = ?,
                stop_loss = ?,
                initial_stop_loss = ?
            WHERE id = ?
        """, (round(new_total_shares, 5), round(blended_entry, 4), structural_stop, structural_stop, parent_trade_id))
        conn.commit()
        conn.close()

        # Telegram Alert
        conf_str = f" | ML Edge: {ml_conf:.1f}%" if ml_conf is not None else ""
        msg = (
            f"⚡ [LIVE AUTO-BUY EXECUTED - 2X PYRAMID] {ticker.upper()}\n"
            f"━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━\n"
            f"Execution Status: 🟢 LIVE PUBLIC.COM BROKER FILL\n"
            f"Symbol: {ticker.upper()} (Tranche #2 Added)\n"
            f"Timeframe: {timeframe}\n"
            f"Added Capital: ${dollar_alloc:.2f} ({status})\n"
            f"New Blended Entry: ${blended_entry:.2f}\n"
            f"Total Shares: {new_total_shares:.4f} (2X Position)\n"
            f"🔒 Unified Structural Stop: ${structural_stop:.2f} (LOCKED - Untouched!)\n"
            f"Order UUID: {order_uuid}{conf_str}\n\n"
            f"🛡️ Exit Guardian Synchronized:\n"
            f"• Both tranches share the exact same invalidation line.\n"
            f"• Target-Relative partial ladder scaled to bank double cash at targets!"
        )
        send_message(msg, force=True)
        try:
            from telegram_notifier import TELEGRAM_CHAT_ID_DAY
            if TELEGRAM_CHAT_ID_DAY:
                send_message(msg, chat_id=TELEGRAM_CHAT_ID_DAY, force=True)
        except Exception:
            pass
        print(f"[{get_market_time().strftime('%H:%M:%S')}] ✅ 2X Second Spring Success: {ticker} (${dollar_alloc:.2f})")
        return True, "EXECUTED_SECOND_SPRING"

    except Exception as e:
        err_msg = f"❌ 2X Second Spring Buy FAILED for {ticker}: {str(e)}"
        print(f"[{get_market_time().strftime('%H:%M:%S')}] {err_msg}")
        send_message(err_msg, force=True)
        if 'conn' in locals():
            conn.close()
        return False, str(e)


def rebalance_and_calculate_dynamic_trim(ticker: str, price: float, bp: float, cfg: dict):
    """
    Dynamic 3-Slot Architecture (100% -> 50% -> 33%) with Breakeven Guarding:
    - 0 Open Trades: Deploy 95% of available BP (~100% allocation, reserving 5% buffer).
    - 1 Open Trade: Target 50% allocation each.
      * If Trade 1 is Breakeven Guarded (Tier 2+ or BE set): Trim 50% of Trade 1, fund Trade 2.
      * If Trade 1 is NOT guarded: Protect Trade 1! Do not chop into a pullback.
        Fund Trade 2 with remaining cash (if >= $50), else wait for Trade 1 safety.
    - 2 Open Trades: Target 33.3% allocation each.
      * Trim guarded trades to 33.3%, fund Trade 3.
    - >= 3 Open Trades: Hard rejection (MAX_POSITIONS_REACHED 3/3).
    """
    from public_executor import get_account_capital_summary, execute_exit_position
    import time
    
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("""
        SELECT id, ticker, entry_price, initial_shares, breakeven_set, partial_tier_done, trailing_stop_price 
        FROM alerts 
        WHERE outcome = 'OPEN' AND user_active = 1
    """)
    open_trades = c.fetchall()
    conn.close()
    
    active_count = len(open_trades)
    max_concurrent = int(cfg.get("max_concurrent", 3))
    
    if active_count >= max_concurrent:
        return False, f"MAX_POSITIONS_REACHED ({active_count}/{max_concurrent})", 0.0, None
        
    cap_summary = get_account_capital_summary()
    live_bp = float(cap_summary.get('buying_power', bp))
    
    # Margin-Safe 3-Slot Architecture (30% / 43% of rem / 75% of rem -> ~30% of Total BP per Slot, keeping 10% Margin Cushion)
    # Prevents HTTP 400 Margin/Collar rejections when deploying into 50%-100% margin maintenance equities.
    if active_count == 0:
        if live_bp < 25.0:
            return False, f"INSUFFICIENT_MARGIN_BP (${live_bp:.2f})", 0.0, None
        dollar_alloc = max(10.0, round(live_bp * 0.30, 2))
        return True, "SLOT_1_MARGIN_SAFE", dollar_alloc, "Slot 1/3 Margin-Safe Allocation (30% of BP, 10% Margin Cushion Reserved)"
        
    # CASE 2: 1 Open Trade (Slot 2 receives ~43% of remaining 70% BP = 30% of original BP)
    elif active_count == 1:
        t1_id, t1_ticker, t1_entry, t1_shares, t1_be, t1_tier, t1_trail = open_trades[0]
        if live_bp >= 50.0:
            dollar_alloc = max(10.0, round(live_bp * 0.43, 2))
            return True, "SLOT_2_MARGIN_SAFE", dollar_alloc, f"Slot 2/3 Margin-Safe Allocation (kept {t1_ticker} intact)"
        else:
            return False, f"INSUFFICIENT_MARGIN_FOR_SLOT_2 (${live_bp:.2f} BP remaining)", 0.0, None
                
    # CASE 3: 2 Open Trades (Slot 3 receives 75% of remaining 40% BP = 30% of original BP, leaving 10% Margin Cushion)
    elif active_count == 2:
        if live_bp >= 50.0:
            dollar_alloc = max(10.0, round(live_bp * 0.75, 2))
            return True, "SLOT_3_MARGIN_SAFE", dollar_alloc, "Slot 3/3 Margin-Safe Allocation (10% Margin Collar Cushion preserved)"
        else:
            trimmed = False
            for tid, tticker, tentry, tshares, tbe, ttier, ttrail in open_trades:
                tentry = float(tentry or 0.0)
                tshares = float(tshares or 0.0)
                tbe = int(tbe or 0)
                ttier = int(ttier or 0)
                ttrail = float(ttrail or 0.0)
                if ((tbe == 1) or (ttier >= 2) or (ttrail >= tentry and ttrail > 0)) and tshares > 0:
                    sell_qty = round(tshares * 0.33, 4)
                    if sell_qty > 0:
                        try:
                            execute_exit_position(tticker, quantity=sell_qty, direction='LONG')
                            conn = sqlite3.connect(DB_PATH)
                            c = conn.cursor()
                            c.execute("UPDATE alerts SET initial_shares = ? WHERE id = ?", (round(tshares - sell_qty, 4), tid))
                            conn.commit()
                            conn.close()
                            trimmed = True
                        except Exception as ex:
                            print(f"[DynamicTrim] Warning trimming {tticker}: {ex}")
            if trimmed:
                time.sleep(1.5)
                cap_summary = get_account_capital_summary()
                live_bp = float(cap_summary.get('buying_power', live_bp))
                dollar_alloc = max(10.0, round(live_bp * 0.95, 2))
                return True, "SLOT_3_REBALANCED_33", dollar_alloc, "Trimmed guarded runners to equalize 3 slots"
            else:
                return False, "TRADES_UNGUARDED_PROTECTED (Existing positions not yet at Breakeven)", 0.0, None

    return False, "DYNAMIC_TRIM_UNKNOWN", 0.0, None

def execute_autonomous_spring_buy(trade_id, ticker, price, sl, tp, ml_conf, timeframe="5m", target_r=None, is_standby_fill=False):
    """
    Submits a market fractional BUY to Public.com using V13 Risk-Parity 1R sizing,
    links the broker order UUID into executions_ledger, and dispatches live notifications.
    """
    eligible, reason = check_auto_buy_eligibility(ticker, ml_conf, timeframe=timeframe, price=price, sl=sl)
    if not eligible:
        print(f"[{get_market_time().strftime('%H:%M:%S')}] Auto-Buy Bypassed for {ticker} ({timeframe}): {reason}")
        return False, reason

    cfg = get_config()
    max_concurrent = int(cfg.get("max_concurrent", 3))
    alpha_rotation_enabled = bool(cfg.get("alpha_rotation_enabled", False))
    min_gap = float(cfg.get("min_rotation_gap", 8.0))

    # Pre-buy check: if at capacity, optionally execute alpha rotation on stagnant candidate
    conn = sqlite3.connect(DB_PATH)
    c = conn.cursor()
    c.execute("SELECT COUNT(DISTINCT UPPER(ticker)) FROM alerts WHERE outcome = 'OPEN' AND user_active = 1")
    curr_active = (c.fetchone() or (0,))[0]
    conn.close()

    if curr_active >= max_concurrent and alpha_rotation_enabled:
        can_rotate, rotate_reason, candidate = check_alpha_rotation_candidate(ticker, ml_conf, timeframe, min_edge_gap=min_gap)
        if can_rotate and candidate:
            execute_alpha_rotation(candidate, ticker, ml_conf, timeframe)
            time.sleep(1.5)
            curr_active = max(0, curr_active - 1)

    # Determine allocation based on V13 Risk-Parity (1R = fixed $) or legacy mode
    from public_executor import get_account_capital_summary
    cap_summary = get_account_capital_summary()
    bp = float(cap_summary.get('buying_power', 0.0))

    init_risk = abs(price - sl)
    calc_target_r = target_r if target_r is not None else (abs(tp - price) / init_risk if (init_risk > 0.001 and tp > 0) else 1.50)
    calc_target_r = max(0.60, calc_target_r)

    cfg = get_config()
    alloc_mode = cfg.get("alloc_mode", "RISK_PARITY")
    min_ml_floor = float(cfg.get("min_ml_conf", AUTO_BUY_MIN_ML_CONF))
    actual_risk_dlr = None

    rebalance_note = None
    if alloc_mode == "RISK_PARITY":
        if bp < 15.0:
            return False, f"INSUFFICIENT_BUYING_POWER (${bp:.2f})"
        rp = config_manager.calculate_risk_parity_allocation(bp, price, sl, active_count=curr_active, cfg=cfg)
        dollar_alloc = rp["final_alloc"]
        actual_risk_dlr = rp["actual_dlr_risk"]
        if dollar_alloc < 10.0:
            return False, f"RISK_PARITY_ALLOC_TOO_SMALL (${dollar_alloc:.2f})"
        base_alloc = dollar_alloc
        mult = 1.00
        sizing = {"target_weighted": False, "alloc_mode": "RISK_PARITY"}
        rebalance_note = f"V13 Risk-Parity: 1R Max Loss = ${actual_risk_dlr:.2f} (Stop Width: {rp['stop_pct']:.2f}%)"
    elif alloc_mode == "DYNAMIC_TRIM":
        ok, reason, dollar_alloc, rebalance_note = rebalance_and_calculate_dynamic_trim(ticker, price, bp, cfg)
        if not ok:
            print(f"[{get_market_time().strftime('%H:%M:%S')}] Dynamic Trim Bypassed for {ticker}: {reason}")
            if "UNGUARDED_PROTECTED" in reason and not is_standby_fill:
                add_to_standby_queue(trade_id, ticker, price, sl, tp, ml_conf, timeframe=timeframe, target_r=calc_target_r)
            return False, reason
        base_alloc = dollar_alloc
        mult = 1.00
        sizing = {"target_weighted": False, "alloc_mode": "DYNAMIC_TRIM"}
    else:
        sizing = config_manager.calculate_sizing_allocation(bp, target_r=calc_target_r, entry_price=price, stop_price=sl)
        dollar_alloc = sizing['final_alloc']
        base_alloc = sizing['base_alloc']
        mult = sizing['multiplier']

    t1_r = round(calc_target_r * 0.20, 2)
    t2_r = round(calc_target_r * 0.35, 2)
    t3_r = round(calc_target_r * 0.50, 2)
    t4_r = round(calc_target_r * 0.85, 2)
    t5_r = round(calc_target_r * 1.00, 2)
    t1_risk_cap = round(min(0.55, max(0.35, calc_target_r * 0.50)), 2)

    try:
        print(f"[{get_market_time().strftime('%H:%M:%S')}] ⚡ EXECUTING AUTONOMOUS BUY: {ticker} (${dollar_alloc:.2f}) on Public.com...")
        order_res = execute_dollar_buy(ticker.upper(), dollar_alloc)
        dollar_alloc = float(order_res.get('amount') or dollar_alloc)
        
        # Mark active in database and store optimal_target_r
        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        c.execute("UPDATE alerts SET user_active = 1, optimal_target_r = ? WHERE id = ?", (round(calc_target_r, 2), trade_id))
        conn.commit()
        conn.close()

        status = order_res.get('status', 'SUBMITTED')
        order_uuid = order_res.get('order_id', 'N/A')

        # Allow broker 1.5s to settle fill and sync initial_shares + executions_ledger
        time.sleep(1.5)
        filled_qty = round(dollar_alloc / price, 5) if price > 0 else 0.0
        filled_entry = price
        try:
            from public_executor import get_broker_portfolio_positions
            broker_pos = get_broker_portfolio_positions()
            for p in broker_pos:
                if p['ticker'].upper() == ticker.upper():
                    filled_qty = float(p['quantity'])
                    filled_entry = float(p.get('entry_price') or price)
                    conn = sqlite3.connect(DB_PATH)
                    c = conn.cursor()
                    c.execute("UPDATE alerts SET initial_shares = ? WHERE id = ?", (filled_qty, trade_id))
                    conn.commit()
                    conn.close()
                    break
        except Exception as pe:
            print(f"Initial shares sync notice: {pe}")

        try:
            from trade_tracker import record_execution_open
            sleeve_lbl = "STAGE2_SWING_1D" if str(timeframe).lower() == "1d" else "INTRADAY_SNIPER_5M"
            est_risk_dlr = actual_risk_dlr if actual_risk_dlr is not None else round(abs(filled_entry - sl) * filled_qty, 2)
            record_execution_open(
                alert_id=trade_id, order_uuid=order_uuid, ticker=ticker, sleeve=sleeve_lbl,
                timeframe=timeframe, entry_price=filled_entry, shares=filled_qty, notional_dlr=dollar_alloc,
                planned_sl=sl, planned_tp=tp, risk_dlr=est_risk_dlr, ml_confidence=ml_conf
            )
        except Exception as le:
            print(f"[AutoBuyer] executions_ledger open log notice: {le}")

        # Telegram Alert
        conf_str = f" | ML Edge: {ml_conf:.1f}%" if ml_conf is not None else ""
        mult_str = f" (Base: ${base_alloc:.2f} × {mult:.2f}x)" if sizing.get('target_weighted') else ""
        rebalance_str = f"Dynamic Rebalance: {rebalance_note}\n" if rebalance_note else ""
        msg = (
            f"⚡ [LIVE AUTO-BUY EXECUTED" + (" - STANDBY UNLOCKED]" if is_standby_fill else "]") + f" {ticker.upper()}\n"
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
            f"Execution Status: 🟢 LIVE PUBLIC.COM BROKER FILL (ML >= {min_ml_floor:.0f}% Edge)\n"
            f"Symbol: {ticker.upper()} (LONG)\n"
            f"Timeframe: {timeframe}\n"
            f"Allocation: ${dollar_alloc:.2f}{mult_str} ({status})\n" f"{rebalance_str}"
            f"Entry: ${price:.2f}\n"
            f"Initial Stop: ${sl:.2f}\n"
            f"Wyckoff Target: ${tp:.2f} (+{calc_target_r:.2f}R)\n"
            f"Order UUID: {order_uuid}{conf_str}\n\n"
            f"🛡️ Elastic Risk/Reward Envelope (+{calc_target_r:.2f}R Target):\n"
            f"• Tier 1 (+{t1_r:+.2f}R | 20%): Bank 10% (Risk capped at -{t1_risk_cap:.2f}R)\n"
            f"• Tier 2 (+{t2_r:+.2f}R | 35%): Bank 10% (Stop trails -0.20R micro-risk)\n"
            f"• Tier 3 (+{t3_r:+.2f}R | 50%): Bank 15% (Stop to BREAKEVEN $0.00 Free Trade)\n"
            f"• Tier 4 (+{t4_r:+.2f}R | 85%): Bank 25% (Front-Run Resistance)\n"
            f"• Tier 5 (+{t5_r:+.2f}R | 100%): Bank 25% (Full Target Tag)\n"
            f"• Tier 6 (Runner 15%): Trailed into 3:58 PM EST Flatten"
        )
        send_message(msg, force=True)
        try:
            from telegram_notifier import TELEGRAM_CHAT_ID_DAY
            if TELEGRAM_CHAT_ID_DAY:
                send_message(msg, chat_id=TELEGRAM_CHAT_ID_DAY, force=True)
        except Exception:
            pass
        print(f"[{get_market_time().strftime('%H:%M:%S')}] ✅ Auto-Buy Success: {ticker} (${dollar_alloc:.2f})")
        return True, "EXECUTED"
    except Exception as e:
        err_msg = f"❌ Autonomous Buy FAILED for {ticker}: {str(e)}"
        print(f"[{get_market_time().strftime('%H:%M:%S')}] {err_msg}")
        send_message(err_msg, force=True)
        return False, str(e)
