import sqlite3
import datetime
import os
import pandas as pd
try:
    import zoneinfo
    ET_TZ = zoneinfo.ZoneInfo("America/New_York")
except:
    ET_TZ = None

def get_est_now():
    if ET_TZ:
        return datetime.datetime.now(ET_TZ)
    return datetime.datetime.now()

DB_DIR = os.path.dirname(os.path.abspath(__file__))
from data_paths import DB_PATH, MODEL_PATH  # runtime state lives outside the git tree

def init_db():
    try:
        conn = sqlite3.connect(DB_PATH)
        cursor = conn.cursor()
        cursor.execute('''
            CREATE TABLE IF NOT EXISTS alerts (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                ticker TEXT,
                direction TEXT,
                entry_price REAL,
                stop_loss REAL,
                take_profit REAL,
                timeframe TEXT,
                regime TEXT,
                timestamp TEXT,
                outcome TEXT DEFAULT 'OPEN',
                exit_price REAL DEFAULT NULL,
                pnl_r REAL DEFAULT NULL
            )
        ''')
        # Institutional feature columns (ML toolbelt)
        new_cols = [
            ("pcr", "REAL"),
            ("sentiment", "TEXT"),
            ("bars_in_regime", "INTEGER DEFAULT 0"),
            ("vwap_distance", "REAL"),
            ("hour_of_day", "REAL"),
            ("spy_bullish", "INTEGER"),
            ("atr_expansion", "REAL"),
            ("bid_ask_ratio", "REAL"),
            ("spread_width_pct", "REAL"),
            ("implied_volatility", "REAL"),
            ("user_active", "INTEGER DEFAULT 0"),
            ("telegram_alerted", "INTEGER DEFAULT 0"),
            ("breakeven_set", "INTEGER DEFAULT 0"),
            ("model_version", "TEXT DEFAULT 'v1.0'"),
            ("ml_confidence", "REAL DEFAULT NULL"),
            ("initial_stop_loss", "REAL DEFAULT NULL"),
            ("effort_vs_result", "REAL DEFAULT 1.0"),
            ("test_vol_ratio", "REAL DEFAULT 1.0"),
            ("days_to_rebalance", "INTEGER DEFAULT 45"),
            ("is_triple_witching", "INTEGER DEFAULT 0"),
            ("dealer_gamma_regime", "INTEGER DEFAULT 0"),
            ("gamma_wall_dist_pct", "REAL DEFAULT 0.0"),
            ("moc_surge_score", "REAL DEFAULT 0.0"),
            ("institutional_block_ratio", "REAL DEFAULT 1.0"),
            ("ghost_status", "TEXT DEFAULT NULL"),
            ("ghost_outcome", "TEXT DEFAULT NULL"),
            ("ghost_exit_price", "REAL DEFAULT NULL"),
            ("ghost_pnl_r", "REAL DEFAULT NULL"),
            ("ghost_resolved_at", "TEXT DEFAULT NULL"),
            ("optimal_target_r", "REAL DEFAULT 1.15"),
            ("cvd_delta_ratio", "REAL DEFAULT 0.0"),
            ("rvol_tod", "REAL DEFAULT 1.0"),
            ("penetration_depth_pct", "REAL DEFAULT 0.0"),
            ("candle_clv", "REAL DEFAULT 0.70"),
            ("consumed_atr", "REAL DEFAULT 1.0"),
            ("st_volume_ratio", "REAL DEFAULT 1.0"),
            ("vpoc_distance_pct", "REAL DEFAULT 0.0"),
            ("mtf_atr_ratio", "REAL DEFAULT 1.0"),
            ("trend_exhaustion", "REAL DEFAULT 3.0"),
            ("vix_slope", "REAL DEFAULT 0.0"),
            ("rs_alpha", "REAL DEFAULT 0.0"),
            ("vwap_slope", "REAL DEFAULT 0.0"),
            ("orb_regime_code", "INTEGER DEFAULT 0"),
            ("atr_headroom", "REAL DEFAULT 0.50"),
            ("sector_ret_pct", "REAL DEFAULT 0.0"),
            ("sector_aligned", "INTEGER DEFAULT 1"),
        ]
        for col_name, col_type in new_cols:
            try: cursor.execute(f"ALTER TABLE alerts ADD COLUMN {col_name} {col_type}")
            except: pass
        conn.commit()
    except Exception as e:
        print(f"Error initializing database: {e}")
    finally:
        if 'conn' in locals():
            conn.close()

_cached_ml_model = None
_cached_ml_mtime = 0.0
def get_ml_model():
    global _cached_ml_model, _cached_ml_mtime
    try:
        import pickle
        if os.path.exists(MODEL_PATH):
            mtime = os.path.getmtime(MODEL_PATH)
            if _cached_ml_model is not None and mtime == _cached_ml_mtime:
                return _cached_ml_model
            with open(MODEL_PATH, "rb") as f:
                _cached_ml_model = pickle.load(f)
                _cached_ml_mtime = mtime
                return _cached_ml_model
    except Exception as e:
        print(f"Error loading wyckoff_model.pkl: {e}")
    return _cached_ml_model

