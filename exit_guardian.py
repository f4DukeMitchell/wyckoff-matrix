from market_calendar import is_market_day
import os
import time
import threading
import sqlite3
import datetime
from decimal import Decimal
import pandas as pd

from data_paths import DB_PATH  # runtime DB lives outside the git tree (survives git reset --hard)

def get_est_now_str():
    try:
        import zoneinfo
        return datetime.datetime.now(zoneinfo.ZoneInfo("America/New_York")).strftime("%H:%M:%S")
    except Exception:
        return datetime.datetime.now().strftime("%H:%M:%S")

def send_tg(msg: str):
    try:
        from telegram_notifier import send_message, is_configured, TELEGRAM_CHAT_ID_DAY
        if is_configured():
            send_message(msg)
            if TELEGRAM_CHAT_ID_DAY:
                send_message(msg, chat_id=TELEGRAM_CHAT_ID_DAY)
    except Exception as e:
        print(f"[{get_est_now_str()}] [Guardian] Telegram error: {e}")

LAST_EOD_FLATTEN_DATE = None

def check_eod_flatten(trades, live_prices, conn):
    """
    Automated 3:58 PM EST EOD Flatten Rule:
    Closes all active algo trades at 3:58 PM EST during regular market days
    to ensure 100% cash conversion and zero overnight risk.
    """
    global LAST_EOD_FLATTEN_DATE
    try:
        import zoneinfo
        now_est = datetime.datetime.now(zoneinfo.ZoneInfo("America/New_York"))
    except Exception:
        now_est = datetime.datetime.now()

    current_date = now_est.date()
    is_weekday = now_est.weekday() < 5
    # Trigger strictly within the 3:58 PM - 4:00 PM EST window
    is_eod_window = is_weekday and (now_est.hour == 15 and 58 <= now_est.minute < 60)

    if not is_eod_window or not trades:
        return False

    c = conn.cursor()
    PROTECTED_HOLDS = {'AMC', 'APE', 'NKE', 'ACHR', 'DJT'}
    summary_lines = []
    for t in trades:
        trade_id = t['id']
        sym = t['ticker'].upper()
        if sym in PROTECTED_HOLDS:
            continue

        # CRITICAL SWING TRADE PROTECTION:
        # 1H and 1D Swing Trades are multi-day positions designed to be held overnight.
        # Only intraday day scalps (1m, 5m, 15m) are subject to the 3:58 PM EOD flatten!
        tf = str(t.get('timeframe') or '5m').lower()
        if tf in ['1h', '1d', 'port', 'swing']:
            continue

        direction = (t.get('direction') or 'LONG').upper()
        entry = float(t.get('entry_price') or 0.0)
        init_sl = float(t.get('initial_stop_loss') or t.get('stop_loss') or entry * 0.985)
        init_risk = abs(entry - init_sl) or (entry * 0.015)
        price = live_prices.get(sym) or entry

        try:
            from public_executor import execute_exit_position
            execute_exit_position(sym, direction=direction)
        except Exception as ex:
            print(f"[{get_est_now_str()}] [Guardian] EOD exit error on {sym}: {ex}")

        is_long = direction == 'LONG'
        curr_gain = (price - entry) if is_long else (entry - price)
        curr_r = round(curr_gain / init_risk, 2)
        outcome = 'WIN' if curr_r > 0 else ('BREAKEVEN' if curr_r == 0 else 'LOSS')

        c.execute("""
            UPDATE alerts 
            SET outcome = ?, exit_price = ?, pnl_r = ?, ghost_status = 'EOD_FLATTEN'
            WHERE id = ?
        """, (outcome, price, curr_r, trade_id))
        try:
            from trade_tracker import record_execution_close
            record_execution_close(alert_id=trade_id, ticker=sym, exit_price=price, realized_r=curr_r, exit_reason='EOD_FLATTEN')
        except Exception:
            pass

        summary_lines.append(f"• {sym} ({direction}): Closed @ ${price:.2f} ({curr_r:+.2f}R, {outcome})")

    conn.commit()
    LAST_EOD_FLATTEN_DATE = current_date

    if summary_lines:
        eod_msg = (
            f"🌅 [GUARDIAN] 3:58 PM EOD FLATTEN EXECUTED!\n"
            f"All active algo positions closed at market:\n"
            + "\n".join(summary_lines) +
            "\n\n🛡️ 100% Cash Secured. Zero overnight gap risk."
        )
        print(f"[{get_est_now_str()}] {eod_msg}")
        send_tg(eod_msg)

    return True

