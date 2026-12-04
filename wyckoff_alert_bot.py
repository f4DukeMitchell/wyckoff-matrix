from market_calendar import is_market_day
import time
import sys
if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8', errors='replace')
if hasattr(sys.stderr, 'reconfigure'):
    sys.stderr.reconfigure(encoding='utf-8', errors='replace')
import datetime
import smtplib
import pandas as pd
import numpy as np
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart
import subprocess
import os
try:
    import zoneinfo
    ET_TZ = zoneinfo.ZoneInfo("America/New_York")
except Exception:
    ET_TZ = None

def get_market_now():
    """Returns current datetime in America/New_York (EST/EDT) market time."""
    if ET_TZ:
        return datetime.datetime.now(ET_TZ)
    return datetime.datetime.now()


# --- UPGRADE MODULES ---
try:
    from trade_tracker import (log_alert, check_open_trades, has_open_alerted_trade,
                               has_open_trade, mark_trade_alerted, sync_public_positions,
                               calculate_ml_confidence)
    TRACKER_ENABLED = True
except:
    TRACKER_ENABLED = False

try:
    from telegram_notifier import is_configured as tg_configured, send_trade_alert as tg_trade_alert, send_daily_recap as tg_recap, send_market_radar as tg_radar
    TELEGRAM_ENABLED = tg_configured()
except:
    TELEGRAM_ENABLED = False

try:
    from options_flow import get_options_flow, get_public_quotes
    OPTIONS_ENABLED = True
except:
    OPTIONS_ENABLED = False

try:
    from institutional_engine import compute_all_institutional_features
    INST_ENGINE_ENABLED = True
except:
    INST_ENGINE_ENABLED = False

try:
    from data_feed_public import stream_ticker_bars, get_spy_trend_public, get_public_bars_sync, PRIORITY_SCAN_ACTIVE
    PUBLIC_DATA_ENABLED = True
except Exception as e:
    import threading
    PRIORITY_SCAN_ACTIVE = threading.Event()
    PUBLIC_DATA_ENABLED = False

try:
    from wyckoff_ml_engine import calculate_optimal_target_r
    ML_TARGET_OPT_ENABLED = True
except:
    ML_TARGET_OPT_ENABLED = False

# ==========================================
# USER CONFIGURATION
# ==========================================
GMAIL_USER = "f4dukemitchell@gmail.com"
GMAIL_APP_PASSWORD = "aakv dgpp wfwx nhua"
DESTINATION_EMAIL = "matt.smith@pga.com"

import json

try:
    with open("all_tickers.json", "r") as f:
        TICKERS = json.load(f)
except:
    TICKERS = ["AAPL", "MSFT", "NVDA", "AMZN", "META", "GOOGL", "TSLA", "BRK-B", "LLY", "AVGO", "JPM", "V"]

TIMEFRAMES = [
    {"interval": "5m", "period": "5d", "lookback": 200},
    {"interval": "15m", "period": "20d", "lookback": 80},
    {"interval": "1h", "period": "60d", "lookback": 100},
    {"interval": "1d", "period": "2y", "lookback": 100}
]
SL_BUFFER = 0.0015  # V13 Fix: Tight 0.15% structural fallback (primary stop uses 0.25x ATR14, capped <= 1.0% intraday)
MIN_R_UNITS = 1.25  # V13 Minimum Reward-to-Risk Ratio for intraday setups
VOL_LIMIT = 1.2

last_alerted = {ticker: 0 for ticker in TICKERS}

def send_email_alert(ticker, action, price, sl, tp, regime, options_flow=None, interval="5m"):
    subject = f"WYCKOFF ALERT: {action} on {ticker} ({interval})"
    body = f"""
    Wyckoff Institutional Terminal Alert
    ------------------------------------
    TICKER: {ticker} ({interval})
    ACTION: {action}
    
    ENTRY PRICE: ${price:.2f}
    STOP LOSS:   ${sl:.2f}
    TAKE PROFIT: ${tp:.2f}
    
    REGIME: {regime}
    TIME: {datetime.datetime.now().strftime('%Y-%m-%d %H:%M:%S')}
    """
    
    if options_flow:
        body += f"""
    OPTIONS FLOW INTEL
    ------------------------------------
    Sentiment: {options_flow.get('net_sentiment', 'N/A')}
    Put/Call Ratio: {options_flow.get('put_call_ratio', 'N/A')} ({options_flow.get('put_call_label', 'N/A')})
    Gamma Wall (Magnet Target): ${options_flow.get('gamma_wall', 'N/A')}
    Max Pain: ${options_flow.get('max_pain', 'N/A')}
    """

    body += """
    *Stalk the entry. Manage your risk.*
    """
    
    msg = MIMEMultipart()
    msg['From'] = GMAIL_USER
    msg['To'] = DESTINATION_EMAIL
    msg['Subject'] = subject
    msg.attach(MIMEText(body, 'plain', 'utf-8'))
    
    try:
        # server = smtplib.SMTP('smtp.gmail.com', 587)
        # server.starttls()()
        # server.login(GMAIL_USER, GMAIL_APP_PASSWORD)
        # server.sendmail(GMAIL_USER, DESTINATION_EMAIL, msg.as_string())
        # server.quit()
        print(f"[{datetime.datetime.now().strftime('%H:%M:%S')}] EMAIL SENT: {action} on {ticker}")
    except Exception as e:
        print(f"[{datetime.datetime.now().strftime('%H:%M:%S')}] ERROR SENDING EMAIL: {e}")

def get_supertrend(high, low, close, length, multiplier):
    tr0 = np.abs(high - low)
    tr1 = np.abs(high - np.roll(close, 1))
    tr2 = np.abs(low - np.roll(close, 1))
    tr = np.maximum(tr0, np.maximum(tr1, tr2))
    tr[0] = 0
    atr = np.zeros_like(close)
    if len(close) > length:
        atr[length] = np.mean(tr[1:length+1])
        for i in range(length+1, len(close)):
            atr[i] = (atr[i-1] * (length - 1) + tr[i]) / length
    hl2 = (high + low) / 2
    upperband = hl2 + (multiplier * atr)
    lowerband = hl2 - (multiplier * atr)
    in_uptrend = np.ones(len(close), dtype=bool)
    for i in range(1, len(close)):
        if close[i] > upperband[i-1]: in_uptrend[i] = True
        elif close[i] < lowerband[i-1]: in_uptrend[i] = False
        else:
            in_uptrend[i] = in_uptrend[i-1]
            if in_uptrend[i] and lowerband[i] < lowerband[i-1]: lowerband[i] = lowerband[i-1]
            if not in_uptrend[i] and upperband[i] > upperband[i-1]: upperband[i] = upperband[i-1]
    return in_uptrend

# --- INSTITUTIONAL FEATURE CALCULATIONS ---
def calc_vwap(highs, lows, closes, volumes):
    """Volume Weighted Average Price"""
    typical_price = (highs + lows + closes) / 3.0
    cum_tp_vol = np.cumsum(typical_price * volumes)
    cum_vol = np.cumsum(volumes)
    with np.errstate(divide='ignore', invalid='ignore'):
        vwap = np.where(cum_vol > 0, cum_tp_vol / cum_vol, closes)
    return vwap

def calc_atr_expansion(highs, lows, closes, period=14):
    """ATR divided by its own 20-period SMA = volatility expansion ratio"""
    tr0 = np.abs(highs - lows)
    tr1 = np.abs(highs - np.roll(closes, 1))
    tr2 = np.abs(lows - np.roll(closes, 1))
    tr = np.maximum(tr0, np.maximum(tr1, tr2))
    tr[0] = 0
    atr = pd.Series(tr).rolling(period, min_periods=1).mean().values
    atr_sma = pd.Series(atr).rolling(20, min_periods=1).mean().values
    with np.errstate(divide='ignore', invalid='ignore'):
        expansion = np.where(atr_sma > 0, atr / atr_sma, 1.0)
    return expansion

_MACRO_CACHE = {
    'last_time': 0,
    'spy_bullish': True,
    'spy_30m_ret': 0.0,
    'vix_slope': 0.0
}

def get_macro_context():
    """Fetches and caches SPY 30m return, VIXY 30m slope, and SPY macro trend (2-min TTL) via 100% Public.com API."""
    global _MACRO_CACHE
    now_ts = time.time()
    if now_ts - _MACRO_CACHE['last_time'] < 120 and _MACRO_CACHE['last_time'] > 0:
        return _MACRO_CACHE['spy_bullish'], _MACRO_CACHE['spy_30m_ret'], _MACRO_CACHE['vix_slope']
    
    spy_ret = 0.0
    vix_ret = 0.0
    spy_bullish = True
    
    try:
        spy = get_public_bars_sync("SPY", "5m") if PUBLIC_DATA_ENABLED else pd.DataFrame()
        if not spy.empty and len(spy) >= 7:
            s_c = spy['Close'].values.flatten().astype(float)
            spy_ret = float((s_c[-1] - s_c[-7]) / s_c[-7] * 100.0) if s_c[-7] > 0 else 0.0
    except Exception:
        pass

    try:
        vix = get_public_bars_sync("VIXY", "5m") if PUBLIC_DATA_ENABLED else pd.DataFrame()
        if not vix.empty and len(vix) >= 7:
            v_c = vix['Close'].values.flatten().astype(float)
            vix_ret = float((v_c[-1] - v_c[-7]) / v_c[-7] * 100.0) if v_c[-7] > 0 else 0.0
    except Exception:
        pass

    try:
        spy_bullish = get_spy_trend()
    except Exception:
        spy_bullish = True

    _MACRO_CACHE['last_time'] = now_ts
    _MACRO_CACHE['spy_bullish'] = spy_bullish
    _MACRO_CACHE['spy_30m_ret'] = spy_ret
    _MACRO_CACHE['vix_slope'] = vix_ret
    return spy_bullish, spy_ret, vix_ret

def get_spy_trend():
    """Get SPY macro trend using Daily SMA200 (primary V13 Stage-2 filter) + 1H fallback."""
    try:
        spy_d = get_public_bars_sync("SPY", "1d") if PUBLIC_DATA_ENABLED else pd.DataFrame()
        if spy_d is not None and len(spy_d) >= 50:
            c_d = spy_d['Close'].values.flatten().astype(float)
            sma_len = 200 if len(c_d) >= 200 else 50
            return bool(c_d[-1] > float(np.mean(c_d[-sma_len:])))
        spy = get_public_bars_sync("SPY", "1h") if PUBLIC_DATA_ENABLED else pd.DataFrame()
        if spy.empty: return True
        highs = spy['High'].values.flatten().astype(float)
        lows = spy['Low'].values.flatten().astype(float)
        closes = spy['Close'].values.flatten().astype(float)
        u9 = get_supertrend(highs, lows, closes, 9, 9.0)
        return bool(u9[-1])
    except Exception:
        return True