def calculate_ml_confidence(bars_in_regime, vwap_distance, atr_expansion, hour_of_day, direction,
                            effort_vs_result=1.0, test_vol_ratio=1.0,
                            days_to_rebalance=45, is_triple_witching=0,
                            dealer_gamma_regime=0, gamma_wall_dist_pct=0.0,
                            moc_surge_score=0.0, institutional_block_ratio=1.0,
                            cvd_delta_ratio=0.0, rvol_tod=1.0,
                            penetration_depth_pct=0.0, candle_clv=0.70, consumed_atr=1.0,
                            st_volume_ratio=1.0, vpoc_distance_pct=0.0,
                            mtf_atr_ratio=1.0, trend_exhaustion=3.0,
                            vix_slope=0.0, rs_alpha=0.0, pcr=0.70,
                            vwap_slope=0.0, orb_regime_code=0,
                            atr_headroom=0.50,
                            sector_ret_pct=0.0, sector_aligned=1):
    """
    Computes real machine learning win probability (0.0 to 100.0%)
    using the trained Random Forest model.
    Evaluates institutional factors including:
    - Wyckoff VSA, Cumulative Volume Delta (CVD Delta Ratio) & Time-of-Day RVOL (RVOL-TOD)
    - Microstructure: Spring Penetration Depth (%), Candle Close CLV, Consumed Daily ATR Ratio
    - Order Flow: SOS Reclaim Volume Ratio, Intraday VPOC Distance (%)
    - Multi-Timeframe: MTF ATR Expansion Ratio, Pre-Spring Trend Exhaustion Score
    - Macro/Intermarket: Intraday VIX Velocity Slope (%), Relative Strength Alpha vs SPY (%)
    - Options Flow: Put/Call Ratio (Options Skew)
    - Algorithmic Trend Alignment: Intraday VWAP Slope (%)
    - Market Structure Balance: Opening Range Breakout (ORB) Locus Code
    - Daily Volatility Fuel: Daily ATR Headroom Remaining (%)
    - Sector Beta / Industry Alignment: Sector Intraday Return (%) & Directional Alignment Flag
    - Institutional Microstructure (Gamma Regimes, MOC Surges, Block Size, Rebalance Proximity)
    """
    model = get_ml_model()
    dir_num = 1 if (direction or "").upper() == "LONG" else 0
    b_reg = float(bars_in_regime or 0)
    v_dist = float(vwap_distance or 0.0)
    a_exp = float(atr_expansion or 1.0)
    h_day = float(hour_of_day or 10.0)
    evr = float(effort_vs_result if effort_vs_result is not None else 1.0)
    tvr = float(test_vol_ratio if test_vol_ratio is not None else 1.0)
    d_reb = int(days_to_rebalance if days_to_rebalance is not None else 45)
    i_tw = int(is_triple_witching if is_triple_witching is not None else 0)
    d_gam = int(dealer_gamma_regime if dealer_gamma_regime is not None else 0)
    g_dist = float(gamma_wall_dist_pct if gamma_wall_dist_pct is not None else 0.0)
    m_moc = float(moc_surge_score if moc_surge_score is not None else 0.0)
    i_blk = float(institutional_block_ratio if institutional_block_ratio is not None else 1.0)
    c_delta = float(cvd_delta_ratio if cvd_delta_ratio is not None else 0.0)
    r_tod = float(rvol_tod if rvol_tod is not None else 1.0)
    p_depth = float(penetration_depth_pct if penetration_depth_pct is not None else 0.0)
    c_clv = float(candle_clv if candle_clv is not None else 0.70)
    c_atr = float(consumed_atr if consumed_atr is not None else 1.0)
    s_vol = float(st_volume_ratio if st_volume_ratio is not None else 1.0)
    vp_dist = float(vpoc_distance_pct if vpoc_distance_pct is not None else 0.0)
    m_atr = float(mtf_atr_ratio if mtf_atr_ratio is not None else 1.0)
    t_ex = float(trend_exhaustion if trend_exhaustion is not None else 3.0)
    v_slope = float(vix_slope if vix_slope is not None else 0.0)
    r_alpha = float(rs_alpha if rs_alpha is not None else 0.0)
    p_cr = float(pcr if pcr is not None else 0.70)
    vw_slp = float(vwap_slope if vwap_slope is not None else 0.0)
    o_reg = int(orb_regime_code if orb_regime_code is not None else 0)
    a_head = float(atr_headroom if atr_headroom is not None else 0.50)
    s_ret = float(sector_ret_pct if sector_ret_pct is not None else 0.0)
    s_align = int(sector_aligned if sector_aligned is not None else 1)

    if model is not None:
        try:
            import pandas as pd
            feat_dict = {
                'bars_in_regime': b_reg,
                'vwap_distance': v_dist,
                'atr_expansion': a_exp,
                'effort_vs_result': evr,
                'test_vol_ratio': tvr,
                'pcr': p_cr,
                'days_to_rebalance': d_reb,
                'is_triple_witching': i_tw,
                'dealer_gamma_regime': d_gam,
                'gamma_wall_dist_pct': g_dist,
                'moc_surge_score': m_moc,
                'institutional_block_ratio': i_blk,
                'cvd_delta_ratio': c_delta,
                'rvol_tod': r_tod,
                'penetration_depth_pct': p_depth,
                'candle_clv': c_clv,
                'consumed_atr': c_atr,
                'st_volume_ratio': s_vol,
                'vpoc_distance_pct': vp_dist,
                'mtf_atr_ratio': m_atr,
                'trend_exhaustion': t_ex,
                'vix_slope': v_slope,
                'rs_alpha': r_alpha,
                'vwap_slope': vw_slp,
                'orb_regime_code': o_reg,
                'atr_headroom': a_head,
                'sector_ret_pct': s_ret,
                'sector_aligned': s_align,
                'hour_of_day': h_day,
                'dir_num': dir_num
            }
            active_model = model
            if dir_num == 1 and getattr(model, 'model_long', None) is not None:
                active_model = model.model_long
            elif dir_num == 0 and getattr(model, 'model_short', None) is not None:
                active_model = model.model_short

            if hasattr(active_model, 'feature_names_in_'):
                features = pd.DataFrame([{col: feat_dict.get(col, 0.0) for col in active_model.feature_names_in_}])
            else:
                features = pd.DataFrame([feat_dict])

            # V13 Expected-R Regressor support: 50.0% = 0.00R breakeven, 60.0% = +0.20R, 75.0% = +0.50R
            if hasattr(active_model, 'predict_proba'):
                prob = active_model.predict_proba(features)[0][1] * 100.0
                return round(float(prob), 1)
            else:
                pred_r = float(active_model.predict(features)[0])
                mapped_score = max(5.0, min(95.0, 50.0 + pred_r * 50.0))
                return round(mapped_score, 1)
        except Exception as e:
            print(f"ML scoring error: {e}")

    # Fallback to calibrated heuristic if model file not available
    score = 50.0 + min(35.0, b_reg * 1.5) + (5.0 if abs(v_dist) > 0.5 else 0.0)
    return round(min(98.0, max(25.0, score)), 1)