def flatten_all_algo_trades(reason="MANUAL_TERMINAL_TRIGGER"):
    """
    Manually flattens all open algo and trading positions immediately.
    Dual-layer guarantee:
    1. Closes and updates all active DB alerts (user_active = 1).
    2. Directly sweeps the live Public.com broker portfolio and closes any open non-core position (equities & options), strictly protecting AMC, APE, NKE.
    """
    PROTECTED_HOLDS = {'AMC', 'APE', 'NKE', 'ACHR', 'DJT'}
    try:
        import zoneinfo
        now_mkt = datetime.datetime.now(zoneinfo.ZoneInfo("America/New_York"))
    except Exception:
        now_mkt = datetime.datetime.now()

    # RTH Guard: Only evaluate scaling & market exits during active regular session (9:30 AM - 4:00 PM) on market days
    is_mkt_open = is_market_day(now_mkt.date())
    is_rth = is_mkt_open and ((now_mkt.hour > 9 or (now_mkt.hour == 9 and now_mkt.minute >= 30)) and (now_mkt.hour < 16))
    if not is_rth:
        return

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    c = conn.cursor()
    c.execute("SELECT * FROM alerts WHERE outcome = 'OPEN' AND user_active = 1")
    trades = [dict(r) for r in c.fetchall()]

    tickers = list(set([t['ticker'] for t in trades]))
    try:
        from public_executor import get_live_prices, execute_exit_position, get_client, get_account_id
        live_prices = get_live_prices(tickers)
    except Exception:
        live_prices = {}

    closed = []
    processed_tickers = set()

    # 1. Sweep active DB trades
    for t in trades:
        sym = t['ticker'].upper()
        if sym in PROTECTED_HOLDS: continue
        tf = str(t.get('timeframe') or '5m').lower()
        if tf in ['1h', '1d', 'port', 'swing']: continue
        processed_tickers.add(sym)
        direction = t.get('direction', 'LONG')
        price = live_prices.get(sym) or float(t.get('entry_price', 0))
        entry = float(t.get('entry_price', 0))
        init_sl = float(t.get('initial_stop_loss') or t.get('stop_loss') or entry * 0.985)
        init_risk = abs(entry - init_sl) or (entry * 0.015)
        curr_gain = (price - entry) if direction.upper() == 'LONG' else (entry - price)
        curr_r = round(curr_gain / init_risk, 2)
        outcome = 'WIN' if curr_r > 0 else ('BREAKEVEN' if curr_r == 0 else 'LOSS')

        try:
            exit_res = execute_exit_position(sym, direction=direction)
            print(f"Flatten DB trade {sym}: {exit_res}")
        except Exception as e:
            print(f"Flatten error for {sym}: {e}")

        c.execute("""
            UPDATE alerts 
            SET outcome = ?, exit_price = ?, pnl_r = ?, ghost_status = ? 
            WHERE id = ?
        """, (outcome, price, curr_r, reason, t['id']))
        closed.append({"ticker": sym, "pnl_r": curr_r, "price": price})

    conn.commit()
    conn.close()

    # 2. Broker-level sweep: Close any remaining non-core holdings (including options or untracked equity trades)
    try:
        from public_executor import get_client, get_account_id, execute_exit_position
        client = get_client()
        acc_id = get_account_id()
        port = client.get_portfolio(acc_id)
        for p in (port.positions or []):
            if not hasattr(p, 'instrument'): continue
            psym = p.instrument.symbol.upper()
            if psym in PROTECTED_HOLDS or psym in processed_tickers:
                continue
            
            # Check quantity
            qty = abs(float(p.quantity or 0.0))
            if qty > 0:
                print(f"Flatten sweeping broker holding: {psym} (Qty: {qty})")
                try:
                    b_exit = execute_exit_position(psym, quantity=qty)
                    closed.append({"ticker": psym, "pnl_r": 0.0, "price": float(p.last_price.last_price or 0.0) if hasattr(p, 'last_price') and p.last_price else 0.0})
                    processed_tickers.add(psym)
                except Exception as b_err:
                    print(f"Broker sweep error for {psym}: {b_err}")
    except Exception as sweep_err:
        print(f"Error during broker portfolio sweep: {sweep_err}")

    if closed:
        lines = [f"• {c_item['ticker']}: @ ${c_item['price']:.2f}" for c_item in closed]
        msg = f"🚨 [MANUAL FLATTEN] Closed {len(closed)} open positions at market on Public.com:\n" + "\n".join(lines)
        send_tg(msg)
    return {"success": True, "closed_count": len(closed), "trades": closed}