_HTF_STAGE2_CACHE = {}

def get_htf_stage2_context(ticker: str) -> dict:
    """
    V13 Higher-Timeframe Stage-2 Institutional Uptrend Check (cached 4 hours per ticker):
    Verifies Daily Close > SMA200 (or SMA50 if <200 bars) so intraday 5m entries NEVER buy
    stocks in multi-week institutional markdowns.
    """
    sym = (ticker or "").upper()
    now_ts = time.time()
    cached = _HTF_STAGE2_CACHE.get(sym)
    if cached and (now_ts - cached["ts"] < 14400):
        return cached

    ctx = {"ts": now_ts, "uptrend": False, "sma200": 0.0, "ema5": 0.0, "atr14": 0.0}
    try:
        from data_feed_public import _get_cache
        d1 = _get_cache(sym, "1d", max_age_sec=86400)
        if d1 is None or len(d1) < 50:
            d1 = get_public_bars_sync(sym, "1d") if PUBLIC_DATA_ENABLED else pd.DataFrame()
        if d1 is not None and len(d1) >= 50:
            c_vals = d1["Close"].values.flatten().astype(float)
            h_vals = d1["High"].values.flatten().astype(float)
            l_vals = d1["Low"].values.flatten().astype(float)
            sma200 = float(np.mean(c_vals[-200:])) if len(c_vals) >= 200 else float(np.mean(c_vals[-50:]))
            ema5 = float(pd.Series(c_vals).ewm(span=5, adjust=False).iloc[-1])
            tr = np.maximum(h_vals[1:] - l_vals[1:], np.maximum(np.abs(h_vals[1:] - c_vals[:-1]), np.abs(l_vals[1:] - c_vals[:-1])))
            atr14 = float(np.mean(tr[-14:])) if len(tr) >= 14 else float(np.mean(tr))
            ctx.update({
                "uptrend": bool(c_vals[-1] > sma200),
                "sma200": sma200,
                "ema5": ema5,
                "atr14": atr14
            })
    except Exception:
        pass
    _HTF_STAGE2_CACHE[sym] = ctx
    return ctx

# --- SECTOR ETF MAPPING & CONTEXT ---
SECTOR_MAP = {
    # Tech (XLK)
    'AAPL': 'XLK', 'MSFT': 'XLK', 'NVDA': 'XLK', 'AMD': 'XLK', 'AVGO': 'XLK',
    'CRM': 'XLK', 'ADBE': 'XLK', 'INTC': 'XLK', 'CSCO': 'XLK', 'QCOM': 'XLK',
    'AMAT': 'XLK', 'MU': 'XLK', 'LRCX': 'XLK', 'NOW': 'XLK', 'PANW': 'XLK',
    'SNPS': 'XLK', 'CDNS': 'XLK', 'KLAC': 'XLK', 'ANET': 'XLK', 'CRWD': 'XLK',
    'PLTR': 'XLK', 'DELL': 'XLK', 'SMCI': 'XLK',
    # Comm Services (XLC)
    'GOOGL': 'XLC', 'GOOG': 'XLC', 'META': 'XLC', 'NFLX': 'XLC', 'DIS': 'XLC',
    'CMCSA': 'XLC', 'TMUS': 'XLC', 'CHTR': 'XLC', 'VZ': 'XLC', 'T': 'XLC',
    # Consumer Discretionary (XLY)
    'AMZN': 'XLY', 'TSLA': 'XLY', 'HD': 'XLY', 'MCD': 'XLY', 'NKE': 'XLY',
    'SBUX': 'XLY', 'BKNG': 'XLY', 'LOW': 'XLY', 'TJX': 'XLY', 'TGT': 'XLY',
    'LULU': 'XLY', 'ROST': 'XLY', 'ABNB': 'XLY', 'MAR': 'XLY', 'ORLY': 'XLY',
    # Financials (XLF)
    'JPM': 'XLF', 'BAC': 'XLF', 'WFC': 'XLF', 'C': 'XLF', 'GS': 'XLF',
    'MS': 'XLF', 'BLK': 'XLF', 'SCHW': 'XLF', 'V': 'XLF', 'MA': 'XLF',
    'AXP': 'XLF', 'PGR': 'XLF', 'CB': 'XLF', 'MMC': 'XLF', 'AON': 'XLF',
    # Healthcare (XLV)
    'UNH': 'XLV', 'JNJ': 'XLV', 'LLY': 'XLV', 'ABBV': 'XLV', 'MRK': 'XLV',
    'PFE': 'XLV', 'TMO': 'XLV', 'ABT': 'XLV', 'DHR': 'XLV', 'BMY': 'XLV',
    'AMGN': 'XLV', 'ISRG': 'XLV', 'VRTX': 'XLV', 'GILD': 'XLV', 'REGN': 'XLV',
    # Industrials (XLI)
    'CAT': 'XLI', 'GE': 'XLI', 'UNP': 'XLI', 'HON': 'XLI', 'BA': 'XLI',
    'UPS': 'XLI', 'RTX': 'XLI', 'DE': 'XLI', 'LMT': 'XLI', 'ETN': 'XLI',
    # Energy (XLE)
    'XOM': 'XLE', 'CVX': 'XLE', 'COP': 'XLE', 'SLB': 'XLE', 'EOG': 'XLE',
    'MPC': 'XLE', 'PSX': 'XLE', 'VLO': 'XLE', 'OXY': 'XLE', 'WMB': 'XLE',
    # Consumer Staples (XLP)
    'PG': 'XLP', 'COST': 'XLP', 'PEP': 'XLP', 'KO': 'XLP', 'WMT': 'XLP',
    # Materials (XLB)
    'LIN': 'XLB', 'APD': 'XLB', 'SHW': 'XLB', 'FCX': 'XLB', 'NEM': 'XLB',
    # Utilities (XLU)
    'NEE': 'XLU', 'SO': 'XLU', 'DUK': 'XLU', 'CEG': 'XLU', 'SRE': 'XLU',
    # Real Estate (XLRE)
    'PLD': 'XLRE', 'AMT': 'XLRE', 'EQIX': 'XLRE', 'CCI': 'XLRE', 'SPG': 'XLRE'
}

_SECTOR_CACHE = {}

def get_sector_return(ticker):
    """Calculates and caches the intraday return % of the ticker's SPDR sector ETF (2-min TTL) via 100% Public.com API."""
    global _SECTOR_CACHE
    sec_etf = SECTOR_MAP.get(ticker, 'SPY')
    now_ts = time.time()
    if sec_etf in _SECTOR_CACHE and (now_ts - _SECTOR_CACHE[sec_etf]['time'] < 120):
        return _SECTOR_CACHE[sec_etf]['ret']
        
    try:
        etf_data = get_public_bars_sync(sec_etf, "5m") if PUBLIC_DATA_ENABLED else pd.DataFrame()
        if not etf_data.empty and len(etf_data) >= 2:
            c_vals = etf_data['Close'].values.flatten().astype(float)
            o_vals = etf_data['Open'].values.flatten().astype(float)
            last_date = etf_data.index[-1].date() if hasattr(etf_data.index[-1], 'date') else None
            if last_date is not None:
                day_indices = [i for i, ts in enumerate(etf_data.index) if hasattr(ts, 'date') and ts.date() == last_date and (not hasattr(ts, 'hour') or ts.hour >= 9)]
                day_open = o_vals[day_indices[0]] if day_indices else o_vals[0]
            else:
                day_open = o_vals[0]
            curr_c = c_vals[-1]
            ret_pct = float((curr_c - day_open) / day_open * 100.0) if day_open > 0 else 0.0
            _SECTOR_CACHE[sec_etf] = {'ret': ret_pct, 'time': now_ts}
            return ret_pct
    except Exception:
        pass
    return 0.0

# --- TELEGRAM COMMAND LISTENER ---
LAST_UPDATE_ID = 0

def check_telegram_commands():
    global LAST_UPDATE_ID
    if not TELEGRAM_ENABLED: return
    try:
        import requests
        from telegram_notifier import TELEGRAM_BOT_TOKEN, send_message
        if not TELEGRAM_BOT_TOKEN: return
        
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getUpdates"
        params = {"offset": LAST_UPDATE_ID + 1, "timeout": 1}
        r = requests.get(url, params=params, timeout=2)
        data = r.json()
        
        if data.get("ok") and data.get("result"):
            for update in data["result"]:
                LAST_UPDATE_ID = update["update_id"]
                msg = update.get("message", {})
                txt = msg.get("text", "").strip().lower()
                
                if txt == "/report":
                    send_message("Generating on-demand Market Report, please wait...")
                    send_market_report("On-Demand")
                elif txt == "/recap":
                    send_message("Generating on-demand Daily Recap, please wait...")
                    send_daily_recap()
                elif txt == "/status":
                    send_message("Wyckoff ML Bot is actively running and monitoring all timeframes.")
    except:
        pass