def get_active_model_version():
    try:
        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        c.execute("SELECT version FROM ml_model_history WHERE status = 'ACTIVE' ORDER BY id DESC LIMIT 1")
        row = c.fetchone()
        conn.close()
        return row[0] if row else 'v1.1'
    except:
        return 'v1.1'

def ensure_executions_ledger():
    try:
        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        c.execute("""
            CREATE TABLE IF NOT EXISTS executions_ledger (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                alert_id INTEGER,
                order_uuid TEXT,
                ticker TEXT NOT NULL,
                sleeve TEXT DEFAULT 'INTRADAY_5M',
                timeframe TEXT DEFAULT '5m',
                direction TEXT DEFAULT 'LONG',
                entry_ts TEXT,
                exit_ts TEXT,
                entry_price REAL,
                exit_price REAL,
                shares REAL,
                notional_dlr REAL,
                planned_sl REAL,
                planned_tp REAL,
                risk_dlr REAL,
                realized_pnl_dlr REAL,
                realized_r REAL,
                mfe_r REAL,
                mae_r REAL,
                ml_pred_r REAL,
                ml_confidence REAL,
                exit_reason TEXT,
                status TEXT DEFAULT 'OPEN'
            )
        """)
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"[Tracker] executions_ledger init notice: {e}")


def record_execution_open(alert_id, order_uuid, ticker, sleeve, timeframe, entry_price, shares, notional_dlr,
                          planned_sl, planned_tp, risk_dlr, ml_confidence=None, ml_pred_r=None):
    ensure_executions_ledger()
    try:
        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        c.execute("""
            INSERT INTO executions_ledger
            (alert_id, order_uuid, ticker, sleeve, timeframe, direction, entry_ts, entry_price, shares,
             notional_dlr, planned_sl, planned_tp, risk_dlr, ml_confidence, ml_pred_r, status)
            VALUES (?, ?, ?, ?, ?, 'LONG', ?, ?, ?, ?, ?, ?, ?, ?, ?, 'OPEN')
        """, (alert_id, str(order_uuid or ''), ticker.upper(), sleeve, timeframe, get_est_now().isoformat(),
              entry_price, shares, notional_dlr, planned_sl, planned_tp, risk_dlr, ml_confidence, ml_pred_r))
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"[Tracker] record_execution_open error: {e}")


def record_execution_close(alert_id=None, ticker=None, exit_price=None, realized_r=None, mfe_r=None, exit_reason="EXIT"):
    ensure_executions_ledger()
    try:
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        c = conn.cursor()
        row = None
        if alert_id:
            row = c.execute("SELECT * FROM executions_ledger WHERE alert_id = ? AND status = 'OPEN' ORDER BY id DESC LIMIT 1", (alert_id,)).fetchone()
        if not row and ticker:
            row = c.execute("SELECT * FROM executions_ledger WHERE ticker = ? AND status = 'OPEN' ORDER BY id DESC LIMIT 1", (ticker.upper(),)).fetchone()
        if row:
            ep = float(row["entry_price"] or 0.0)
            sh = float(row["shares"] or 0.0)
            xp = float(exit_price or ep)
            pnl_dlr = round((xp - ep) * sh, 2) if (ep > 0 and sh > 0) else None
            c.execute("""
                UPDATE executions_ledger
                SET exit_ts = ?, exit_price = ?, realized_pnl_dlr = ?, realized_r = ?, mfe_r = COALESCE(?, mfe_r),
                    exit_reason = ?, status = 'CLOSED'
                WHERE id = ?
            """, (get_est_now().isoformat(), xp, pnl_dlr, realized_r, mfe_r, exit_reason, row["id"]))
            conn.commit()
        conn.close()
    except Exception as e:
        print(f"[Tracker] record_execution_close error: {e}")