def run_guardian_cycle():
    """
    Evaluates all active user positions every 10 seconds:
    - Rule 1: Breakeven defense ratchet at +0.75R (Stop Loss -> Entry).
    - Rule 2: TP1 Partial Scale at +1.05R (Sell 70% of shares on Public.com, lock 0.30R trail).
    - Rule 3: Uncapped Runner (Remaining 30% trails 0.30R behind highest peak R).
    - Rule 4: Stop loss protection (-1.00R initial stop).
    """
    if not os.path.exists(DB_PATH):
        return

    try:
        import zoneinfo
        now_mkt = datetime.datetime.now(zoneinfo.ZoneInfo("America/New_York"))
    except Exception:
        now_mkt = datetime.datetime.now()

    # RTH Guard: Only evaluate scaling & market exits during active regular session (9:30 AM - 4:00 PM) on market days
    is_mkt_open = is_market_day(now_mkt.date())
    is_rth = is_mkt_open and ((now_mkt.hour > 9 or (now_mkt.hour == 9 and now_mkt.minute >= 30)) and (now_mkt.hour < 16))
    if not is_rth:
        return

    conn = sqlite3.connect(DB_PATH)
    conn.row_factory = sqlite3.Row
    c = conn.cursor()

    # Query all active positions (primary parent trade with tier history ordered first)
    c.execute("""
        SELECT * FROM alerts 
        WHERE outcome = 'OPEN' AND user_active = 1
        ORDER BY COALESCE(partial_tier_done, 0) DESC, id ASC
    """)
    raw_trades = [dict(r) for r in c.fetchall()]
    trades = []
    seen_guardian_syms = set()
    for tr in raw_trades:
        s_u = (tr.get('ticker') or '').upper()
        if s_u in seen_guardian_syms:
            try:
                c.execute("UPDATE alerts SET user_active = 0 WHERE id = ?", (tr['id'],))
                conn.commit()
            except Exception:
                pass
            continue
        seen_guardian_syms.add(s_u)
        trades.append(tr)
    if not trades:
        conn.close()
        return

    # -------------------------------------------------------------
    # BROKER POSITION RECONCILIATION
    # If a trade was tracked as user_active=1, but the position is no longer
    # held in Public.com (e.g. user manually closed it on Public.com),
    # mark it CLOSED_MANUAL immediately so Guardian stops monitoring and stops alerting.
    # -------------------------------------------------------------
    CORE_HOLDINGS = {'AMC', 'APE', 'NKE'}
    try:
        from public_executor import get_client, get_account_id
        port = get_client().get_portfolio(get_account_id())
        held_broker_symbols = set()
        for p in (getattr(port, 'positions', None) or []):
            if hasattr(p, 'instrument') and p.instrument and getattr(p.instrument, 'symbol', None):
                if float(getattr(p, 'quantity', 0.0) or 0.0) > 0:
                    held_broker_symbols.add(p.instrument.symbol.upper())

        active_reconciled = []
        for t in trades:
            sym = (t.get('ticker') or '').upper()
            trade_id = t['id']
            if sym not in CORE_HOLDINGS and sym not in held_broker_symbols:
                print(f"[{get_est_now_str()}] [Guardian] Auto-detected manual broker exit for {sym} (ID: {trade_id}). Marking CLOSED_MANUAL.")
                c.execute("""
                    UPDATE alerts 
                    SET outcome = 'CLOSED_MANUAL', user_active = 0, ghost_status = 'MANUAL_BROKER_CLOSE'
                    WHERE id = ?
                """, (trade_id,))
                conn.commit()
            else:
                active_reconciled.append(t)
        trades = active_reconciled
    except Exception as e_recon:
        print(f"[{get_est_now_str()}] [Guardian] Broker reconciliation notice: {e_recon}")

    if not trades:
        conn.close()
        return

    # Batch fetch live prices for active tickers
    tickers = list(set([t['ticker'] for t in trades if t.get('ticker')]))
    live_prices = {}
    
    # 1. Try public quotes first if available
    try:
        from public_executor import get_live_prices
        live_prices = get_live_prices(tickers)
    except Exception:
        pass

    # 2. Fallback to Public.com bar close for any missing quotes (Zero Yahoo Finance)
    missing = [sym for sym in tickers if sym not in live_prices or not live_prices[sym]]
    if missing:
        try:
            from data_feed_public import get_public_bars_sync
            for sym in missing:
                df = get_public_bars_sync(sym, "5m")
                if df is not None and not df.empty:
                    live_prices[sym] = float(df['Close'].iloc[-1])
        except Exception:
            pass

    # Check if 3:58 PM EST EOD Flatten applies
    if check_eod_flatten(trades, live_prices, conn):
        conn.close()
        return

    for t in trades:
        trade_id = t['id']
        sym = t['ticker']
        direction = (t.get('direction') or 'LONG').upper()
        is_long = direction == 'LONG'
        entry = float(t.get('entry_price') or 0.0)
        curr_sl = float(t.get('stop_loss') or 0.0)
        init_sl = float(t.get('initial_stop_loss') or curr_sl or entry * 0.985)
        price = live_prices.get(sym)

        if not price or entry <= 0:
            continue

        # Initial risk calculation (1R)
        init_risk = abs(entry - init_sl)
        if init_risk <= 0.0001:
            init_risk = entry * 0.015

        # Current R multiple
        curr_gain = (price - entry) if is_long else (entry - price)
        curr_r = curr_gain / init_risk

        # Peak high R
        peak_r = max(float(t.get('peak_high_r') or 0.0), curr_r)
        c.execute("UPDATE alerts SET peak_high_r = ? WHERE id = ?", (peak_r, trade_id))

        be_set = bool(t.get('breakeven_set'))
        tier = int(t.get('partial_tier_done') or 0)
        init_shares = float(t.get('initial_shares') or 0.0)

        # Record initial shares from Public.com holding if not yet saved or if user added to position before Tier 1
        try:
            from public_executor import get_client, get_account_id
            port = get_client().get_portfolio(get_account_id())
            for p in (port.positions or []):
                if hasattr(p, 'instrument') and p.instrument.symbol.upper() == sym.upper():
                    live_qty = float(p.quantity or 0.0)
                    if live_qty > 0 and (init_shares <= 0 or (tier == 0 and live_qty > init_shares)):
                        init_shares = live_qty
                        c.execute("UPDATE alerts SET initial_shares = ? WHERE id = ?", (init_shares, trade_id))
                        conn.commit()
                        t['initial_shares'] = init_shares
                    break
        except Exception:
            pass

        # -------------------------------------------------------------
        # TARGET-NORMALIZED DYNAMIC RELATIVE-R MATRIX
        # -------------------------------------------------------------
        tp = float(t.get('take_profit') or 0.0)
        target_gain = abs(tp - entry) if (tp > 0 and entry > 0) else 0.0
        setup_target_r = float(t.get('optimal_target_r') or (target_gain / init_risk if init_risk > 0.001 and target_gain > 0 else 1.50))
        setup_target_r = max(0.55, setup_target_r)

        # -------------------------------------------------------------
        # V13 SLEEVE 1: 1D STAGE-2 INSTITUTIONAL SWING EXIT ENGINE
        # Exits into strength (TP / Daily EMA5 / Prior Day High) or Catastrophe Stop / 7-Trading-Day Time Stop.
        # Because there is no PDT restriction, Day-1 intraday snapbacks to TP can be harvested immediately!
        # -------------------------------------------------------------
        tf_mode = str(t.get('timeframe') or '5m').lower()
        if tf_mode == '1d':
            swing_exit_reason = None
            if (is_long and price <= curr_sl) or ((not is_long) and price >= curr_sl):
                swing_exit_reason = "SWING_CATASTROPHE_STOP"
            elif tp > 0 and ((is_long and price >= tp) or ((not is_long) and price <= tp)):
                swing_exit_reason = "SWING_STRENGTH_TP"
            elif now_mkt.hour == 15 and now_mkt.minute >= 42:
                # Afternoon MOC Strength & Time-Stop Evaluation (3:42 PM - 3:59 PM EST)
                ts_raw = str(t.get('timestamp') or '')[:10]
                age_cal_days = 0
                try:
                    if len(ts_raw) == 10:
                        age_cal_days = (now_mkt.date() - datetime.date.fromisoformat(ts_raw)).days
                except Exception:
                    pass
                try:
                    from data_feed_public import get_public_bars_sync
                    d1_bars = get_public_bars_sync(sym, "1d")
                    if d1_bars is not None and len(d1_bars) >= 6:
                        c_d = d1_bars["Close"].values.flatten().astype(float)
                        h_d = d1_bars["High"].values.flatten().astype(float)
                        ema5_now = float(pd.Series(c_d).ewm(span=5, adjust=False).iloc[-1])
                        prev_hi = float(h_d[-2])
                        if price > ema5_now or (age_cal_days >= 2 and price > prev_hi):
                            swing_exit_reason = "SWING_EMA5_RECLAIM"
                except Exception:
                    pass
                if not swing_exit_reason and age_cal_days >= 9:
                    swing_exit_reason = "SWING_7D_TIME_STOP"

            if swing_exit_reason:
                try:
                    from public_executor import execute_exit_position
                    execute_exit_position(sym, direction=direction)
                except Exception as ex:
                    print(f"[{get_est_now_str()}] [Guardian] 1D Swing exit error for {sym}: {ex}")
                final_r = round(curr_r, 2)
                outcome = 'WIN' if (final_r > 0.03 and price > entry) else ('BREAKEVEN' if abs(final_r) <= 0.05 else 'LOSS')
                c.execute("UPDATE alerts SET outcome = ?, exit_price = ?, pnl_r = ?, ghost_status = ? WHERE id = ?",
                          (outcome, price, final_r, swing_exit_reason, trade_id))
                conn.commit()
                try:
                    from trade_tracker import record_execution_close
                    record_execution_close(alert_id=trade_id, ticker=sym, exit_price=price, realized_r=final_r, mfe_r=peak_r, exit_reason=swing_exit_reason)
                except Exception:
                    pass
                sw_msg = f"🏛️ [GUARDIAN] V13 SWING EXIT ({swing_exit_reason}): {sym} closed @ ${price:.2f} ({outcome}, {final_r:+.2f}R)!"
                print(f"[{get_est_now_str()}] {sw_msg}")
                send_tg(sw_msg)
            continue

        # Dynamic Thresholds based on Expected Target R:
        t1_thresh_r = round(setup_target_r * 0.20, 2)  # 20% of Target
        t2_thresh_r = round(setup_target_r * 0.35, 2)  # 35% of Target
        t3_thresh_r = round(setup_target_r * 0.50, 2)  # 50% of Target (Early Breakeven trigger)
        t4_thresh_r = round(setup_target_r * 0.85, 2)  # 85% of Target (Front-run resistance)
        t5_thresh_r = round(setup_target_r * 1.00, 2)  # 100% of Target (Full tag)
        
        # Symmetrically compressed risk cap at Tier 1 (e.g. -0.35R on 0.65R trade, -0.50R on 1.0R trade)
        t1_risk_cap = round(min(0.55, max(0.35, setup_target_r * 0.50)), 2)        # -------------------------------------------------------------
        # TIER 1: 20% OF TARGET (Stop Defense Only: Compress Stop to Elastic Risk Cap)
        # -------------------------------------------------------------
        if curr_r >= t1_thresh_r and tier < 1:
            t1_sl = (entry - (t1_risk_cap * init_risk)) if is_long else (entry + (t1_risk_cap * init_risk))
            c.execute("UPDATE alerts SET partial_tier_done = 1, stop_loss = ? WHERE id = ?", (t1_sl, trade_id))
            conn.commit()
            tier = 1
            t['partial_tier_done'] = 1
            t['stop_loss'] = t1_sl
            curr_sl = t1_sl
            t1_msg = (
                f"🛡️ [GUARDIAN] TIER 1 HIT (20% Target): {sym} reaches +{curr_r:.2f}R (+{t1_thresh_r:.2f}R milestone)!\n"
                f"• Target Setup: +{setup_target_r:.2f}R\n"
                f"• Elastic Defense: Stop Loss compressed to ${t1_sl:.2f} (-{t1_risk_cap:.2f}R max risk).\n"
                f"• Position Size: 100% shares retained to harvest full target payout."
            )
            print(f"[{get_est_now_str()}] {t1_msg}")
            send_tg(t1_msg)

        # -------------------------------------------------------------
        # TIER 2: 35% OF TARGET (Stop Defense Only: Trail Stop to -0.20R Micro Risk)
        # -------------------------------------------------------------
        if curr_r >= t2_thresh_r and tier < 2:
            t2_sl = (entry - (0.20 * init_risk)) if is_long else (entry + (0.20 * init_risk))
            c.execute("UPDATE alerts SET partial_tier_done = 2, stop_loss = ? WHERE id = ?", (t2_sl, trade_id))
            conn.commit()
            tier = 2
            t['partial_tier_done'] = 2
            t['stop_loss'] = t2_sl
            curr_sl = t2_sl
            t2_msg = (
                f"🛡️ [GUARDIAN] TIER 2 HIT (35% Target): {sym} reaches +{curr_r:.2f}R (+{t2_thresh_r:.2f}R milestone)!\n"
                f"• Target Setup: +{setup_target_r:.2f}R\n"
                f"• Elastic Defense: Stop Loss trailed to ${t2_sl:.2f} (-0.20R micro risk).\n"
                f"• Position Size: 100% shares retained to harvest full target payout."
            )
            print(f"[{get_est_now_str()}] {t2_msg}")
            send_tg(t2_msg)

        # -------------------------------------------------------------
        # TIER 3: 50% OF TARGET (Stop Defense Only: Move Stop to Entry $0.00 Breakeven)
        # -------------------------------------------------------------
        if curr_r >= t3_thresh_r and tier < 3:
            c.execute("UPDATE alerts SET partial_tier_done = 3, stop_loss = ?, breakeven_set = 1 WHERE id = ?", (entry, trade_id))
            conn.commit()
            tier = 3
            t['partial_tier_done'] = 3
            t['stop_loss'] = entry
            t['breakeven_set'] = 1
            curr_sl = entry
            be_set = True
            t3_msg = (
                f"🛡️ [GUARDIAN] TIER 3 BREAKEVEN LOCK (50% Target): {sym} reaches +{curr_r:.2f}R (+{t3_thresh_r:.2f}R milestone)!\n"
                f"• Target Setup: +{setup_target_r:.2f}R\n"
                f"• Defense: Stop moved to Entry (${entry:.2f}). Dollar risk is now $0.00 (Free Trade)!\n"
                f"• Position Size: 100% shares running into high-yield targets."
            )
            print(f"[{get_est_now_str()}] {t3_msg}")
            send_tg(t3_msg)

        # -------------------------------------------------------------
        # TIER 4: 85% OF TARGET (Bank 50% Shares, Front-Run Resistance, Trail Stop)
        # -------------------------------------------------------------
        if curr_r >= t4_thresh_r and tier < 4:
            sell_qty = round(init_shares * 0.50, 5) if init_shares > 0 else 0.0
            if sell_qty > 0:
                try:
                    from public_executor import execute_exit_position
                    execute_exit_position(sym, quantity=sell_qty, direction=direction)
                except Exception as ex:
                    print(f"[{get_est_now_str()}] [Guardian] Tier 4 partial sell error for {sym}: {ex}")

            trail_locked_r = round(setup_target_r * 0.50, 2)
            t4_sl = (entry + (trail_locked_r * init_risk)) if is_long else (entry - (trail_locked_r * init_risk))
            c.execute("UPDATE alerts SET partial_tier_done = 4, stop_loss = ? WHERE id = ?", (t4_sl, trade_id))
            conn.commit()
            tier = 4
            t['partial_tier_done'] = 4
            t['stop_loss'] = t4_sl
            curr_sl = t4_sl
            t4_msg = (
                f"💰 [GUARDIAN] TIER 4 RESISTANCE HIT (85% Target): {sym} reaches +{curr_r:.2f}R (+{t4_thresh_r:.2f}R milestone)!\n"
                f"• Target Setup: +{setup_target_r:.2f}R (Front-running ceiling)\n"
                f"• Action: Banked 50% ({sell_qty} shares) at major target milestone!\n"
                f"• Defense: Trailing Stop locked at ${t4_sl:.2f} (+{trail_locked_r:+.2f}R guaranteed win on remainder)."
            )
            print(f"[{get_est_now_str()}] {t4_msg}")
            send_tg(t4_msg)

        # -------------------------------------------------------------
        # TIER 5: 100% OF TARGET (Bank 35% Shares, Total 85% Banked, Lock Trailing Stop at +85% Target)
        # -------------------------------------------------------------
        if curr_r >= t5_thresh_r and tier < 5:
            sell_qty = round(init_shares * 0.35, 5) if init_shares > 0 else 0.0
            if sell_qty > 0:
                try:
                    from public_executor import execute_exit_position
                    execute_exit_position(sym, quantity=sell_qty, direction=direction)
                except Exception as ex:
                    print(f"[{get_est_now_str()}] [Guardian] Tier 5 partial sell error for {sym}: {ex}")

            # Protect profits: Lock runner stop at +85% of target (never loosen back to $0.00 entry)
            trail_locked_r = round(setup_target_r * 0.85, 2)
            t5_sl = (entry + (trail_locked_r * init_risk)) if is_long else (entry - (trail_locked_r * init_risk))
            c.execute("""
                UPDATE alerts 
                SET partial_tier_done = 5, partial_exit_done = 1,
                    partial_exit_price = ?, partial_pnl_r = ?, stop_loss = ?, trailing_stop_price = ? 
                WHERE id = ?
            """, (price, round(curr_r, 2), t5_sl, t5_sl, trade_id))
            conn.commit()
            tier = 5
            t['partial_tier_done'] = 5
            t['partial_exit_done'] = 1
            t['stop_loss'] = t5_sl
            curr_sl = t5_sl
            t5_msg = (
                f"🚀 [GUARDIAN] TIER 5 FULL TARGET HIT (100%): {sym} reaches +{curr_r:.2f}R (+{t5_thresh_r:.2f}R target)!\n"
                f"• Action: Banked 35% ({sell_qty} shares, 85% total banked!).\n"
                f"• Runner: Final 15% moonbag stop locked at ${t5_sl:.2f} (+{trail_locked_r:+.2f}R) to protect gains into 3:58 PM EOD."
            )
            print(f"[{get_est_now_str()}] {t5_msg}")
            send_tg(t5_msg)

        # -------------------------------------------------------------
        # TIER 6: UNCAPPED 15% RUNNER (Trailing at +85% Target Level or Dynamic Peak Trail)
        # -------------------------------------------------------------
        if tier >= 5:
            min_runner_r = round(setup_target_r * 0.85, 2)
            target_trail_sl = (entry + (min_runner_r * init_risk)) if is_long else (entry - (min_runner_r * init_risk))
            
            # If price reached higher targets (> 100%), trail 0.35R behind peak
            if peak_r > setup_target_r:
                peak_trail_sl = (entry + ((peak_r - 0.35) * init_risk)) if is_long else (entry - ((peak_r - 0.35) * init_risk))
                desired_sl = max(target_trail_sl, peak_trail_sl) if is_long else min(target_trail_sl, peak_trail_sl)
            else:
                desired_sl = target_trail_sl

            # Safety: Ensure runner stop does not instantly stop out if price has temporarily pulled back before restart
            # Give at least 0.15R breathing room from current price
            if is_long:
                runner_sl = min(desired_sl, price - (0.15 * init_risk))
                runner_sl = max(entry, runner_sl)  # Never below breakeven
                if runner_sl > curr_sl or abs(curr_sl - entry) < 1e-4:
                    curr_sl = runner_sl
                    c.execute("UPDATE alerts SET stop_loss = ?, trailing_stop_price = ? WHERE id = ?", (runner_sl, runner_sl, trade_id))
                    conn.commit()
            else:
                runner_sl = max(desired_sl, price + (0.15 * init_risk))
                runner_sl = min(entry, runner_sl)  # Never above breakeven
                if runner_sl < curr_sl or abs(curr_sl - entry) < 1e-4:
                    curr_sl = runner_sl
                    c.execute("UPDATE alerts SET stop_loss = ?, trailing_stop_price = ? WHERE id = ?", (runner_sl, runner_sl, trade_id))
                    conn.commit()

            # Check if runner touched trailing stop
            is_trail_stopped = (price <= curr_sl) if is_long else (price >= curr_sl)
            if is_trail_stopped:
                try:
                    from public_executor import execute_exit_position
                    execute_exit_position(sym, direction=direction)
                except Exception as ex:
                    print(f"[{get_est_now_str()}] [Guardian] Runner exit error for {sym}: {ex}")

                final_r = round(curr_r, 2)
                c.execute("UPDATE alerts SET outcome = 'WIN', exit_price = ?, pnl_r = ? WHERE id = ?", (price, final_r, trade_id))
                conn.commit()
                try:
                    from trade_tracker import record_execution_close
                    record_execution_close(alert_id=trade_id, ticker=sym, exit_price=price, realized_r=final_r, mfe_r=peak_r, exit_reason='RUNNER_TRAIL_EXIT')
                except Exception:
                    pass
                try:
                    from ai_brain import record_frank_post_trade_learning
                    record_frank_post_trade_learning(sym, 'WIN', final_r, entry, price, tier, 'RUNNER_TRAIL_EXIT')
                except Exception:
                    pass
                runner_exit_msg = (
                    f"🎯 [GUARDIAN] RUNNER TRAIL STOP HIT: {sym} closed at ${price:.2f} (+{final_r:+.2f}R)!\n"
                    f"Position 100% closed. 85% banked in tiers, runner exited at +{final_r:+.2f}R."
                )
                print(f"[{get_est_now_str()}] {runner_exit_msg}")
                send_tg(runner_exit_msg)
                continue

        # -------------------------------------------------------------
        # STEP 4: STOP LOSS / TRAILING STOP EXIT (TIERS 0-4)
        # -------------------------------------------------------------
        if tier < 5:
            is_stopped = (price <= curr_sl) if is_long else (price >= curr_sl)
            if is_stopped:
                try:
                    from public_executor import execute_exit_position
                    execute_exit_position(sym, direction=direction)
                except Exception as ex:
                    print(f"[{get_est_now_str()}] [Guardian] Stop exit error for {sym}: {ex}")

                final_r = round(curr_r, 2)
                # V13 Fix: Only classify as WIN when realized price strictly beat entry (never label slipped breakeven losses as WIN!)
                realized_green = (price > entry) if is_long else (price < entry)
                if final_r > 0.03 and realized_green:
                    outcome = 'WIN'
                elif abs(final_r) <= 0.05:
                    outcome = 'BREAKEVEN'
                else:
                    outcome = 'LOSS'
                    try:
                        from frank_sector_guard import record_stop_event
                        record_stop_event(sym, price, final_r, tier)
                    except Exception as e_sec:
                        print(f"[{get_est_now_str()}] [Guardian] Sector Guard record stop error: {e_sec}")

                c.execute("""
                    UPDATE alerts 
                    SET outcome = ?, exit_price = ?, pnl_r = ?, ghost_status = 'MONITORING'
                    WHERE id = ?
                """, (outcome, price, final_r, trade_id))
                conn.commit()
                try:
                    from trade_tracker import record_execution_close
                    record_execution_close(alert_id=trade_id, ticker=sym, exit_price=price, realized_r=final_r, mfe_r=peak_r, exit_reason='STOP_EXIT')
                except Exception:
                    pass
                try:
                    from ai_brain import record_frank_post_trade_learning
                    record_frank_post_trade_learning(sym, outcome, final_r, entry, price, tier, 'STOP_EXIT')
                except Exception:
                    pass

                stop_msg = (
                    f"🛑 [GUARDIAN] POSITION EXITED: {sym} hit stop at ${price:.2f} ({outcome}, {final_r:+.2f}R).\n"
                    f"• Tier reached: {tier}/5. Remainder liquidated on Public.com."
                )
                print(f"[{get_est_now_str()}] {stop_msg}")
                send_tg(stop_msg)

    conn.commit()
    conn.close()