def evaluate_ticker_data(ticker, df, interval, lookback, spy_bullish, hour_of_day, now, spy_30m_ret=0.0, vix_slope=0.0):
    """
    Core Wyckoff detection and trade evaluation on a ticker DataFrame.
    Shared by both Public.com streaming scan and fallback bulk scans.
    """
    try:
        min_required = min(lookback, 40)
        if df.empty or len(df) < min_required:
            return

        # Clean Session Continuity (Previous Day RTH -> Pre-Market -> Today RTH):
        # On 5m/15m, anchor range_low, range_high, vol_sma, and SuperTrend to Regular Trading Hours (09:30-16:00 EST)
        # so thin 4:00 AM pre-market volume/wicks never distort 9:40 AM rel_vol or structural boundaries.
        latest_live_price = float(df['Close'].iloc[-1])
        if interval in ('5m', '15m') and isinstance(df.index, pd.DatetimeIndex):
            try:
                idx_et = df.index.tz_convert(ET_TZ) if (df.index.tz is not None and ET_TZ) else df.index
                rth_mask = [
                    (t.hour > 9 or (t.hour == 9 and t.minute >= 30)) and (t.hour < 16 or (t.hour == 16 and t.minute == 0))
                    for t in idx_et
                ]
                df_rth = df[rth_mask]
                if len(df_rth) >= min_required:
                    is_rth_now = (now.hour > 9 or (now.hour == 9 and now.minute >= 30)) and (now.hour < 16)
                    if is_rth_now:
                        # During 9:30 AM - 4:00 PM regular market: use pure RTH bars (Friday 16:00 -> Monday 09:30 seam)
                        df = df_rth
                    else:
                        # During pre-market (7:00 AM - 9:29 AM): keep RTH history + append current pre-market bar
                        # so range_low/range_high & vol_sma stay pure RTH while current price reflects pre-market!
                        df = pd.concat([df_rth, df.iloc[[-1]]])
                        df = df[~df.index.duplicated(keep='last')]
            except Exception:
                pass

        eff_lookback = min(lookback, max(20, len(df) - 5))
            
        if isinstance(df.columns, pd.MultiIndex):
            opens = df['Open'].iloc[:, 0].values.astype(float) if 'Open' in df else closes
            highs = df['High'].iloc[:, 0].values.astype(float)
            lows = df['Low'].iloc[:, 0].values.astype(float)
            closes = df['Close'].iloc[:, 0].values.astype(float)
            vols = df['Volume'].iloc[:, 0].values.astype(float)
        else:
            opens = df['Open'].values.astype(float) if 'Open' in df else closes
            highs = df['High'].values.astype(float)
            lows = df['Low'].values.astype(float)
            closes = df['Close'].values.astype(float)
            vols = df['Volume'].values.astype(float)
            
        u1 = get_supertrend(highs, lows, closes, 1, 1.0)
        u9 = get_supertrend(highs, lows, closes, 9, 9.0)
        u14 = get_supertrend(highs, lows, closes, 14, 14.0)
        
        # --- Bars in Regime ---
        curr_u9 = u9[-1]
        curr_u14 = u14[-1]
        bars_in_regime = 0
        for i in range(len(u9)-1, -1, -1):
            if u9[i] == curr_u9 and u14[i] == curr_u14:
                bars_in_regime += 1
            else:
                break
        
        # --- Institutional & Wyckoff VSA Features ---
        curr = len(df) - 1
        try:
            curr_date = df.index[curr].date() if hasattr(df.index[curr], 'date') else None
            if curr_date is not None and interval in ['1m', '5m', '15m']:
                sess_bars = [i for i in range(max(0, curr - 78), curr + 1) if hasattr(df.index[i], 'date') and df.index[i].date() == curr_date]
            else:
                sess_bars = []
            if not sess_bars:
                sess_bars = list(range(max(0, curr - 20), curr + 1))
        except Exception:
            sess_bars = list(range(max(0, curr - 20), curr + 1))

        if interval in ['1m', '5m', '15m'] and len(sess_bars) >= 1:
            sess_tp = (highs[sess_bars] + lows[sess_bars] + closes[sess_bars]) / 3.0
            sess_v = vols[sess_bars]
            cum_v = np.cumsum(sess_v)
            cum_tpv = np.cumsum(sess_tp * sess_v)
            sess_vwap = np.where(cum_v > 0, cum_tpv / cum_v, closes[sess_bars])
            curr_vwap = float(sess_vwap[-1])
            vwap_distance = float((closes[curr] - curr_vwap) / curr_vwap * 100.0) if curr_vwap > 0 else 0.0
            if len(sess_vwap) >= 7 and sess_vwap[-7] > 0:
                vwap_slope = float((sess_vwap[-1] - sess_vwap[-7]) / sess_vwap[-7] * 100.0)
            elif len(sess_vwap) >= 2 and sess_vwap[0] > 0:
                vwap_slope = float((sess_vwap[-1] - sess_vwap[0]) / sess_vwap[0] * 100.0)
            else:
                vwap_slope = 0.0
        else:
            vwap = calc_vwap(highs, lows, closes, vols)
            vwap_distance = (closes[-1] - vwap[-1]) / vwap[-1] * 100 if vwap[-1] > 0 else 0
            vwap_slope = float((vwap[-1] - vwap[-7]) / vwap[-7] * 100.0) if (len(vwap) >= 7 and vwap[-7] > 0) else 0.0
        
        atr_exp = calc_atr_expansion(highs, lows, closes)
        atr_expansion = float(atr_exp[-1])
        
        vol_sma = pd.Series(vols).rolling(20, min_periods=1).mean().values
        with np.errstate(divide='ignore', invalid='ignore'):
            rel_vol = np.where(vol_sma > 0, vols / vol_sma, 1.0)
        
        # Wyckoff Law 3 (Effort vs. Result): Volume relative to candle spread
        curr_spread = abs(highs[curr] - lows[curr])
        spread_sma = pd.Series(highs - lows).rolling(20, min_periods=1).mean().values[curr]
        rel_spread = (curr_spread / spread_sma) if spread_sma > 0 else 1.0
        effort_vs_result = float(rel_vol[curr] / max(0.1, rel_spread))
        
        # Wyckoff Phase C Secondary Test Volume Ratio: test volume vs previous bar
        prev_vol = vols[curr - 1] if curr > 0 and vols[curr - 1] > 0 else vols[curr]
        test_vol_ratio = float(vols[curr] / prev_vol) if prev_vol > 0 else 1.0
        
        # Wyckoff Indicator 1.1: Cumulative Volume Delta (CVD) Absorption Divergence
        curr_rng = abs(highs[curr] - lows[curr])
        cvd_delta_ratio = float((2.0 * (closes[curr] - lows[curr]) - curr_rng) / curr_rng) if curr_rng > 1e-6 else 0.0
        prior_start = max(0, curr - 10)
        prior_low_idx = prior_start + int(np.argmin(lows[prior_start:curr])) if curr > prior_start else curr
        sub_rng = np.where((highs[prior_start:curr+1] - lows[prior_start:curr+1]) == 0, 1e-6, (highs[prior_start:curr+1] - lows[prior_start:curr+1]))
        sub_deltas = vols[prior_start:curr+1] * ((2.0 * (closes[prior_start:curr+1] - lows[prior_start:curr+1]) - sub_rng) / sub_rng)
        sub_cvd = np.cumsum(sub_deltas)
        cvd_higher = bool(sub_cvd[-1] >= sub_cvd[prior_low_idx - prior_start]) if prior_low_idx >= prior_start else True
        cvd_absorption = bool(cvd_delta_ratio >= -0.20 or cvd_higher)
        
        # Indicator 1.2: Time-of-Day Relative Volume (RVOL-TOD)
        try:
            curr_dt = df.index[-1]
            curr_t = curr_dt.time() if hasattr(curr_dt, 'time') else None
            if curr_t:
                same_time_mask = [t.time() == curr_t for t in df.index[:-1]]
                same_vols = vols[:-1][same_time_mask]
                baseline_tod = float(np.median(same_vols[-15:])) if len(same_vols) >= 3 else float(np.median(vols[max(0, curr-20):curr]))
            else:
                baseline_tod = float(np.median(vols[max(0, curr-20):curr]))
            rvol_tod = float(vols[curr] / max(1.0, baseline_tod))
        except Exception:
            rvol_tod = 1.0
        
        range_high = pd.Series(highs).rolling(eff_lookback, min_periods=20).max().shift(1).values
        range_low = pd.Series(lows).rolling(eff_lookback, min_periods=20).min().shift(1).values
        
        if pd.isna(range_high[curr]): return

        if interval in ['5m', '15m']:
            try:
                from priority_queue import update_ticker_in_queue
                update_ticker_in_queue(
                    ticker=ticker,
                    price=float(closes[curr]),
                    tr_low=float(range_low[curr]),
                    tr_high=float(range_high[curr]),
                    bars_in_regime=bars_in_regime,
                    is_bull=bool(curr_u9)
                )
            except Exception:
                pass
        
        # Indicator 2.1: Spring Penetration Depth (%)
        sweep_low = min(lows[curr], lows[curr-1])
        rl = range_low[curr]
        penetration_depth_pct = float(max(0.0, (rl - sweep_low) / rl * 100.0)) if (rl and rl > 0) else 0.0

        # Indicator 2.3: Candle Close Location Value (CLV)
        candle_rng = highs[curr] - lows[curr]
        candle_clv = float(np.clip((closes[curr] - lows[curr]) / candle_rng, 0.0, 1.0)) if candle_rng > 0 else 0.5

        # Indicator 3.1: Consumed Intraday ATR Ratio (Strictly Today's Session Range vs Expected Daily Range)
        try:
            day_high = float(np.max(highs[sess_bars]))
            day_low = float(np.min(lows[sess_bars]))
            day_range = day_high - day_low
            tr = np.maximum(highs[1:curr+1] - lows[1:curr+1],
                            np.maximum(abs(highs[1:curr+1] - closes[:curr]),
                                       abs(lows[1:curr+1] - closes[:curr])))
            avg_tr = np.mean(tr[-78:]) * np.sqrt(78) if len(tr) >= 78 else np.mean(tr) * np.sqrt(max(1, len(tr)))
            consumed_atr = round(float(day_range / avg_tr), 2) if avg_tr > 0 else 0.50
            atr_headroom = max(0.0, round(1.0 - consumed_atr, 3))
        except Exception:
            consumed_atr = 0.50
            atr_headroom = 0.50

        # Indicator 2.4 (Roadmap #9): Secondary Test / SOS Reclaim Volume Ratio
        prev_v = vols[curr - 1]
        st_volume_ratio = float(vols[curr] / prev_v) if prev_v > 0 else 1.0

        # Indicator 1.4 (Roadmap #4): Intraday VPOC Distance (%)
        try:
            sess_closes = closes[sess_bars]
            sess_vols = vols[sess_bars]
            if len(sess_closes) >= 2 and np.sum(sess_vols) > 0:
                hist, bin_edges = np.histogram(sess_closes, bins=10, weights=sess_vols)
                max_bin = int(np.argmax(hist))
                vpoc_price = (bin_edges[max_bin] + bin_edges[max_bin + 1]) * 0.5
                vpoc_distance_pct = round(float((closes[curr] - vpoc_price) / vpoc_price * 100.0), 3) if vpoc_price > 0 else 0.0
            else:
                vpoc_distance_pct = 0.0
        except Exception:
            vpoc_distance_pct = 0.0

        # Indicator 3.2 (Roadmap #12): Multi-Timeframe ATR Expansion Ratio (14-bar vs 78-bar ATR)
        try:
            tr_all = np.maximum(highs[1:curr+1] - lows[1:curr+1],
                                np.maximum(abs(highs[1:curr+1] - closes[:curr]),
                                           abs(lows[1:curr+1] - closes[:curr])))
            atr_14 = float(np.mean(tr_all[-14:])) if len(tr_all) >= 14 else float(np.mean(tr_all))
            atr_78 = float(np.mean(tr_all[-78:])) if len(tr_all) >= 78 else float(np.mean(tr_all))
            mtf_atr_ratio = round(float(atr_14 / atr_78), 2) if atr_78 > 0 else 1.0
        except Exception:
            mtf_atr_ratio = 1.0

        # Indicator 2.5 (Roadmap #10): Pre-Spring Trend Exhaustion Score
        try:
            start_ex = max(0, curr - 8)
            red_count = sum(1 for i in range(start_ex, curr) if closes[i] < opens[i])
            lower_low_count = sum(1 for i in range(start_ex + 1, curr) if lows[i] < lows[i-1])
            trend_exhaustion = float((red_count + lower_low_count) / 2.0)
        except Exception:
            trend_exhaustion = 3.0

        # Indicator 4.2 (#14): Relative Strength vs SPY (30m Alpha)
        try:
            curr_start_6 = max(0, curr - 6)
            ticker_30m_ret = float((closes[curr] - closes[curr_start_6]) / closes[curr_start_6] * 100.0) if closes[curr_start_6] > 0 else 0.0
            rs_alpha = float(ticker_30m_ret - spy_30m_ret)
        except Exception:
            rs_alpha = 0.0

        # Indicator 2.7: Opening Range (ORB) Position (First 6 bars: 9:30 - 10:00 AM)
        try:
            if len(sess_bars) >= 6:
                orb_bars = sess_bars[:6]
                orb_h = max(highs[orb_bars])
                orb_l = min(lows[orb_bars])
                if closes[curr] > orb_h:
                    orb_regime_code = 1
                elif closes[curr] < orb_l:
                    orb_regime_code = -1
                else:
                    orb_regime_code = 0
            else:
                orb_regime_code = 0
        except Exception:
            orb_regime_code = 0

        # =========================================================================
        # V13 TWO-SLEEVE INSTITUTIONAL SIGNAL ENGINE
        # Replaces the legacy `not u9[curr]` falling-knife filter (PF 0.55) with:
        #   Sleeve 1 ('1d'): Stage-2 Uptrend Pullback Reclaim (RSI2 < 10, Earnings Shield, 68.1% WR / 1.51 PF)
        #   Sleeve 2 ('5m'): Selective Morning Washout -> VWAP Snapback & Phase-D LPS Reclaim (09:50-11:15 AM, >=$50)
        # =========================================================================
        is_spring = False
        is_secondary_test = False
        is_absorption_spring = False
        v13_custom_sl = None
        v13_custom_tp = None
        v13_subtype = None

        tr_all_local = np.maximum(
            highs[1:curr+1] - lows[1:curr+1],
            np.maximum(abs(highs[1:curr+1] - closes[:curr]), abs(lows[1:curr+1] - closes[:curr]))
        )
        atr_14_local = float(np.mean(tr_all_local[-14:])) if len(tr_all_local) >= 14 else float(np.mean(tr_all_local)) if len(tr_all_local) > 0 else closes[curr] * 0.008
        spring_trough = min(lows[max(0, curr - 3):curr + 1])

        try:
            import config_manager as _cm
            _v13_cfg = _cm.load_config()
            min_px_gate = float(_v13_cfg.get("min_stock_price", 50.0))
            max_5m_stop_pct = float(_v13_cfg.get("max_intraday_stop_pct", 1.0)) / 100.0
        except Exception:
            min_px_gate = 50.0
            max_5m_stop_pct = 0.010

        if interval == "1d" and len(closes) >= 50 and closes[curr] >= min_px_gate and spy_bullish:
            # --- SLEEVE 1: 1D STAGE-2 INSTITUTIONAL UPTREND PULLBACK SWING ---
            sma200_d = float(np.mean(closes[-200:])) if len(closes) >= 200 else float(np.mean(closes[-50:]))
            ema5_d = float(pd.Series(closes).ewm(span=5, adjust=False).iloc[-1])
            deltas = pd.Series(closes).diff()
            up_ewm = deltas.clip(lower=0).ewm(alpha=0.5, adjust=False).mean().iloc[-1]
            dn_ewm = (-deltas.clip(upper=0)).ewm(alpha=0.5, adjust=False).mean().iloc[-1]
            rsi2_val = 100.0 - (100.0 / (1.0 + up_ewm / dn_ewm)) if dn_ewm > 1e-9 else 100.0

            # Earnings / News Shock Shield: Reject if any bar in last 3 days gapped > 3.5% or RVOL > 2.8x
            recent_gaps = [abs(opens[k] / closes[k - 1] - 1.0) * 100.0 for k in range(max(1, curr - 2), curr + 1) if closes[k - 1] > 0]
            max_gap_3d = max(recent_gaps) if recent_gaps else 0.0
            max_rvol_2d = float(np.max(rel_vol[max(0, curr - 1):curr + 1]))

            if (closes[curr] > sma200_d) and (rsi2_val < 10.0) and (max_gap_3d <= 3.5) and (max_rvol_2d <= 2.8) and (atr_14_local > 0):
                is_spring = True
                is_secondary_test = True
                v13_subtype = f"Stage-2 RSI2={rsi2_val:.1f} Pullback Swing"
                v13_custom_sl = round(closes[curr] - 2.0 * atr_14_local, 4)
                # Exit into strength target (5-day EMA or prior bar high, minimum +0.70R for alert log)
                raw_tp = max(ema5_d, highs[curr - 1], closes[curr] + 1.40 * atr_14_local)
                v13_custom_tp = round(raw_tp, 4)

        elif interval == "5m" and closes[curr] >= min_px_gate and spy_bullish:
            # --- SLEEVE 2: 5M SELECTIVE MORNING WASHOUT & PHASE-D LPS RECLAIM (09:50 - 11:15 AM EST) ---
            in_morning_window = (now.hour == 9 and now.minute >= 50) or (now.hour == 10) or (now.hour == 11 and now.minute <= 15)
            if in_morning_window:
                htf_ctx = get_htf_stage2_context(ticker)
                if htf_ctx.get("uptrend", False):
                    curr_vw = float(sess_vwap[-1]) if ('sess_vwap' in locals() and len(sess_vwap) > 0) else closes[curr]
                    ema20_5m = float(pd.Series(closes).ewm(span=20, adjust=False).iloc[-1])
                    recent_2bar_lo = min(lows[curr], lows[curr - 1]) if curr >= 1 else lows[curr]

                    # Setup 2A: Morning Institutional Washout -> VWAP Snapback
                    flushed_below_vwap = curr_vw > 0 and ((curr_vw - recent_2bar_lo) / curr_vw >= 0.0075)
                    stopping_vol = max(float(rel_vol[curr]), float(rel_vol[curr - 1]) if curr >= 1 else 0.0, float(rvol_tod)) >= 1.25
                    bull_reclaim = (closes[curr] > opens[curr]) and (closes[curr] > closes[curr - 1]) and (candle_clv >= 0.60)
                    is_washout_reclaim = flushed_below_vwap and stopping_vol and bull_reclaim

                    # Setup 2B: Wyckoff Phase-D LPS Trend Reclaim (above rising VWAP with Relative Strength > SPY)
                    tested_vwap_or_ema = (recent_2bar_lo <= curr_vw * 1.003) or (recent_2bar_lo <= ema20_5m * 1.002)
                    dry_pullback = (curr >= 1 and float(rel_vol[curr - 1]) < 0.95)
                    lps_breakout = (closes[curr] > highs[curr - 1]) and (closes[curr] > curr_vw) and (candle_clv >= 0.60)
                    is_phase_d_lps = (vwap_slope >= 0.02) and (rs_alpha >= 0.15) and tested_vwap_or_ema and dry_pullback and lps_breakout

                    if is_washout_reclaim or is_phase_d_lps:
                        cand_sl = round(recent_2bar_lo - 0.25 * atr_14_local, 4)
                        cand_risk = closes[curr] - cand_sl
                        cand_stop_pct = cand_risk / closes[curr] if closes[curr] > 0 else 1.0
                        # Enforce tight intraday stop geometry [0.25%, max_5m_stop_pct (1.0%)]
                        if 0.0025 <= cand_stop_pct <= max_5m_stop_pct:
                            is_spring = True
                            is_absorption_spring = bool(is_washout_reclaim)
                            is_secondary_test = bool(is_phase_d_lps)
                            v13_custom_sl = cand_sl
                            if is_washout_reclaim:
                                v13_subtype = "V13 Morning Washout -> VWAP Reclaim"
                                v13_custom_tp = round(max(curr_vw, closes[curr] + 1.50 * cand_risk), 4)
                            else:
                                v13_subtype = "V13 Phase-D LPS Trend Reclaim"
                                v13_custom_tp = round(closes[curr] + 1.65 * cand_risk, 4)

        # Legacy 15m/1h falling-knife triggers disabled in V13 (15m live was 2W-10L, PF 0.05)
        is_utad = False
        
        current_time = time.time()
        
        # Pre-Market / Post-Market Guard: Priority Queue (update_ticker_in_queue) is already updated above,
        # but actual intraday trade entries (Spring / UTAD, options flow, auto-buyer) ONLY fire during RTH (09:30 - 16:00 EST)
        is_rth = (now.hour > 9 or (now.hour == 9 and now.minute >= 30)) and now.hour < 16
        if not is_rth and interval in ("1m", "5m", "15m", "1h"):
            return
        if not (is_spring or is_utad):
            return

        # Indicator 4.4: Sector ETF Intraday Return (%) — only evaluated when a Spring or UTAD triggers
        try:
            sector_ret_pct = round(get_sector_return(ticker), 2)
        except Exception:
            sector_ret_pct = 0.0

        if is_spring and (current_time - last_alerted.get(ticker, 0) > 900):
            open_second_spring = None
            if TRACKER_ENABLED and (has_open_alerted_trade(ticker, interval) or has_open_trade(ticker, interval)):
                try:
                    from auto_buyer import get_open_trade_for_second_spring
                    open_second_spring = get_open_trade_for_second_spring(ticker, closes[curr])
                except Exception as e:
                    open_second_spring = None

                if not open_second_spring:
                    print(f"[{datetime.datetime.now().strftime('%H:%M:%S')}] BLOCKED DUPLICATE: {ticker} already has active open trade on {interval}")
                    last_alerted[ticker] = current_time
                    return
                else:
                    print(f"[{datetime.datetime.now().strftime('%H:%M:%S')}] 🎯 SECOND SPRING DETECTED: {ticker} testing support above ${open_second_spring.get('initial_stop_loss', 0.0):.2f}")

            # Morning Opening Shield (9:30 - 9:40 AM open order imbalance)
            if now.hour == 9 and 30 <= now.minute < 40 and interval == "5m":
                print(f"[{datetime.datetime.now().strftime('%H:%M:%S')}] OPENING SHIELD: {ticker} 5m Spring suppressed during 9:30-9:40 AM")
                return

            # Indicator 1.1: Cumulative Volume Delta (CVD) Extreme Blowout Shield (Only block extreme toxic dumps < -0.60)
            if cvd_delta_ratio < -0.60:
                print(f"[{datetime.datetime.now().strftime('%H:%M:%S')}] BLOCKED BY CVD BLOWOUT: {ticker} LONG - extreme toxic selling delta ({cvd_delta_ratio:.2f} < -0.60)")
                last_alerted[ticker] = current_time
                return

            flow = None
            if OPTIONS_ENABLED:
                flow = get_options_flow(ticker)
                if flow.get('put_call_ratio', 0) > 1.3:
                    print(f"[{datetime.datetime.now().strftime('%H:%M:%S')}] BLOCKED: {ticker} LONG - P/C: {flow.get('put_call_ratio')}")
                    last_alerted[ticker] = current_time
                    return
            
            price = closes[curr]
            if v13_custom_sl is not None:
                sl = v13_custom_sl
            else:
                sweep_anchor = min(spring_trough, lows[curr], lows[curr-1] if curr >= 1 else lows[curr])
                sl = sweep_anchor * (1.0 - SL_BUFFER)
            risk = abs(price - sl)
            if risk <= 0.001:
                return

            if v13_subtype:
                spring_subtype = v13_subtype
                regime = f"STAGE2_UPTREND ({v13_subtype})"
            elif is_secondary_test:
                spring_subtype = "Confirmed Secondary Test (ST)"
                regime = f"MIXED ({spring_subtype})"
            elif is_absorption_spring:
                spring_subtype = "High-Vol Absorption Spring"
                regime = f"MIXED ({spring_subtype})"
            else:
                spring_subtype = "Dry-Up Spring"
                regime = f"MIXED ({spring_subtype})"
            
            # --- Extract All 4 Institutional Tactics ---
            inst = compute_all_institutional_features(ticker, price, vols[curr], rel_vol=rel_vol[curr],
                                                      effort_vs_result=effort_vs_result, options_flow=flow,
                                                      current_time=now) if INST_ENGINE_ENABLED else {}

            # --- V13 Target Calculation ---
            if v13_custom_tp is not None and v13_custom_tp > price:
                tp = v13_custom_tp
                opt_target_r = round((tp - price) / risk, 2)
            elif ML_TARGET_OPT_ENABLED:
                opt_target_r = calculate_optimal_target_r(
                    atr_expansion=atr_expansion,
                    test_vol_ratio=test_vol_ratio,
                    dealer_gamma_regime=inst.get('dealer_gamma_regime', 0),
                    gamma_wall_dist_pct=inst.get('gamma_wall_dist_pct', 0.0),
                    institutional_block_ratio=inst.get('institutional_block_ratio', 1.0),
                    effort_vs_result=effort_vs_result,
                    cvd_delta_ratio=cvd_delta_ratio,
                    rvol_tod=rvol_tod,
                    penetration_depth_pct=penetration_depth_pct,
                    candle_clv=candle_clv,
                    consumed_atr=consumed_atr,
                    st_volume_ratio=st_volume_ratio,
                    vpoc_distance_pct=vpoc_distance_pct,
                    mtf_atr_ratio=mtf_atr_ratio,
                    trend_exhaustion=trend_exhaustion,
                    vix_slope=vix_slope,
                    rs_alpha=rs_alpha,
                    pcr=flow.get('put_call_ratio') if flow else 0.70,
                    vwap_slope=vwap_slope,
                    orb_regime_code=orb_regime_code,
                    atr_headroom=atr_headroom,
                    sector_ret_pct=sector_ret_pct,
                    sector_aligned=1 if sector_ret_pct >= 0.0 else 0
                )
                tp = price + (opt_target_r * risk)
            else:
                opt_target_r = 1.50
                tp = price + (opt_target_r * risk)
            if flow and flow.get('gamma_wall', 0) > price:
                gw = flow.get('gamma_wall', 0)
                gw_r = (gw - price) / risk if risk > 0 else 0
                if 1.05 <= gw_r <= 1.35:
                    tp = gw
                    opt_target_r = round(gw_r, 2)
                    
            reward = abs(tp - price)
            r_units = (reward / risk) if risk > 0 else 0

            # Calculate Real ML Model Win Probability with All Institutional Features
            ml_conf = calculate_ml_confidence(bars_in_regime, vwap_distance, atr_expansion, hour_of_day, "LONG",
                                              effort_vs_result=effort_vs_result, test_vol_ratio=test_vol_ratio,
                                              days_to_rebalance=inst.get('days_to_rebalance', 45),
                                              is_triple_witching=inst.get('is_triple_witching', 0),
                                              dealer_gamma_regime=inst.get('dealer_gamma_regime', 0),
                                              gamma_wall_dist_pct=inst.get('gamma_wall_dist_pct', 0.0),
                                              moc_surge_score=inst.get('moc_surge_score', 0.0),
                                              institutional_block_ratio=inst.get('institutional_block_ratio', 1.0),
                                              cvd_delta_ratio=cvd_delta_ratio,
                                              rvol_tod=rvol_tod,
                                              penetration_depth_pct=penetration_depth_pct,
                                              candle_clv=candle_clv,
                                              consumed_atr=consumed_atr,
                                              st_volume_ratio=st_volume_ratio,
                                              vpoc_distance_pct=vpoc_distance_pct,
                                              mtf_atr_ratio=mtf_atr_ratio,
                                              trend_exhaustion=trend_exhaustion,
                                              vix_slope=vix_slope,
                                              rs_alpha=rs_alpha,
                                              pcr=flow.get('put_call_ratio') if flow else 0.70,
                                              vwap_slope=vwap_slope,
                                              orb_regime_code=orb_regime_code,
                                              atr_headroom=atr_headroom,
                                              sector_ret_pct=sector_ret_pct,
                                              sector_aligned=1 if sector_ret_pct >= 0.0 else 0) if TRACKER_ENABLED else None

            min_req_r = 0.60 if interval == "1d" else MIN_R_UNITS
            if r_units < min_req_r:
                print(f"[{datetime.datetime.now().strftime('%H:%M:%S')}] FILTERED: {ticker} LONG - R-Units too low ({r_units:.2f}R < {min_req_r}R)")
                last_alerted[ticker] = current_time
                return

            # If this is a validated Second Spring / Secondary Test on an open position:
            if open_second_spring:
                if r_units < 0.55:
                    print(f"[{datetime.datetime.now().strftime('%H:%M:%S')}] 2nd Spring Pyramid Bypassed: {ticker} target too tight ({r_units:.2f}R < 0.55R)")
                    last_alerted[ticker] = current_time
                    return

                auto_executed = False
                auto_reason = None
                try:
                    from auto_buyer import execute_autonomous_second_spring_buy
                    auto_executed, auto_reason = execute_autonomous_second_spring_buy(
                        open_second_spring['id'], ticker, price, ml_conf, timeframe=interval
                    )
                except Exception as e:
                    print(f"[{datetime.datetime.now().strftime('%H:%M:%S')}] 2nd Spring Auto-Buy error: {e}")

                if TELEGRAM_ENABLED and not auto_executed:
                    if not (auto_reason and "940" in str(auto_reason)):
                        tg_trade_alert(ticker, "LONG (2nd SPRING / TEST)", price, open_second_spring['initial_stop_loss'], open_second_spring['take_profit'], regime, interval, flow, open_second_spring['id'], ml_confidence=ml_conf, auto_reason=auto_reason)
                last_alerted[ticker] = current_time
                return

            trade_id = None
            if TRACKER_ENABLED:
                q = get_public_quotes(ticker) if OPTIONS_ENABLED else {'bid_ask_ratio': None, 'spread_width_pct': None}
                trade_id = log_alert(ticker, "LONG", price, sl, tp, regime, interval,
                          flow.get('put_call_ratio') if flow else None,
                          flow.get('net_sentiment') if flow else None,
                          bars_in_regime,
                          vwap_distance=vwap_distance,
                          hour_of_day=hour_of_day,
                          spy_bullish=spy_bullish,
                          atr_expansion=atr_expansion,
                          bid_ask_ratio=q.get('bid_ask_ratio'),
                          spread_width_pct=q.get('spread_width_pct'),
                          implied_volatility=flow.get('atm_iv') if flow else None,
                          ml_confidence=ml_conf,
                          effort_vs_result=effort_vs_result,
                          test_vol_ratio=test_vol_ratio,
                          days_to_rebalance=inst.get('days_to_rebalance', 45),
                          is_triple_witching=inst.get('is_triple_witching', 0),
                          dealer_gamma_regime=inst.get('dealer_gamma_regime', 0),
                          gamma_wall_dist_pct=inst.get('gamma_wall_dist_pct', 0.0),
                          moc_surge_score=inst.get('moc_surge_score', 0.0),
                          institutional_block_ratio=inst.get('institutional_block_ratio', 1.0),
                          optimal_target_r=opt_target_r,
                          cvd_delta_ratio=cvd_delta_ratio,
                          rvol_tod=rvol_tod,
                          penetration_depth_pct=penetration_depth_pct,
                          candle_clv=candle_clv,
                          consumed_atr=consumed_atr,
                          st_volume_ratio=st_volume_ratio,
                          vpoc_distance_pct=vpoc_distance_pct,
                          mtf_atr_ratio=mtf_atr_ratio,
                          trend_exhaustion=trend_exhaustion,
                          vix_slope=vix_slope,
                          rs_alpha=rs_alpha,
                          vwap_slope=vwap_slope,
                          orb_regime_code=orb_regime_code,
                          atr_headroom=atr_headroom,
                          sector_ret_pct=sector_ret_pct,
                          sector_aligned=1 if sector_ret_pct >= 0.0 else 0)
            
            auto_executed = False
            auto_reason = None
            if trade_id:
                try:
                    from auto_buyer import execute_autonomous_spring_buy
                    auto_executed, auto_reason = execute_autonomous_spring_buy(trade_id, ticker, price, sl, tp, ml_conf, timeframe=interval, target_r=r_units)
                except Exception as e:
                    print(f"[{datetime.datetime.now().strftime('%H:%M:%S')}] Auto-buyer hook error: {e}")

            if TELEGRAM_ENABLED and not auto_executed:
                tg_trade_alert(ticker, f"LONG ({spring_subtype.upper()})", price, sl, tp, regime, interval, flow, trade_id, ml_confidence=ml_conf, auto_reason=auto_reason)
                if TRACKER_ENABLED and trade_id: mark_trade_alerted(trade_id)
            elif TRACKER_ENABLED and trade_id:
                mark_trade_alerted(trade_id)
            last_alerted[ticker] = current_time
            
        elif is_utad and (current_time - last_alerted.get(ticker, 0) > 900):
            if TRACKER_ENABLED and (has_open_alerted_trade(ticker, interval) or has_open_trade(ticker, interval)):
                print(f"[{datetime.datetime.now().strftime('%H:%M:%S')}] BLOCKED DUPLICATE: {ticker} already has active open trade on {interval}")
                last_alerted[ticker] = current_time
                return

            # Short Timing Gate 1: Morning Expansion Shield (no shorts before 10:30 AM EST on any timeframe)
            if (now.hour == 9 or (now.hour == 10 and now.minute < 30)):
                print(f"[{datetime.datetime.now().strftime('%H:%M:%S')}] MORNING EXPANSION SHIELD: {ticker} short suppressed before 10:30 AM EST")
                return

            # Short Timing Gate 2: Lunch Lull Shield (no shorts 12:30 - 1:30 PM EST)
            if interval == "5m" and ((now.hour == 12 and now.minute >= 30) or (now.hour == 13 and now.minute < 30)):
                print(f"[{datetime.datetime.now().strftime('%H:%M:%S')}] LUNCH LULL SHIELD: {ticker} short suppressed during 12:30-1:30 PM EST")
                return

            # Short VWAP Gate: Never short runaway parabolic stocks > 2.2% above VWAP
            if vwap_distance > 2.2:
                print(f"[{datetime.datetime.now().strftime('%H:%M:%S')}] VWAP RUNAWAY SHIELD: {ticker} short suppressed (VWAP Dist: {vwap_distance:+.2f}% > +2.2%)")
                return

            # Short Macro Market Gate: In a Bullish SPY regime, only short if stock shows relative weakness below VWAP
            if spy_bullish and vwap_distance > 0.0:
                print(f"[{datetime.datetime.now().strftime('%H:%M:%S')}] MACRO TIDE SHIELD: {ticker} short suppressed - SPY is Bullish and stock is above VWAP ({vwap_distance:+.2f}%)")
                return

            flow = None
            if OPTIONS_ENABLED:
                flow = get_options_flow(ticker)
                if flow.get('put_call_ratio', 0) < 0.7:
                    print(f"[{datetime.datetime.now().strftime('%H:%M:%S')}] BLOCKED: {ticker} SHORT - P/C: {flow.get('put_call_ratio')}")
                    last_alerted[ticker] = current_time
                    return
                    
            price = closes[curr]
            # Structural Invalidation Stop Loss: Anchored strictly at the physical UTAD peak
            sl = max(utad_peak, highs[curr]) * (1.0 + SL_BUFFER)
            risk = abs(sl - price)
            if risk <= 0.001:
                return

            regime = "DISTRIBUTION (LPSY Confirmed)" if u9[curr] and u14[curr] else "MIXED"
            
            # --- Extract All 4 Institutional Tactics ---
            inst = compute_all_institutional_features(ticker, price, vols[curr], rel_vol=rel_vol[curr],
                                                      effort_vs_result=effort_vs_result, options_flow=flow,
                                                      current_time=now) if INST_ENGINE_ENABLED else {}

            # --- ML Dynamic Sweet-Spot Target Optimization [1.05R to 1.35R] ---
            if ML_TARGET_OPT_ENABLED:
                opt_target_r = calculate_optimal_target_r(
                    atr_expansion=atr_expansion,
                    test_vol_ratio=test_vol_ratio,
                    dealer_gamma_regime=inst.get('dealer_gamma_regime', 0),
                    gamma_wall_dist_pct=inst.get('gamma_wall_dist_pct', 0.0),
                    institutional_block_ratio=inst.get('institutional_block_ratio', 1.0),
                    effort_vs_result=effort_vs_result,
                    cvd_delta_ratio=cvd_delta_ratio,
                    rvol_tod=rvol_tod,
                    penetration_depth_pct=0.0,
                    candle_clv=candle_clv,
                    consumed_atr=consumed_atr,
                    st_volume_ratio=st_volume_ratio,
                    vpoc_distance_pct=vpoc_distance_pct,
                    mtf_atr_ratio=mtf_atr_ratio,
                    trend_exhaustion=trend_exhaustion,
                    vix_slope=vix_slope,
                    rs_alpha=rs_alpha,
                    pcr=flow.get('put_call_ratio') if flow else 0.70,
                    vwap_slope=vwap_slope,
                    orb_regime_code=orb_regime_code,
                    atr_headroom=atr_headroom,
                    sector_ret_pct=sector_ret_pct,
                    sector_aligned=1 if sector_ret_pct <= 0.0 else 0
                )
            else:
                opt_target_r = 1.15
                
            tp = price - (opt_target_r * risk)
            if flow and flow.get('gamma_wall', 0) < price and flow.get('gamma_wall', 0) > 0:
                gw = flow.get('gamma_wall', 0)
                gw_r = (price - gw) / risk if risk > 0 else 0
                if 1.05 <= gw_r <= 1.35:
                    tp = gw
                    opt_target_r = round(gw_r, 2)
                    
            reward = abs(price - tp)
            r_units = (reward / risk) if risk > 0 else 0

            # Calculate Real ML Model Win Probability with All Institutional Features
            ml_conf = calculate_ml_confidence(bars_in_regime, vwap_distance, atr_expansion, hour_of_day, "SHORT",
                                              effort_vs_result=effort_vs_result, test_vol_ratio=test_vol_ratio,
                                              days_to_rebalance=inst.get('days_to_rebalance', 45),
                                              is_triple_witching=inst.get('is_triple_witching', 0),
                                              dealer_gamma_regime=inst.get('dealer_gamma_regime', 0),
                                              gamma_wall_dist_pct=inst.get('gamma_wall_dist_pct', 0.0),
                                              moc_surge_score=inst.get('moc_surge_score', 0.0),
                                              institutional_block_ratio=inst.get('institutional_block_ratio', 1.0),
                                              cvd_delta_ratio=cvd_delta_ratio,
                                              rvol_tod=rvol_tod,
                                              penetration_depth_pct=0.0,
                                              candle_clv=candle_clv,
                                              consumed_atr=consumed_atr,
                                              st_volume_ratio=st_volume_ratio,
                                              vpoc_distance_pct=vpoc_distance_pct,
                                              mtf_atr_ratio=mtf_atr_ratio,
                                              trend_exhaustion=trend_exhaustion,
                                              vix_slope=vix_slope,
                                              rs_alpha=rs_alpha,
                                              pcr=flow.get('put_call_ratio') if flow else 0.70,
                                              vwap_slope=vwap_slope,
                                              orb_regime_code=orb_regime_code,
                                              atr_headroom=atr_headroom,
                                              sector_ret_pct=sector_ret_pct,
                                              sector_aligned=1 if sector_ret_pct <= 0.0 else 0) if TRACKER_ENABLED else None

            if r_units < MIN_R_UNITS:
                print(f"[{datetime.datetime.now().strftime('%H:%M:%S')}] FILTERED: {ticker} SHORT - R-Units too low ({r_units:.2f}R < {MIN_R_UNITS}R)")
                last_alerted[ticker] = current_time
                return

            trade_id = None
            if TRACKER_ENABLED:
                q = get_public_quotes(ticker) if OPTIONS_ENABLED else {'bid_ask_ratio': None, 'spread_width_pct': None}
                trade_id = log_alert(ticker, "SHORT", price, sl, tp, regime, interval,
                          flow.get('put_call_ratio') if flow else None,
                          flow.get('net_sentiment') if flow else None,
                          bars_in_regime,
                          vwap_distance=vwap_distance,
                          hour_of_day=hour_of_day,
                          spy_bullish=spy_bullish,
                          atr_expansion=atr_expansion,
                          bid_ask_ratio=q.get('bid_ask_ratio'),
                          spread_width_pct=q.get('spread_width_pct'),
                          implied_volatility=flow.get('atm_iv') if flow else None,
                          ml_confidence=ml_conf,
                          effort_vs_result=effort_vs_result,
                          test_vol_ratio=test_vol_ratio,
                          days_to_rebalance=inst.get('days_to_rebalance', 45),
                          is_triple_witching=inst.get('is_triple_witching', 0),
                          dealer_gamma_regime=inst.get('dealer_gamma_regime', 0),
                          gamma_wall_dist_pct=inst.get('gamma_wall_dist_pct', 0.0),
                          moc_surge_score=inst.get('moc_surge_score', 0.0),
                          institutional_block_ratio=inst.get('institutional_block_ratio', 1.0),
                          optimal_target_r=opt_target_r,
                          cvd_delta_ratio=cvd_delta_ratio,
                          rvol_tod=rvol_tod,
                          penetration_depth_pct=0.0,
                          candle_clv=candle_clv,
                          consumed_atr=consumed_atr,
                          st_volume_ratio=st_volume_ratio,
                          vpoc_distance_pct=vpoc_distance_pct,
                          mtf_atr_ratio=mtf_atr_ratio,
                          trend_exhaustion=trend_exhaustion,
                          vix_slope=vix_slope,
                          rs_alpha=rs_alpha,
                          vwap_slope=vwap_slope,
                          orb_regime_code=orb_regime_code,
                          atr_headroom=atr_headroom,
                          sector_ret_pct=sector_ret_pct,
                          sector_aligned=1 if sector_ret_pct <= 0.0 else 0)
            
            if TELEGRAM_ENABLED:
                tg_trade_alert(ticker, "SHORT (UTAD)", price, sl, tp, regime, interval, flow, trade_id, ml_confidence=ml_conf)
                if TRACKER_ENABLED and trade_id: mark_trade_alerted(trade_id)
            last_alerted[ticker] = current_time
    except Exception as e:
        pass