def log_alert(ticker, direction, entry_price, stop_loss, take_profit, regime,
              timeframe='5m', pcr=None, sentiment=None, bars_in_regime=0,
              vwap_distance=None, hour_of_day=None, spy_bullish=None, atr_expansion=None,
              bid_ask_ratio=None, spread_width_pct=None, implied_volatility=None, model_version=None,
              ml_confidence=None, effort_vs_result=None, test_vol_ratio=None,
              days_to_rebalance=None, is_triple_witching=None, dealer_gamma_regime=None,
              gamma_wall_dist_pct=None, moc_surge_score=None, institutional_block_ratio=None,
              optimal_target_r=None, cvd_delta_ratio=None, rvol_tod=None,
              penetration_depth_pct=None, candle_clv=None, consumed_atr=None,
              st_volume_ratio=None, vpoc_distance_pct=None,
              mtf_atr_ratio=None, trend_exhaustion=None,
              vix_slope=None, rs_alpha=None,
              vwap_slope=None, orb_regime_code=None,
              atr_headroom=None,
              sector_ret_pct=None, sector_aligned=None):
    try:
        conn = sqlite3.connect(DB_PATH)
        cursor = conn.cursor()
        now_dt = get_est_now()
        timestamp = now_dt.isoformat()

        # V13 Deduplication Guard: Never log duplicate same-candle signals (prevents OOB accuracy inflation)
        dedup_mins = {'1m': 1, '5m': 4, '15m': 14, '1h': 55, '1d': 720}.get(str(timeframe).lower(), 4)
        cutoff_iso = (now_dt - datetime.timedelta(minutes=dedup_mins)).isoformat()
        existing = cursor.execute(
            "SELECT id FROM alerts WHERE ticker = ? AND timeframe = ? AND direction = ? AND timestamp >= ? ORDER BY id DESC LIMIT 1",
            (ticker, timeframe, direction, cutoff_iso)
        ).fetchone()
        if existing:
            return existing[0]

        active_version = model_version or get_active_model_version()
        cursor.execute('''
            INSERT INTO alerts (ticker, direction, entry_price, stop_loss, take_profit, regime,
                                timestamp, pcr, sentiment, timeframe, bars_in_regime,
                                vwap_distance, hour_of_day, spy_bullish, atr_expansion,
                                bid_ask_ratio, spread_width_pct, implied_volatility, model_version, ml_confidence,
                                initial_stop_loss, effort_vs_result, test_vol_ratio,
                                days_to_rebalance, is_triple_witching, dealer_gamma_regime,
                                gamma_wall_dist_pct, moc_surge_score, institutional_block_ratio,
                                optimal_target_r, cvd_delta_ratio, rvol_tod,
                                penetration_depth_pct, candle_clv, consumed_atr,
                                st_volume_ratio, vpoc_distance_pct,
                                mtf_atr_ratio, trend_exhaustion,
                                vix_slope, rs_alpha,
                                vwap_slope, orb_regime_code, atr_headroom,
                                sector_ret_pct, sector_aligned)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''', (ticker, direction, entry_price, stop_loss, take_profit, regime,
              timestamp, pcr, sentiment, timeframe, bars_in_regime,
              vwap_distance, hour_of_day, 1 if spy_bullish else 0 if spy_bullish is not None else None,
              atr_expansion, bid_ask_ratio, spread_width_pct, implied_volatility, active_version, ml_confidence,
              stop_loss, effort_vs_result if effort_vs_result is not None else 1.0, test_vol_ratio if test_vol_ratio is not None else 1.0,
              days_to_rebalance if days_to_rebalance is not None else 45,
              is_triple_witching if is_triple_witching is not None else 0,
              dealer_gamma_regime if dealer_gamma_regime is not None else 0,
              gamma_wall_dist_pct if gamma_wall_dist_pct is not None else 0.0,
              moc_surge_score if moc_surge_score is not None else 0.0,
              institutional_block_ratio if institutional_block_ratio is not None else 1.0,
              optimal_target_r if optimal_target_r is not None else 1.15,
              cvd_delta_ratio if cvd_delta_ratio is not None else 0.0,
              rvol_tod if rvol_tod is not None else 1.0,
              penetration_depth_pct if penetration_depth_pct is not None else 0.0,
              candle_clv if candle_clv is not None else 0.70,
              consumed_atr if consumed_atr is not None else 1.0,
              st_volume_ratio if st_volume_ratio is not None else 1.0,
              vpoc_distance_pct if vpoc_distance_pct is not None else 0.0,
              mtf_atr_ratio if mtf_atr_ratio is not None else 1.0,
              trend_exhaustion if trend_exhaustion is not None else 3.0,
              vix_slope if vix_slope is not None else 0.0,
              rs_alpha if rs_alpha is not None else 0.0,
              vwap_slope if vwap_slope is not None else 0.0,
              orb_regime_code if orb_regime_code is not None else 0,
              atr_headroom if atr_headroom is not None else 0.50,
              sector_ret_pct if sector_ret_pct is not None else 0.0,
              sector_aligned if sector_aligned is not None else 1))
        conn.commit()
        last_id = cursor.lastrowid
        return last_id
    except Exception as e:
        print(f"Error logging alert: {e}")
        return None
    finally:
        if 'conn' in locals():
            conn.close()

def get_latest_price(ticker):
    try:
        from public_executor import get_live_prices
        lp = get_live_prices([ticker])
        if lp and lp.get(ticker):
            return float(lp[ticker])
    except Exception:
        pass
    try:
        from data_feed_public import get_public_bars_sync
        data = get_public_bars_sync(ticker, "5m")
        if data is not None and not data.empty:
            return float(data['Close'].iloc[-1])
    except Exception as e:
        print(f"Error fetching price for {ticker}: {e}")
    return None

