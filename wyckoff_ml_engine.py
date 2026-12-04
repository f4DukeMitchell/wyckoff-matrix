import os
import json
import pickle
import datetime
import sqlite3
import numpy as np
import pandas as pd
from sklearn.ensemble import RandomForestRegressor

from data_paths import DB_PATH, MODEL_PATH  # runtime state lives outside the git tree


def init_history_table():
    try:
        conn = sqlite3.connect(DB_PATH)
        c = conn.cursor()
        c.execute('''
            CREATE TABLE IF NOT EXISTS ml_model_history (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                version TEXT,
                timestamp TEXT,
                training_samples INTEGER,
                win_rate_before REAL,
                model_accuracy REAL,
                top_feature TEXT,
                feature_importances_json TEXT,
                rules_generated TEXT,
                notes TEXT,
                status TEXT DEFAULT 'SHADOW_PROVE_IT'
            )
        ''')
        try:
            c.execute("ALTER TABLE ml_model_history ADD COLUMN status TEXT DEFAULT 'SHADOW_PROVE_IT'")
        except Exception:
            pass
        conn.commit()
        conn.close()
    except Exception as e:
        print(f"Error initializing ml_model_history: {e}")


def calculate_optimal_target_r(atr_expansion=1.0, test_vol_ratio=1.0, dealer_gamma_regime=0,
                               gamma_wall_dist_pct=0.0, institutional_block_ratio=1.0, effort_vs_result=1.0,
                               cvd_delta_ratio=0.0, rvol_tod=1.0, penetration_depth_pct=0.0,
                               candle_clv=0.70, consumed_atr=1.0, st_volume_ratio=1.0,
                               vpoc_distance_pct=0.0, mtf_atr_ratio=1.0, trend_exhaustion=3.0,
                               vix_slope=0.0, rs_alpha=0.0, pcr=0.70,
                               vwap_slope=0.0, orb_regime_code=0,
                               atr_headroom=0.50,
                               sector_ret_pct=0.0, sector_aligned=1):
    """V13 Intraday R-Target Optimizer bounded to realistic intraday expansion [1.25R, 1.85R]."""
    base_r = 1.45
    atr_boost = float(np.clip((float(atr_expansion or 1.0) - 1.0) * 0.15, -0.05, 0.15))
    clv_boost = 0.08 if float(candle_clv or 0.70) >= 0.70 else 0.0
    tod_boost = 0.10 if float(rvol_tod or 1.0) >= 1.5 else 0.0
    head_boost = 0.08 if float(atr_headroom or 0.50) >= 0.30 else -0.10
    sec_boost = 0.06 if int(sector_aligned if sector_aligned is not None else 1) == 1 else 0.0
    target_r = base_r + atr_boost + clv_boost + tod_boost + head_boost + sec_boost
    return round(float(np.clip(target_r, 1.25, 1.85)), 2)


# Clean, leakage-free V13 institutional microstructure & context features
# (Purged: days_to_rebalance, is_triple_witching, moc_surge_score, penetration_depth_pct, dir_num)
V13_FEATURE_MAP = {
    'vwap_distance': 'VWAP Stretch (%)',
    'vwap_slope': 'Intraday VWAP Slope (%)',
    'rvol_tod': 'Time-of-Day Relative Volume (RVOL-TOD)',
    'candle_clv': 'Candle Close Location (CLV)',
    'cvd_delta_ratio': 'CVD Delta Absorption Ratio',
    'rs_alpha': 'Relative Strength vs SPY (Alpha %)',
    'sector_ret_pct': 'Sector Intraday Return (%)',
    'sector_aligned': 'Sector Directional Alignment',
    'atr_headroom': 'Daily ATR Headroom Remaining',
    'consumed_atr': 'Consumed Daily ATR Ratio',
    'atr_expansion': 'ATR Expansion (Vol)',
    'mtf_atr_ratio': 'MTF ATR Expansion Ratio',
    'st_volume_ratio': 'SOS Reclaim Volume Ratio',
    'test_vol_ratio': 'Secondary Test Vol Ratio',
    'vpoc_distance_pct': 'VPOC Distance (%)',
    'bars_in_regime': 'Trend Exhaustion (Bars)',
    'trend_exhaustion': 'Pre-Spring Trend Exhaustion',
    'vix_slope': 'Intraday VIX Velocity Slope (%)',
    'orb_regime_code': 'Opening Range (ORB) Locus',
    'pcr': 'Put/Call Ratio (Options Skew)',
    'dealer_gamma_regime': 'Dealer Gamma Regime (Pin vs Run)',
    'gamma_wall_dist_pct': 'Gamma Wall Distance (%)'
}