# ===================================================================
# PUBLIC.COM LIVE MARKET SCANNER (Primary Data Feed)
# ===================================================================
async def scan_market_public(interval, lookback):
    from priority_queue import get_active_5m_tickers
    is_high_priority = interval in ('1m', '5m')

    if interval == '5m':
        scan_tickers = get_active_5m_tickers(TICKERS)
        tier_label = f"Dynamic Fast Queue ({len(scan_tickers)} tickers)"
    else:
        # Start with active 5m priority tickers first (built from cache in 0ms), then continue through rest of universe
        fast_list = get_active_5m_tickers(TICKERS)
        fast_set = set(fast_list)
        scan_tickers = fast_list + [t for t in TICKERS if t not in fast_set]
        tier_label = f"Full Universe ({len(scan_tickers)} tickers, Priority-First + Pause/Resume)"

    if is_high_priority:
        PRIORITY_SCAN_ACTIVE.set()

    try:
        print(f"\n[{get_market_now().strftime('%H:%M:%S')}] [PUBLIC.COM LIVE] Streaming {tier_label} on {interval}...")
        try:
            spy_bullish, spy_30m_ret, vix_slope = get_macro_context()
        except Exception:
            spy_bullish = await get_spy_trend_public()
            spy_30m_ret = 0.0
            vix_slope = 0.0
        now = get_market_now()
        hour_of_day = now.hour + now.minute / 60.0
        
        count = 0
        async for ticker, df in stream_ticker_bars(
            scan_tickers,
            interval=interval,
            delay_ms=0.08,
            respect_priority_pause=(not is_high_priority)
        ):
            count += 1
            evaluate_ticker_data(ticker, df, interval, lookback, spy_bullish, hour_of_day, now, spy_30m_ret, vix_slope)

        try:
            from priority_queue import flush_priority_queue
            flush_priority_queue()
        except Exception:
            pass

        print(f"[{get_market_now().strftime('%H:%M:%S')}] [PUBLIC.COM LIVE] Finished {count} tickers on {interval}.")
    finally:
        if is_high_priority:
            PRIORITY_SCAN_ACTIVE.clear()