def guardian_loop():
    """Continuous 10-second monitoring daemon."""
    print(f"[{get_est_now_str()}] [Guardian] 10-Second Auto-Exit Guardian daemon started.")
    while True:
        try:
            run_guardian_cycle()
        except Exception as e:
            print(f"[{get_est_now_str()}] [Guardian] Error in cycle: {e}")

        try:
            import covered_call_guardian
            covered_call_guardian.run_covered_call_cycle()
        except Exception as e:
            print(f"[{get_est_now_str()}] [Guardian] Error in CC cycle: {e}")

        try:
            import auto_buyer
            auto_buyer.process_standby_queue()
        except Exception as e:
            print(f"[{get_est_now_str()}] [Guardian] Error in standby queue cycle: {e}")

        try:
            from frank_sector_guard import run_sector_radar_cycle
            run_sector_radar_cycle()
        except Exception as e:
            print(f"[{get_est_now_str()}] [Guardian] Error in Sector Radar cycle: {e}")

        try:
            from ai_brain import run_frank_trading_room_desk_cycle
            run_frank_trading_room_desk_cycle(force=False)
        except Exception as e:
            print(f"[{get_est_now_str()}] [Guardian] Error in Frank Desk cycle: {e}")

        time.sleep(10)

_GUARDIAN_THREAD = None

def start_guardian_daemon():
    """Starts the Guardian loop in a dedicated background thread."""
    global _GUARDIAN_THREAD
    if _GUARDIAN_THREAD is None or not _GUARDIAN_THREAD.is_alive():
        _GUARDIAN_THREAD = threading.Thread(target=guardian_loop, daemon=True)
        _GUARDIAN_THREAD.start()
        print(f"[{get_est_now_str()}] [Guardian] Auto-Exit Guardian thread launched.")

if __name__ == "__main__":
    start_guardian_daemon()
    while True:
        time.sleep(1)