def check_open_trades():
    closed_trades = []
    try:
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM alerts WHERE outcome = 'OPEN' AND (user_active = 0 OR user_active IS NULL)")
        open_trades = [dict(r) for r in cursor.fetchall()]
        if not open_trades:
            return closed_trades
            
        unique_tickers = list(set(trade['ticker'] for trade in open_trades if trade.get('ticker')))
        prices = {}
        try:
            from public_executor import get_live_prices
            prices = get_live_prices(unique_tickers) or {}
        except Exception as e:
            print(f"Public.com batch price notice: {e}")

        missing_tickers = [s for s in unique_tickers if s not in prices or not prices[s]]
        if missing_tickers:
            try:
                from data_feed_public import get_public_bars_sync
                for sym in missing_tickers:
                    df = get_public_bars_sync(sym, "5m")
                    if df is not None and not df.empty:
                        prices[sym] = float(df['Close'].iloc[-1])
            except Exception as e:
                print(f"Batch price fallback notice: {e}")

        for trade in open_trades:
            trade_id = trade['id']
            ticker = trade['ticker']
            direction = (trade.get('direction') or 'LONG').upper()
            entry_price = float(trade.get('entry_price') or 0.0)
            stop_loss = float(trade.get('stop_loss') or 0.0)
            take_profit = float(trade.get('take_profit') or 0.0)
            
            price = prices.get(ticker) or get_latest_price(ticker)
            if price is None:
                continue
                
            outcome = 'OPEN'
            exit_price = None
            pnl_r = None
            
            if direction == 'LONG':
                if price >= take_profit:
                    outcome = 'WIN'
                    exit_price = price
                elif price <= stop_loss:
                    outcome = 'LOSS'
                    exit_price = price
            elif direction == 'SHORT':
                if price <= take_profit:
                    outcome = 'WIN'
                    exit_price = price
                elif price >= stop_loss:
                    outcome = 'LOSS'
                    exit_price = price

            # --- EOD Session Flatten for Paper Day Trades (1m, 5m, 15m) & 7-Day Time Stop for 1D Swings ---
            if outcome == 'OPEN' and trade.get('user_active') != 1:
                tf_lower = str(trade.get('timeframe', '5m')).lower()
                now_est = get_est_now()
                now_t = now_est.time()
                ts_str = str(trade.get('timestamp') or '')[:10]
                today_str = now_est.strftime('%Y-%m-%d')
                is_prior_day = bool(ts_str and len(ts_str) == 10 and ts_str < today_str)
                if tf_lower in ['1m', '5m', '15m'] and (now_t >= datetime.time(15, 55) or is_prior_day):
                    outcome = 'EOD_RESOLVE'
                    exit_price = price
                elif tf_lower == '1d' and ts_str and len(ts_str) == 10:
                    try:
                        age_days = (now_est.date() - datetime.date.fromisoformat(ts_str)).days
                        if age_days >= 9:  # ~7 trading days max hold
                            outcome = 'EOD_RESOLVE'
                            exit_price = price
                    except Exception:
                        pass

            # --- Feature 1: Breakeven Stop Ratchet (+0.75R) ---
            if outcome == 'OPEN':
                b_set = trade.get('breakeven_set', 0)
                if not b_set:
                    init_sl = trade.get('initial_stop_loss')
                    init_risk = abs(entry_price - (init_sl or stop_loss))
                    if init_risk <= 0.0001:
                        init_risk = abs(take_profit - entry_price) / 1.5 if abs(take_profit - entry_price) > 0 else 0.01
                    curr_gain = (price - entry_price) if direction == 'LONG' else (entry_price - price)
                    curr_r = (curr_gain / init_risk) if init_risk > 0 else 0
                    if curr_r >= 0.75:
                        cursor.execute("UPDATE alerts SET stop_loss = ?, breakeven_set = 1 WHERE id = ?", (entry_price, trade_id))
                        conn.commit()
                        trade['breakeven_set'] = 1
                        trade['stop_loss'] = entry_price
                        closed_trades.append({
                            'id': trade_id,
                            'ticker': ticker,
                            'direction': direction,
                            'entry_price': entry_price,
                            'current_r': curr_r,
                            'is_breakeven': True,
                            'outcome': 'BREAKEVEN_SET',
                            'user_active': trade.get('user_active', 0),
                            'telegram_alerted': trade.get('telegram_alerted', 0),
                            'timeframe': trade.get('timeframe', '5m')
                        })
                    
            if outcome != 'OPEN':
                b_set = trade.get('breakeven_set', 0)
                is_be_level = abs(stop_loss - entry_price) < 0.001

                # Derive initial risk safely so pnl_r never divides by 0 or collapses to 0 on WIN
                init_sl = trade.get('initial_stop_loss')
                if not init_sl or abs(init_sl - entry_price) < 0.001:
                    init_risk = abs(take_profit - entry_price) / 1.5 if abs(take_profit - entry_price) > 0 else 0.01
                else:
                    init_risk = abs(entry_price - init_sl)
                if init_risk <= 0.0001:
                    init_risk = max(0.01, abs(entry_price * 0.01))

                # V13 Fix: Compute true signed realized R (no -1.10R loss-capping bias, no dropping 44% EOD trades!)
                signed_gain = (exit_price - entry_price) if direction == 'LONG' else (entry_price - exit_price)
                signed_r = round(signed_gain / init_risk, 2)

                ghost_stat = None
                if outcome == 'EOD_RESOLVE':
                    pnl_r = signed_r
                    outcome = 'WIN' if signed_r > 0.05 else ('LOSS' if signed_r < -0.05 else 'BREAKEVEN')
                    ghost_stat = 'EOD_PAPER_FLATTEN'
                elif (b_set or is_be_level) and outcome == 'LOSS' and abs(signed_r) <= 0.06:
                    outcome = 'BREAKEVEN'
                    pnl_r = round(signed_r, 2)
                    ghost_stat = 'MONITORING'
                else:
                    pnl_r = signed_r
                    outcome = 'WIN' if signed_r > 0.05 else ('LOSS' if signed_r < -0.05 else 'BREAKEVEN')
                    
                if ghost_stat:
                    cursor.execute('''
                        UPDATE alerts
                        SET outcome = ?, exit_price = ?, pnl_r = ?, ghost_status = ?
                        WHERE id = ?
                    ''', (outcome, exit_price, pnl_r, ghost_stat, trade_id))
                else:
                    cursor.execute('''
                        UPDATE alerts
                        SET outcome = ?, exit_price = ?, pnl_r = ?
                        WHERE id = ?
                    ''', (outcome, exit_price, pnl_r, trade_id))
                conn.commit()
                
                closed_trades.append({
                    'id': trade_id,
                    'ticker': ticker,
                    'direction': direction,
                    'entry_price': entry_price,
                    'exit_price': exit_price,
                    'outcome': outcome,
                    'pnl_r': pnl_r,
                    'user_active': trade.get('user_active', 0),
                    'telegram_alerted': trade.get('telegram_alerted', 0),
                    'timeframe': trade.get('timeframe', '5m')
                })
                
    except Exception as e:
        print(f"Error checking open trades: {e}")
    finally:
        if 'conn' in locals():
            conn.close()
            
    if closed_trades:
        has_exit = any(t.get('outcome') in ['WIN', 'LOSS', 'BREAKEVEN'] for t in closed_trades)
        if has_exit:
            update_realized_version_stats()
            
    # Always check open ghost trades in shadow mode
    try:
        check_ghost_trades()
    except Exception as e:
        print(f"Error during ghost trade check: {e}")

    return closed_trades