# Pure Public.com scanner entrypoint (Zero Yahoo Finance)
def scan_market(interval, period, lookback):
    import asyncio
    asyncio.run(scan_market_public(interval, lookback))

def scan_hot_boundary_touch_20s():
    """
    Ultra-lightweight 20-second intra-candle sniper check between 5-minute boundaries:
    1. Pulls 1 single batched live-price quote call for the Priority Queue (0.2s).
    2. Filters ONLY for tickers currently within 0.75% of range_low / range_high (or tagged HOT_SPRING / HOT_UTAD), capped at top 8.
    3. Evaluates fresh 5m bars ONLY on those 1-8 active boundary-touch stocks (<0.8s total) without blocking Engine 2!
    """
    try:
        from priority_queue import get_priority_queue, flush_priority_queue
        from public_executor import get_live_prices
        q_items = get_priority_queue()
        if not q_items:
            return
        q_map = {it['ticker'].upper(): it for it in q_items if it.get('ticker')}
        live_prices = get_live_prices(list(q_map.keys()))
        hot_candidates = []
        for sym, item in q_map.items():
            tr_low = float(item.get('tr_low') or 0.0)
            tr_high = float(item.get('tr_high') or 0.0)
            px = float(live_prices.get(sym) or item.get('price') or 0.0)
            if px <= 0:
                continue
            dist_low = ((px - tr_low) / px * 100.0) if tr_low > 0 else 99.0
            dist_high = ((tr_high - px) / px * 100.0) if tr_high > 0 else 99.0
            min_dist = min(abs(dist_low), abs(dist_high))
            if (-0.6 <= dist_low <= 0.75) or (-0.6 <= dist_high <= 0.75) or item.get('status') in ('HOT_SPRING', 'HOT_UTAD'):
                hot_candidates.append((min_dist, sym))
        if not hot_candidates:
            return
        hot_candidates.sort(key=lambda x: x[0])
        top_hot = [sym for _, sym in hot_candidates[:8]]
        spy_bullish, spy_30m_ret, vix_slope = get_macro_context()
        now = get_market_now()
        hour_of_day = now.hour + now.minute / 60.0
        for sym in top_hot:
            df = get_public_bars_sync(sym, '5m')
            if df is not None and not df.empty:
                evaluate_ticker_data(sym, df, '5m', 200, spy_bullish, hour_of_day, now, spy_30m_ret, vix_slope)
        flush_priority_queue()
    except Exception:
        pass