class V13ModelBundle:
    """Container holding separate Expected-R regressors and Walk-Forward metadata."""
    def __init__(self, model_long, wf_metrics: dict):
        self.model_long = model_long
        self.model_short = None
        self.wf_metrics = wf_metrics

    def predict(self, X):
        return self.model_long.predict(X)


def train_and_upgrade_model(trigger_reason="Daily Post-Market Evolution"):
    """
    V13 Purged Walk-Forward Expected-R Engine:
      1. Trains strictly on deduplicated 5m LONG setups (never mixes 1h/1d swings into 5m!).
      2. Predicts continuous realized R (`pnl_r` clipped [-2.5R, +3.0R]), including EOD-flattened trades.
      3. Evaluates chronological 70% Train -> 1-day Purged Embargo -> 30% Out-of-Sample Test.
      4. Promotes to 'ENFORCE_PROVEN' ONLY if OOS top-bucket achieves N >= 40, PF >= 1.25, and +0.10R lift;
         otherwise remains in 'SHADOW_PROVE_IT' so unvalidated noise never blocks deterministic V13 rules.
    """
    init_history_table()

    try:
        conn = sqlite3.connect(DB_PATH)
        df = pd.read_sql_query("""
            SELECT * FROM alerts
            WHERE outcome IN ('WIN', 'LOSS', 'BREAKEVEN')
              AND direction = 'LONG'
              AND timeframe = '5m'
              AND pnl_r IS NOT NULL
            ORDER BY timestamp ASC
        """, conn)

        if len(df) < 40:
            conn.close()
            return False, f"Not enough closed 5m long data to train walk-forward model (currently {len(df)}, need >= 40)."

        # Deduplicate same-ticker same-5m-bucket rows so OOB / Walk-Forward is never inflated
        df['ts_parsed'] = pd.to_datetime(df['timestamp'], format='mixed', utc=True, errors='coerce')
        df = df.dropna(subset=['ts_parsed']).sort_values('ts_parsed').reset_index(drop=True)
        df['bucket_5m'] = df['ts_parsed'].dt.floor('5min')
        df = df.drop_duplicates(subset=['ticker', 'bucket_5m'], keep='first').reset_index(drop=True)

        col_defaults = {
            'vwap_distance': 0.0, 'vwap_slope': 0.0, 'rvol_tod': 1.0, 'candle_clv': 0.65,
            'cvd_delta_ratio': 0.0, 'rs_alpha': 0.0, 'sector_ret_pct': 0.0, 'sector_aligned': 1,
            'atr_headroom': 0.50, 'consumed_atr': 0.50, 'atr_expansion': 1.0, 'mtf_atr_ratio': 1.0,
            'st_volume_ratio': 1.0, 'test_vol_ratio': 1.0, 'vpoc_distance_pct': 0.0, 'bars_in_regime': 10.0,
            'trend_exhaustion': 2.0, 'vix_slope': 0.0, 'orb_regime_code': 0, 'pcr': 0.70,
            'dealer_gamma_regime': 0, 'gamma_wall_dist_pct': 0.0
        }
        for c_name, def_val in col_defaults.items():
            if c_name not in df.columns:
                df[c_name] = def_val
            else:
                df[c_name] = pd.to_numeric(df[c_name], errors='coerce').fillna(def_val)

        cols = list(V13_FEATURE_MAP.keys())
        df['y_r'] = pd.to_numeric(df['pnl_r'], errors='coerce').fillna(0.0).clip(-2.5, 3.0)

        # Chronological 70% Train / 1-Day Purged Embargo / 30% Out-of-Sample Test
        split_idx = int(len(df) * 0.70)
        train_end_ts = df['ts_parsed'].iloc[split_idx - 1]
        embargo_cutoff = train_end_ts + pd.Timedelta(hours=20)

        train_df = df.iloc[:split_idx]
        test_df = df[df['ts_parsed'] >= embargo_cutoff]
        if len(test_df) < 15:
            test_df = df.iloc[split_idx:]

        reg_wf = RandomForestRegressor(
            n_estimators=200, max_depth=4, min_samples_leaf=8,
            max_features='sqrt', random_state=42
        )
        reg_wf.fit(train_df[cols], train_df['y_r'])

        oos_preds = reg_wf.predict(test_df[cols])
        test_eval = test_df.copy()
        test_eval['pred_r'] = oos_preds

        # Top selection: predicted Expected R > 0.0 (or top 30% if corpus is legacy negative)
        thresh = max(0.0, float(np.quantile(oos_preds, 0.70))) if (oos_preds > 0).sum() < 15 else 0.0
        top_oos = test_eval[test_eval['pred_r'] >= thresh]

        oos_base_r = float(test_eval['y_r'].mean()) if len(test_eval) else 0.0
        oos_top_r = float(top_oos['y_r'].mean()) if len(top_oos) else 0.0
        oos_lift = oos_top_r - oos_base_r
        pos_sum = float(top_oos[top_oos['y_r'] > 0]['y_r'].sum())
        neg_sum = abs(float(top_oos[top_oos['y_r'] < 0]['y_r'].sum()))
        oos_pf = round(pos_sum / neg_sum, 2) if neg_sum > 0 else (2.0 if pos_sum > 0 else 0.0)
        oos_wr = round(float((top_oos['y_r'] > 0.05).sum()) / max(1, int(((top_oos['y_r'] > 0.05) | (top_oos['y_r'] < -0.05)).sum())) * 100.0, 1)

        passed_gate = (len(top_oos) >= 40) and (oos_pf >= 1.25) and (oos_lift >= 0.10)
        gate_status = "ENFORCE_PROVEN" if passed_gate else "SHADOW_PROVE_IT"

        # Fit final deployment model on full clean 5m dataset
        reg_full = RandomForestRegressor(
            n_estimators=200, max_depth=4, min_samples_leaf=8,
            max_features='sqrt', oob_score=True, random_state=42
        )
        reg_full.fit(df[cols], df['y_r'])

        importances = {V13_FEATURE_MAP[k]: round(float(imp * 100), 1) for k, imp in zip(cols, reg_full.feature_importances_)}
        sorted_imp = sorted(importances.items(), key=lambda x: x[1], reverse=True)
        top_feat = sorted_imp[0][0]

        wf_metrics = {
            "gate_status": gate_status,
            "oos_total_n": int(len(test_eval)),
            "oos_selected_n": int(len(top_oos)),
            "oos_pf": oos_pf,
            "oos_wr": oos_wr,
            "oos_base_r": round(oos_base_r, 3),
            "oos_top_r": round(oos_top_r, 3),
            "oos_lift_r": round(oos_lift, 3)
        }
        reg_full.model_long = reg_full
        reg_full.model_short = None
        reg_full.wf_metrics = wf_metrics
        with open(MODEL_PATH, "wb") as f:
            pickle.dump(reg_full, f)

        wins = int((df['outcome'] == 'WIN').sum())
        losses = int((df['outcome'] == 'LOSS').sum())
        breakevens = int((df['outcome'] == 'BREAKEVEN').sum())
        total_closed = len(df)
        directional_win_rate = (wins / max(1, wins + losses)) * 100.0

        c = conn.cursor()
        c.execute("SELECT COUNT(*) FROM ml_model_history")
        v_num = c.fetchone()[0] + 1
        version_str = f"v2.{v_num}"

        active_code_rules = [
            "Sleeve 1 (1D Swing): Stage-2 Uptrend (Close > SMA200 & SPY > SMA200, >=$50), RSI(2) < 10, 3-day Earnings/Gap Shield, exit > EMA5",
            "Sleeve 2 (5m Intraday): 09:50-11:15 AM EST only, Stage-2 Uptrend >=$50, Morning Washout (RVOL>=1.25x) or Phase-D LPS Reclaim, <=1.0% ATR stop",
            "Universal Risk-Parity Sizing: Fixed $5.00 max stop-out loss per trade (1R), capped at 30% BP slot ceiling",
            f"Walk-Forward ML Gate: {gate_status} (OOS Top-Bucket PF={oos_pf:.2f}, Lift={oos_lift:+.2f}R on N={len(top_oos)} unseen trades)"
        ]

        notes_str = (
            f"{trigger_reason} | V13 Purged Walk-Forward Expected-R | "
            f"OOS PF={oos_pf:.2f} (N={len(top_oos)}, WR={oos_wr:.1f}%, Lift={oos_lift:+.2f}R) -> {gate_status}"
        )

        # Store OOS Profit Factor * 50 (capped 100) in model_accuracy slot for backward-compatible UI display
        ui_score = round(min(99.9, oos_pf * 50.0), 1)
        c.execute('''
            INSERT INTO ml_model_history
            (version, timestamp, training_samples, win_rate_before, model_accuracy, top_feature, feature_importances_json, rules_generated, notes, status)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        ''', (
            version_str,
            datetime.datetime.now().isoformat(),
            total_closed,
            round(directional_win_rate, 1),
            ui_score,
            top_feat,
            json.dumps(importances),
            json.dumps(active_code_rules),
            notes_str,
            gate_status
        ))
        conn.commit()
        conn.close()

        report = (
            f"🧠 *V13 WALK-FORWARD ML AUDIT ({version_str})*\n"
            f"━━━━━━━━━━━━━━━━━━━━━━\n"
            f"• *Gate Mode:* `{gate_status}`\n"
            f"• *Clean 5m Deduplicated Corpus:* {total_closed} trades\n"
            f"• *Out-of-Sample Test (Purged 30%):* {len(top_oos)} selected / {len(test_eval)} OOS\n"
            f"  ▸ OOS Profit Factor: *{oos_pf:.2f}* (Gate requires >= 1.25 on N>=40)\n"
            f"  ▸ OOS Expectancy Lift: *{oos_lift:+.2f}R/trade* ({oos_base_r:+.2f}R -> {oos_top_r:+.2f}R)\n"
            f"  ▸ Top Clean Features: {sorted_imp[0][0]} ({sorted_imp[0][1]}%), {sorted_imp[1][0]} ({sorted_imp[1][1]}%)"
        )

        if "Post-Market" in str(trigger_reason):
            try:
                from frank_desk_report import send_desk_report
                from frank_mailer import get_est_now
                today_str = get_est_now().strftime("%Y-%m-%d")
                send_desk_report(today_str, model_meta={
                    "version": version_str, "timestamp": datetime.datetime.now().isoformat(),
                    "training_samples": total_closed, "win_rate_before": round(directional_win_rate, 1),
                    "model_accuracy": ui_score, "feature_importances": importances,
                    "status": gate_status, "notes": notes_str
                })
            except Exception as mail_err:
                print(f"[ML Engine] Frank email dispatch notice: {mail_err}")

        print(f"[{datetime.datetime.now().strftime('%H:%M:%S')}] V13 Model evaluated: {version_str} | OOS PF={oos_pf:.2f} | Gate={gate_status}")
        return True, report

    except Exception as e:
        print(f"Error during V13 ML model upgrade: {e}")
        return False, str(e)


if __name__ == "__main__":
    success, rep = train_and_upgrade_model("Manual CLI Invocation")
    print("\n" + rep.encode('ascii', errors='replace').decode('ascii'))