def check_ghost_trades():
    """
    Monitors Breakeven 'Ghost' trades in shadow mode to determine counterfactual outcomes:
    - Did the trade subsequently hit original Take Profit? ('WOULD_BE_WIN')
    - Did the trade subsequently hit original Stop Loss? ('WOULD_BE_LOSS')
    - Did it expire at market close (4:00 PM EST) without touching either? ('STALLED')
    """
    resolved_ghosts = []
    try:
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM alerts WHERE ghost_status = 'MONITORING'")
        ghosts = [dict(r) for r in cursor.fetchall()]
        if not ghosts:
            return resolved_ghosts

        now = get_est_now()
        is_after_market = (now.hour >= 16) if hasattr(now, 'hour') else False

        unique_tickers = list(set(g['ticker'] for g in ghosts if g.get('ticker')))
        prices = {}
        try:
            from public_executor import get_live_prices
            prices = get_live_prices(unique_tickers) or {}
        except Exception as e:
            print(f"Public.com ghost price notice: {e}")

        missing_ghosts = [s for s in unique_tickers if s not in prices or not prices[s]]
        if missing_ghosts:
            try:
                from data_feed_public import get_public_bars_sync
                for sym in missing_ghosts:
                    df = get_public_bars_sync(sym, "5m")
                    if df is not None and not df.empty:
                        prices[sym] = float(df['Close'].iloc[-1])
            except Exception as e:
                print(f"Batch ghost price fallback notice: {e}")

        for g in ghosts:
            g_id = g['id']
            ticker = g['ticker']
            direction = g['direction'].upper()
            entry_price = float(g['entry_price'] or 0.0)
            tp = float(g['take_profit'] or 0.0)
            init_sl = float(g['initial_stop_loss'] or g['stop_loss'] or 0.0)
            init_risk = abs(entry_price - init_sl)
            if init_risk <= 0.0001:
                init_risk = abs(tp - entry_price) / 1.5 if abs(tp - entry_price) > 0 else 0.01

            price = prices.get(ticker) or get_latest_price(ticker)
            if price is None:
                continue

            ghost_outcome = None
            ghost_status = None
            ghost_exit = price
            ghost_pnl_r = 0.0

            if direction == 'LONG':
                if price >= tp:
                    ghost_status = 'HIT_TP'
                    ghost_outcome = 'WOULD_BE_WIN'
                    ghost_exit = tp
                    ghost_pnl_r = round(abs(tp - entry_price) / init_risk, 2)
                elif price <= init_sl:
                    ghost_status = 'HIT_SL'
                    ghost_outcome = 'WOULD_BE_LOSS'
                    ghost_exit = init_sl
                    ghost_pnl_r = -1.0
                elif is_after_market:
                    ghost_status = 'EXPIRED_MOC'
                    ghost_outcome = 'STALLED'
                    ghost_exit = price
                    ghost_pnl_r = round((price - entry_price) / init_risk, 2)
            else:  # SHORT
                if price <= tp:
                    ghost_status = 'HIT_TP'
                    ghost_outcome = 'WOULD_BE_WIN'
                    ghost_exit = tp
                    ghost_pnl_r = round(abs(entry_price - tp) / init_risk, 2)
                elif price >= init_sl:
                    ghost_status = 'HIT_SL'
                    ghost_outcome = 'WOULD_BE_LOSS'
                    ghost_exit = init_sl
                    ghost_pnl_r = -1.0
                elif is_after_market:
                    ghost_status = 'EXPIRED_MOC'
                    ghost_outcome = 'STALLED'
                    ghost_exit = price
                    ghost_pnl_r = round((entry_price - price) / init_risk, 2)

            if ghost_status:
                res_time = now.isoformat()
                cursor.execute("""
                    UPDATE alerts
                    SET ghost_status = ?, ghost_outcome = ?, ghost_exit_price = ?, ghost_pnl_r = ?, ghost_resolved_at = ?
                    WHERE id = ?
                """, (ghost_status, ghost_outcome, ghost_exit, ghost_pnl_r, res_time, g_id))
                conn.commit()
                resolved_ghosts.append({
                    'id': g_id,
                    'ticker': ticker,
                    'direction': direction,
                    'ghost_status': ghost_status,
                    'ghost_outcome': ghost_outcome,
                    'ghost_pnl_r': ghost_pnl_r
                })

    except Exception as e:
        print(f"Error checking ghost trades: {e}")
    finally:
        if 'conn' in locals():
            conn.close()
    return resolved_ghosts

def get_ghost_summary():
    """Returns aggregated counterfactual telemetry for all breakeven ghost trades."""
    try:
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        c = conn.cursor()
        c.execute("""
            SELECT 
                COUNT(id) as total_scratches,
                SUM(CASE WHEN ghost_outcome = 'WOULD_BE_WIN' THEN 1 ELSE 0 END) as would_be_wins,
                SUM(CASE WHEN ghost_outcome = 'WOULD_BE_LOSS' THEN 1 ELSE 0 END) as would_be_losses,
                SUM(CASE WHEN ghost_outcome = 'STALLED' THEN 1 ELSE 0 END) as stalled_saved,
                SUM(CASE WHEN ghost_status = 'MONITORING' THEN 1 ELSE 0 END) as active_ghosts,
                COALESCE(SUM(ghost_pnl_r), 0.0) as ghost_net_r
            FROM alerts
            WHERE outcome = 'BREAKEVEN'
        """)
        row = dict(c.fetchone() or {})
        conn.close()
        return row
    except Exception as e:
        print(f"Error fetching ghost summary: {e}")
        return {
            'total_scratches': 0, 'would_be_wins': 0, 'would_be_losses': 0,
            'stalled_saved': 0, 'active_ghosts': 0, 'ghost_net_r': 0.0
        }