last_report_date = None
reports_sent = {"morning": False, "lunch": False, "power": False}

def send_market_report(session_name):
    print(f"[{datetime.datetime.now().strftime('%H:%M:%S')}] Generating {session_name} Report via Public.com...")
    scan_tickers = TICKERS[:25]
    exhausted = []
    for ticker in scan_tickers:
        try:
            df = get_public_bars_sync(ticker, '1h')
            if df is None or df.empty or len(df) < 50:
                continue
            highs = df['High'].values.flatten().astype(float)
            lows = df['Low'].values.flatten().astype(float)
            closes = df['Close'].values.flatten().astype(float)
            
            u9 = get_supertrend(highs, lows, closes, 9, 9.0)
            u14 = get_supertrend(highs, lows, closes, 14, 14.0)
            
            is_bull = u9[-1] and u14[-1]
            is_bear = not u9[-1] and not u14[-1]
            bars = 0
            if is_bull or is_bear:
                for i in range(len(u9)-1, -1, -1):
                    if (is_bull and u9[i] and u14[i]) or (is_bear and not u9[i] and not u14[i]): bars += 1
                    else: break
                    
            if bars >= 20:
                regime = "BULLISH" if is_bull else "BEARISH"
                target = "UTAD (Short)" if is_bull else "SPRING (Long)"
                exhausted.append((ticker, regime, bars, target))
        except Exception:
            pass
            
    exhausted.sort(key=lambda x: x[2], reverse=True)
    
    body = f"WYCKOFF MARKET RADAR: {session_name}\n"
    body += "------------------------------------------------------\n"
    body += "Most structurally exhausted stocks to stalk:\n\n"
    
    if not exhausted:
        body += "No stocks showing significant exhaustion (>= 20 bars).\n"
    else:
        for t in exhausted[:5]:
            body += f"- {t[0]}: {t[1]} Regime ({t[2]} bars exhausted). Stalk for {t[3]}.\n"
            
    body += "\nReminder: Wait for the Micro Spark (1,1) to confirm the entry!\n"
    
    msg = MIMEMultipart()
    msg['From'] = GMAIL_USER
    msg['To'] = DESTINATION_EMAIL
    msg['Subject'] = f"WYCKOFF RADAR: {session_name} Update"
    msg.attach(MIMEText(body, 'plain', 'utf-8'))
    
    try:
        print(f"[{datetime.datetime.now().strftime('%H:%M:%S')}] {session_name} REPORT SENT!")
    except Exception as e:
        print(f"Error sending report: {e}")
    
    if TELEGRAM_ENABLED:
        try:
            tg_radar(exhausted[:5], session_name)
            print(f"[{get_market_now().strftime('%H:%M:%S')}] Telegram Radar sent for {session_name}!")
        except Exception as e:
            print(f"Error sending Telegram radar: {e}")

def send_daily_recap():
    print(f"[{datetime.datetime.now().strftime('%H:%M:%S')}] Generating Daily Recap via Public.com...")
    scan_tickers = TICKERS[:25]
    exhausted = []
    for ticker in scan_tickers:
        try:
            df = get_public_bars_sync(ticker, '1h')
            if df is None or df.empty or len(df) < 50:
                continue
            highs = df['High'].values.flatten().astype(float)
            lows = df['Low'].values.flatten().astype(float)
            closes = df['Close'].values.flatten().astype(float)
            
            u9 = get_supertrend(highs, lows, closes, 9, 9.0)
            u14 = get_supertrend(highs, lows, closes, 14, 14.0)
            
            is_bull = u9[-1] and u14[-1]
            is_bear = not u9[-1] and not u14[-1]
            bars = 0
            if is_bull or is_bear:
                for i in range(len(u9)-1, -1, -1):
                    if (is_bull and u9[i] and u14[i]) or (is_bear and not u9[i] and not u14[i]): bars += 1
                    else: break
                    
            if bars >= 20:
                regime = "BULLISH" if is_bull else "BEARISH"
                target = "UTAD (Short)" if is_bull else "SPRING (Long)"
                exhausted.append((ticker, regime, bars, target))
        except Exception:
            pass
            
    exhausted.sort(key=lambda x: x[2], reverse=True)
    
    body = "END OF DAY WYCKOFF RECAP & WATCHLIST FOR TOMORROW\n"
    body += "=================================================\n\n"
    
    if not exhausted:
        body += "No major exhaustion setups identified. Market is mixed.\n"
    else:
        body += "TOP COILED SETUPS TO WATCH:\n"
        for i, t in enumerate(exhausted[:5]):
            body += f"{i+1}. {t[0]} - {t[2]} bars deep in a {t[1]} regime. Stalking for a {t[3]}.\n"
            
    body += "\nGAME PLAN: Do not front-run! Wait for the Micro Supertrend confirmation.\n"
    
    msg = MIMEMultipart()
    msg['From'] = GMAIL_USER
    msg['To'] = DESTINATION_EMAIL
    msg['Subject'] = "WYCKOFF: Daily Recap & Tomorrow's Watchlist"
    msg.attach(MIMEText(body, 'plain', 'utf-8'))
    
    try:
        print(f"[{datetime.datetime.now().strftime('%H:%M:%S')}] Daily Recap Sent!")
    except Exception as e:
        print(f"Error sending recap: {e}")

def send_ai_progress_report(trigger_reason="Daily Post-Market Evolution"):
    print(f"[{datetime.datetime.now().strftime('%H:%M:%S')}] Running AI Evolution Engine...")
    try:
        from wyckoff_ml_engine import train_and_upgrade_model
        success, report = train_and_upgrade_model(trigger_reason)
        if success and TELEGRAM_ENABLED:
            from telegram_notifier import send_message
            send_message(report)
            print(f"[{datetime.datetime.now().strftime('%H:%M:%S')}] AI Evolution Report sent to Telegram!")
    except Exception as e:
        print(f"Error running AI evolution engine: {e}")