def update_realized_version_stats():
    """Recalculate realized out-of-sample metrics for model versions in ml_model_history."""
    try:
        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        c.execute("""
            SELECT model_version, 
                   COUNT(*) as total_trades,
                   SUM(CASE WHEN outcome = 'WIN' THEN 1 ELSE 0 END) as wins,
                   SUM(pnl_r) as net_r,
                   AVG(pnl_r) as avg_r
            FROM alerts
            WHERE outcome IN ('WIN', 'LOSS', 'BREAKEVEN')
            GROUP BY model_version
        """)
        rows = c.fetchall()
        for version, total, wins, net_r, avg_r in rows:
            if not version:
                continue
            wr = (wins / total * 100.0) if total > 0 else 0.0
            net_r = net_r if net_r is not None else 0.0
            avg_r = avg_r if avg_r is not None else 0.0
            c.execute("""
                UPDATE ml_model_history
                SET realized_trades = ?, realized_win_rate = ?, realized_net_r = ?, realized_avg_r = ?
                WHERE version = ?
            """, (total, round(wr, 1), round(net_r, 2), round(avg_r, 2), version))
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"Error updating realized version stats: {e}")

def get_model_version_stats():
    """Returns list of version history records."""
    try:
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        c = conn.cursor()
        c.execute("SELECT * FROM ml_model_history ORDER BY id DESC")
        rows = c.fetchall()
        conn.close()
        return [dict(r) for r in rows]
    except Exception as e:
        print(f"Error fetching model version stats: {e}")
        return []

def get_stats(model_version=None):
    stats = {
        'total_trades': 0,
        'wins': 0,
        'losses': 0,
        'breakevens': 0,
        'open_count': 0,
        'win_rate': 0.0,
        'directional_win_rate': 0.0,
        'avg_pnl_r': 0.0,
        'net_pnl_r': 0.0,
        'best_trade': None,
        'worst_trade': None
    }
    
    try:
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        
        where_v = " WHERE model_version = ?" if model_version else ""
        params = (model_version,) if model_version else ()
        
        cursor.execute(f"SELECT COUNT(*) as count FROM alerts{where_v}", params)
        stats['total_trades'] = cursor.fetchone()['count']
        
        w_clause = f"WHERE outcome = 'WIN' AND model_version = ?" if model_version else "WHERE outcome = 'WIN'"
        cursor.execute(f"SELECT COUNT(*) as count FROM alerts {w_clause}", params)
        stats['wins'] = cursor.fetchone()['count']
        
        l_clause = f"WHERE outcome = 'LOSS' AND model_version = ?" if model_version else "WHERE outcome = 'LOSS'"
        cursor.execute(f"SELECT COUNT(*) as count FROM alerts {l_clause}", params)
        stats['losses'] = cursor.fetchone()['count']

        be_clause = f"WHERE outcome = 'BREAKEVEN' AND model_version = ?" if model_version else "WHERE outcome = 'BREAKEVEN'"
        cursor.execute(f"SELECT COUNT(*) as count FROM alerts {be_clause}", params)
        stats['breakevens'] = cursor.fetchone()['count']
        
        o_clause = f"WHERE outcome = 'OPEN' AND model_version = ?" if model_version else "WHERE outcome = 'OPEN'"
        cursor.execute(f"SELECT COUNT(*) as count FROM alerts {o_clause}", params)
        stats['open_count'] = cursor.fetchone()['count']
        
        decisive_count = stats['wins'] + stats['losses']
        total_closed = decisive_count + stats['breakevens']
        if total_closed > 0:
            stats['win_rate'] = (stats['wins'] / total_closed) * 100
        if decisive_count > 0:
            stats['directional_win_rate'] = (stats['wins'] / decisive_count) * 100
            
            pnl_clause = f"WHERE pnl_r IS NOT NULL AND model_version = ?" if model_version else "WHERE pnl_r IS NOT NULL"
            cursor.execute(f"SELECT AVG(pnl_r) as avg_pnl, SUM(pnl_r) as net_pnl FROM alerts {pnl_clause}", params)
            pnl_row = cursor.fetchone()
            if pnl_row['avg_pnl'] is not None:
                stats['avg_pnl_r'] = pnl_row['avg_pnl']
            if pnl_row['net_pnl'] is not None:
                stats['net_pnl_r'] = pnl_row['net_pnl']
                
            cursor.execute(f"SELECT ticker, pnl_r FROM alerts {pnl_clause} ORDER BY pnl_r DESC LIMIT 1", params)
            best_row = cursor.fetchone()
            if best_row:
                stats['best_trade'] = f"{best_row['ticker']} ({best_row['pnl_r']:.2f}R)"
                
            cursor.execute(f"SELECT ticker, pnl_r FROM alerts {pnl_clause} ORDER BY pnl_r ASC LIMIT 1", params)
            worst_row = cursor.fetchone()
            if worst_row:
                stats['worst_trade'] = f"{worst_row['ticker']} ({worst_row['pnl_r']:.2f}R)"
                
    except Exception as e:
        print(f"Error getting stats: {e}")
    finally:
        if 'conn' in locals():
            conn.close()
            
    return stats

def get_recent_trades(n=20):
    trades = []
    try:
        conn = sqlite3.connect(DB_PATH)
        conn.row_factory = sqlite3.Row
        cursor = conn.cursor()
        cursor.execute("SELECT * FROM alerts ORDER BY id DESC LIMIT ?", (n,))
        rows = cursor.fetchall()
        for row in rows:
            trades.append(dict(row))
    except Exception as e:
        print(f"Error getting recent trades: {e}")
    finally:
        if 'conn' in locals():
            conn.close()
    return trades