if __name__ == "__main__":
    print("========================================")
    print("WYCKOFF LIVE ALERT BOT v12.0 (100% PUBLIC.COM)")
    print("========================================")
    print(f"Targeting: {len(TICKERS)} Institutional Equities")
    print(f"Data: 100% Public.com Native API (Zero Yahoo Finance) + Priority Preemption")
    print(f"Intervals: 5m (Priority), 15m (Pause/Resume + Cache Resample), 1h & 1d (Offset Down-Periods)")
    print("Bot is now running. Press Ctrl+C to stop.\n")
    
    # Send initial report on boot
    if TELEGRAM_ENABLED:
        from telegram_notifier import send_message
        send_message("Wyckoff Bot v12.0 (100% Public.com Native + Priority Preemption Scheduler) initialized.")
    

    try:
        from exit_guardian import start_guardian_daemon
        start_guardian_daemon()
    except Exception as e:
        print(f"Error launching Exit Guardian daemon: {e}")

    # Launch Engine 2: Background Multi-Timeframe (15m/1h/1d) & Broad 5M Universe Sweeper via Public.com API
    # Coordinates with Engine 1 via PRIORITY_SCAN_ACTIVE so 15m/1h/1d automatically PAUSE whenever 5m runs and RESUME after.
    def start_broad_5m_sweeper():
        import threading
        import asyncio
        from priority_queue import get_active_5m_tickers, flush_priority_queue

        async def _sweep_remaining_5m_async():
            fast_set = set(get_active_5m_tickers(TICKERS))
            rem_tickers = [t for t in TICKERS if t not in fast_set]
            if not rem_tickers:
                return
            try:
                spy_bullish, spy_30m_ret, vix_slope = get_macro_context()
            except Exception:
                spy_bullish = await get_spy_trend_public()
                spy_30m_ret = 0.0
                vix_slope = 0.0
            now = get_market_now()
            hour_of_day = now.hour + now.minute / 60.0
            count = 0
            async for sym, df in stream_ticker_bars(
                rem_tickers,
                interval='5m',
                delay_ms=0.14,
                respect_priority_pause=True,
                concurrency=3
            ):
                count += 1
                evaluate_ticker_data(sym, df, '5m', 200, spy_bullish, hour_of_day, now, spy_30m_ret, vix_slope)
            try:
                flush_priority_queue()
            except Exception:
                pass
            print(f"[{get_market_now().strftime('%H:%M:%S')}] [Engine 2] Completed full 5m universe sweep (+{count} remaining tickers -> all {len(TICKERS)} cached).")

        def sweeper_loop():
            print(f"[Engine 2] Full-Universe 5M Refresh + Zero-Call 15m/1h/1d Cache Synthesizer started ({len(TICKERS)} stocks).")
            last_swept_5m_slot = None
            while True:
                try:
                    now = get_market_now()
                    is_mkt_open = is_market_day(now.date())
                    is_scanning_hours = is_mkt_open and (7 <= now.hour < 17)
                    if is_scanning_hours:
                        # 1. Wait if Engine 1 is currently executing the Top-60 high-priority 5m scan (~11.5s)
                        while PRIORITY_SCAN_ACTIVE.is_set():
                            time.sleep(0.25)

                        now = get_market_now()
                        slot_5m = (now.date(), now.hour, (now.minute // 5) * 5)

                        # 2. Every 5-minute slot: right after Top 60 finish (~11.5s), sweep the remaining ~551 tickers on 5m (~105s)
                        # so ALL 611 tickers have fresh 5m bars in _BAR_CACHE every 5 minutes!
                        if last_swept_5m_slot != slot_5m:
                            last_swept_5m_slot = slot_5m
                            asyncio.run(_sweep_remaining_5m_async())

                        # 3. A. 15m scan on 15m quarters (0, 15, 30, 45) — built 100% from the fresh 611-ticker 5m cache in <2.5s (0 API calls)!
                        now = get_market_now()
                        current_quarter = (now.minute // 15) * 15
                        if not reports_sent.get(f"m15_{current_quarter}", False):
                            reports_sent[f"m15_{current_quarter}"] = True
                            for m in [0, 15, 30, 45]:
                                if m != current_quarter:
                                    reports_sent[f"m15_{m}"] = False
                            scan_market('15m', '20d', 80)

                        # 4. B. 1h scan once per hour — built 100% from the fresh 611-ticker 5m cache in <2.0s (0 API calls)!
                        now = get_market_now()
                        if now.minute < 15 and not reports_sent.get("hourly_1h_scanned", False):
                            reports_sent["hourly_1h_scanned"] = True
                            scan_market('1h', '60d', 100)
                        elif now.minute >= 15:
                            reports_sent["hourly_1h_scanned"] = False

                        # 5. C. 1d Stage-2 Swing scanned 3x a day (9:52 AM post-open settle, 1:03 PM, 3:45 PM MOC window EST)
                        now = get_market_now()
                        is_open_scan = (now.hour == 9 and 51 <= now.minute <= 59 and not reports_sent.get("daily_open", False))
                        is_mid_scan  = (now.hour == 13 and 0 <= now.minute <= 14 and not reports_sent.get("daily_mid", False))
                        is_close_scan = (now.hour == 15 and 42 <= now.minute <= 54 and not reports_sent.get("daily_close", False))
                        if is_open_scan:
                            reports_sent["daily_open"] = True
                            scan_market('1d', '2y', 100)
                        elif is_mid_scan:
                            reports_sent["daily_mid"] = True
                            scan_market('1d', '2y', 100)
                        elif is_close_scan:
                            reports_sent["daily_close"] = True
                            scan_market('1d', '2y', 100)

                        time.sleep(2.0)
                    else:
                        time.sleep(60)
                except Exception as ex:
                    print(f"[Engine 2 Sweeper Notice]: {ex}")
                    time.sleep(15)

        t = threading.Thread(target=sweeper_loop, daemon=True, name="Broad5MSweeperThread")
        t.start()

    try:
        start_broad_5m_sweeper()
    except Exception as e_sw:
        print(f"Error launching Broad 5M Sweeper: {e_sw}")

    # Immediate start of live scanner without blocking boot
    print(f"[{get_market_now().strftime('%H:%M:%S')}] Entering live market scanning loop (Engine 1: True 5-Minute Boundary Cadence with Engine 2 Preemption)...")
    last_5m_slot = None
    
    while True:
        check_telegram_commands()
        
        now = get_market_now()
        # Market Hours & Pre-Market Setup Tracking:
        # Pre-Market 5M Fast Queue setup tracking runs Mon-Fri 7:00 AM - 5:00 PM EST
        is_mkt_open = is_market_day(now.date())
        is_scanning_hours = is_mkt_open and (7 <= now.hour < 17)
        is_regular_market = is_mkt_open and ((now.hour > 9 or (now.hour == 9 and now.minute >= 30)) and (now.hour < 16))

        if is_scanning_hours:
            current_5m_slot = (now.date(), now.hour, (now.minute // 5) * 5)
            # 1. On 5-minute candle boundaries (:00, :05, :10, :15...): Full 5m Priority Queue refresh
            if last_5m_slot != current_5m_slot:
                last_5m_slot = current_5m_slot
                scan_market('5m', '5d', 200)
            else:
                # 2. Every 20 seconds in between: 0.2s batched live-quote check -> only pulls bars for the 1-8 stocks actively touching range_low/range_high!
                scan_hot_boundary_touch_20s()
        else:
            print(f"[{now.strftime('%H:%M:%S')}] Outside scanning hours (Mon-Fri 7:00am-5:00pm EST). Scan paused.")
        
        if TELEGRAM_ENABLED:
            try:
                from telegram_notifier import check_callbacks
                check_callbacks()
            except Exception as e:
                pass
                
        if TRACKER_ENABLED and is_mkt_open:
            try:
                # Feature 3: Auto-Sync with Public.com live portfolio
                newly_active = sync_public_positions()
                for t_id, sym in newly_active:
                    sync_msg = f"🔗 Public.com Auto-Sync: Detected live position in {sym}!\nMarked ACTIVE in Wyckoff Tracker. Exit monitoring is now live."
                    print(f"[{datetime.datetime.now().strftime('%H:%M:%S')}] {sync_msg}")
                    if TELEGRAM_ENABLED:
                        from telegram_notifier import send_message
                        send_message(sync_msg)

                closed = check_open_trades()
                for t in closed:
                    # Feature 1: Breakeven Stop Ratchet event
                    if t.get('is_breakeven'):
                        b_msg = f"🛡️ BREAKEVEN RATCHET: {t.get('ticker')} is up +{t.get('current_r', 0):.1f}R!\nStop Loss moved to Entry (${t.get('entry_price', 0):.2f}). Risk is now $0.00!"
                        print(f"[{datetime.datetime.now().strftime('%H:%M:%S')}] {b_msg}")
                        # Suppress paper breakeven Telegram alerts; live trades are handled by exit_guardian
                        continue

                    msg = f"Trade Closed: {t.get('ticker', '?')} -> {t.get('outcome', '?')} ({t.get('pnl_r', 0):+.1f}R)"
                    print(f"[{datetime.datetime.now().strftime('%H:%M:%S')}] {msg}")
                    
                    # Live broker trades (user_active=1) are handled exclusively by exit_guardian
                    # (5-tier scaling, breakeven stop, and 15% uncapped runner).
                    # Paper exit alerts are suppressed to keep Telegram strictly reserved for live trades.
                    try:
                        import config_manager
                        cfg = config_manager.load_config()
                        paper_alerts_on = cfg.get("telegram_paper_alerts", False)
                    except Exception:
                        paper_alerts_on = False

                    if paper_alerts_on and t.get('telegram_alerted') == 1 and TELEGRAM_ENABLED:
                        from telegram_notifier import send_message, TELEGRAM_CHAT_ID_DAY
                        outcome_str = t.get('outcome', 'CLOSED')
                        pnl_val = t.get('pnl_r', 0) or 0.0
                        emoji = "🎉" if outcome_str == 'WIN' else ("🛡️" if outcome_str == 'BREAKEVEN' else "🚨")
                        alert_msg = f"{emoji} PAPER EXIT ALERT: {t.get('ticker')} ({outcome_str})\nReturn: {pnl_val:+.2f}R Units"
                        send_message(alert_msg)
                        if TELEGRAM_CHAT_ID_DAY:
                            send_message(alert_msg, chat_id=TELEGRAM_CHAT_ID_DAY)
            except: pass
        
        now = get_market_now()
        current_date = now.date()
        
        if last_report_date != current_date:
            reports_sent = {
                "morning": False, "lunch": False, "power": False, "ai": False, "recap": False,
                "daily_open": False, "daily_mid": False, "daily_close": False, "hourly_1h_scanned": False
            }
            last_report_date = current_date
            
        if is_mkt_open:
            if now.hour == 9 and 15 <= now.minute < 30 and not reports_sent["morning"]:
                send_market_report("Pre-Market (9:15 AM)")
                reports_sent["morning"] = True
            elif now.hour == 12 and 30 <= now.minute < 45 and not reports_sent["lunch"]:
                send_market_report("Mid-Day (12:30 PM)")
                reports_sent["lunch"] = True
            elif now.hour == 14 and 45 <= now.minute < 59 and not reports_sent["power"]:
                send_market_report("Power Hour (2:45 PM)")
                reports_sent["power"] = True
            elif now.hour == 16 and 15 <= now.minute < 30 and not reports_sent.get("ai", False):
                send_ai_progress_report()
                reports_sent["ai"] = True
            elif now.hour == 16 and 30 <= now.minute < 45 and not reports_sent.get("recap", False):
                send_daily_recap()
                reports_sent["recap"] = True
            
        # Rolling safety backup of the live trade DB (consistent online snapshot, rate-limited to ~30 min)
        try:
            from data_paths import backup_db
            backup_db()
        except Exception:
            pass

        # Engine 1 Cadence: 20 seconds during active scanning hours (7:00 AM - 5:00 PM EST), 300s outside
        if is_scanning_hours:
            time.sleep(20)
        else:
            time.sleep(300)