def has_open_alerted_trade(ticker, timeframe=None):
    """
    Feature 2: Duplicate Lock.
    Returns True if this ticker already has an active OPEN alert on Telegram from TODAY'S session.
    """
    try:
        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        today_prefix = datetime.datetime.now().strftime("%Y-%m-%d")
        if timeframe:
            c.execute("SELECT COUNT(*) FROM alerts WHERE ticker = ? AND timeframe = ? AND outcome = 'OPEN' AND telegram_alerted = 1 AND timestamp >= ?", (ticker, timeframe, today_prefix))
        else:
            c.execute("SELECT COUNT(*) FROM alerts WHERE ticker = ? AND outcome = 'OPEN' AND telegram_alerted = 1 AND timestamp >= ?", (ticker, today_prefix))
        cnt = c.fetchone()[0]
        conn.close()
        return cnt > 0
    except:
        return False

def has_open_trade(ticker, timeframe=None):
    """
    Checks if any active OPEN record exists for this ticker and timeframe from TODAY'S session,
    OR if a live broker position (user_active = 1) is already open for this ticker on ANY timeframe.
    Prevents cross-timeframe phantom duplicate positions while routing valid retests to Second Spring.
    """
    try:
        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        today_prefix = datetime.datetime.now().strftime("%Y-%m-%d")
        # 1. Cross-timeframe live position lock: if ticker is actively held in broker (user_active=1), always return True
        c.execute("SELECT COUNT(*) FROM alerts WHERE UPPER(ticker) = ? AND outcome = 'OPEN' AND user_active = 1", (ticker.upper(),))
        if (c.fetchone() or (0,))[0] > 0:
            conn.close()
            return True
        # 2. Same-timeframe paper alert check from today
        if timeframe:
            c.execute("SELECT COUNT(*) FROM alerts WHERE ticker = ? AND timeframe = ? AND outcome = 'OPEN' AND timestamp >= ?", (ticker, timeframe, today_prefix))
        else:
            c.execute("SELECT COUNT(*) FROM alerts WHERE ticker = ? AND outcome = 'OPEN' AND timestamp >= ?", (ticker, today_prefix))
        cnt = c.fetchone()[0]
        conn.close()
        return cnt > 0
    except:
        return False

def mark_trade_alerted(trade_id):
    """
    Marks that a trade was broadcast to Telegram.
    """
    if not trade_id: return
    try:
        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        c.execute("UPDATE alerts SET telegram_alerted = 1 WHERE id = ?", (trade_id,))
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"Error marking trade {trade_id} as alerted: {e}")

def sync_public_positions():
    """
    Feature 3: Single-Parent Position Synchronizer & Duplicate Sanitizer.
    1. Enforces strictly 1 active parent row (user_active = 1) per ticker across all timeframes.
    2. Never adopts sub-threshold (< min_ml_conf) or cross-timeframe duplicate alerts when a position is already tracked.
    """
    CORE_HOLDINGS = {'AMC', 'APE', 'NKE'}
    try:
        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        
        # Step 1: Self-heal any duplicate user_active=1 rows (keep primary parent with highest tier / earliest ID)
        c.execute("""
            SELECT id, UPPER(ticker) FROM alerts
            WHERE outcome = 'OPEN' AND user_active = 1
            ORDER BY COALESCE(partial_tier_done, 0) DESC, id ASC
        """)
        already_active_tickers = set()
        for r_id, r_sym in c.fetchall():
            if r_sym in already_active_tickers:
                c.execute("UPDATE alerts SET user_active = 0 WHERE id = ?", (r_id,))
            else:
                already_active_tickers.add(r_sym)
        conn.commit()

        api_key = os.getenv("PUBLIC_API_KEY")
        if not api_key:
            conn.close()
            return []

        from public_api_sdk import PublicApiClient, ApiKeyAuthConfig
        client = PublicApiClient(auth_config=ApiKeyAuthConfig(api_secret_key=api_key))
        accounts = client.get_accounts()
        if not accounts.accounts:
            conn.close()
            return []
        account_id = accounts.accounts[0].account_id
        port = client.get_portfolio(account_id)
        
        held_symbols = set()
        for p in (port.positions or []):
            if hasattr(p, "instrument") and hasattr(p.instrument, "symbol"):
                if float(getattr(p, "quantity", 0.0) or 0.0) > 0:
                    held_symbols.add(p.instrument.symbol.upper())

        try:
            import config_manager
            min_ml_floor = float(config_manager.load_config().get("min_ml_conf", 50.0))
        except Exception:
            min_ml_floor = 50.0

        today_prefix = datetime.datetime.now().strftime("%Y-%m-%d")
        newly_active = []
        c.execute("""
            SELECT id, UPPER(ticker), COALESCE(ml_confidence, 0.0)
            FROM alerts
            WHERE outcome = 'OPEN' AND (user_active = 0 OR user_active IS NULL)
              AND timestamp >= ?
            ORDER BY COALESCE(ml_confidence, 0.0) DESC, id DESC
        """, (today_prefix,))
        for t_id, sym, ml_c in c.fetchall():
            if sym in CORE_HOLDINGS or sym in already_active_tickers:
                continue
            if float(ml_c or 0.0) < min_ml_floor:
                continue
            if sym in held_symbols:
                c.execute("UPDATE alerts SET user_active = 1 WHERE id = ?", (t_id,))
                already_active_tickers.add(sym)
                newly_active.append((t_id, sym))
                
        conn.commit()
        conn.close()
        return newly_active
    except Exception as e:
        return []

# Initialize database on import
init_db()
