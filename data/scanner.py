"""data/scanner.py — Engine Batch Screening Saham BEI (Standar Kuantitatif Institusional)

Upgrade Profesional (100% Data Gratis yfinance + SQLite):
1. Batch download 1 tahun (~250 hari bursa) agar MA50/MA150/MA200, 52W High, VCP, dan
   kalibrasi probabilitas T+1 berjalan penuh.
2. Relative Strength (RS) Rating 1–99 vs IHSG (O'Neil / Minervini weighted 1M/3M/6M).
3. Filter Likuiditas Nilai Transaksi Harian (ADTV 20H dalam Rupiah) agar bebas jebakan saham tidur.
4. Minervini Trend Template + VCP (Volatility Contraction Pattern) di Tab Swing + pembulatan fraksi BEI.
5. Integrasi penuh Calibrated 3-Way Forecast (Naik / Flat / Turun + Edge + Beta 120H + P25–P75)
   di Tab Proyeksi Besok.
6. Audit Validasi Kemarin yang Jujur & Net Fee (0.40%): tidak mengklaim WIN jika kena SL,
   memisahkan hari volatil/ambigu (TP & SL tersentuh di hari yang sama), dan melaporkan Close Return.
"""

import pandas as pd
import numpy as np
import yfinance as yf
from typing import Dict, List, Any, Optional

from config import YF_SUFFIX
from data.idx_universe import IDX_UNIVERSE, get_all_universe_tickers
from analysis.scalping import generate_scalping_signals
from analysis.forecast import calculate_next_day_forecast, clean_price_df, round_to_tick
from analysis.technical import add_indicators
from analysis.ihsg import get_ihsg_history, analyze_ihsg_regime

FEE_ROUNDTRIP_PCT = 0.40  # Fee beli 0.15% + jual 0.25% BEI


def fetch_universe_ohlcv_batch(tickers: List[str] = None, period: str = "1y") -> Dict[str, pd.DataFrame]:
    """
    Batch download data OHLCV harian (default 1 tahun / ~250 hari bursa) dari Yahoo Finance.
    Mengembalikan dict: { 'BBCA': df, 'BBRI': df, ... } yang sudah dibersihkan.
    """
    if not tickers:
        tickers = get_all_universe_tickers()

    yf_map = {f"{t}{YF_SUFFIX}": t for t in tickers}
    yf_tickers = list(yf_map.keys())

    try:
        raw_df = yf.download(
            yf_tickers,
            period=period,
            interval="1d",
            group_by="ticker",
            progress=False,
            auto_adjust=True,
        )
    except Exception as e:
        print(f"[Scanner] Error downloading batch: {e}")
        return {}

    result = {}
    if raw_df.empty:
        return result

    for yf_t, clean_t in yf_map.items():
        try:
            if yf_t in raw_df.columns:
                stock_df = raw_df[yf_t].dropna(how="all").copy()
            elif (yf_t,) in raw_df.columns:
                stock_df = raw_df[(yf_t,)].dropna(how="all").copy()
            else:
                continue

            if stock_df.empty or len(stock_df) < 15:
                continue

            stock_df = stock_df.reset_index()
            stock_df.columns = [str(c).lower() for c in stock_df.columns]
            rename_map = {}
            for col in stock_df.columns:
                if "date" in col:
                    rename_map[col] = "date"
                elif "open" in col:
                    rename_map[col] = "open"
                elif "high" in col:
                    rename_map[col] = "high"
                elif "low" in col:
                    rename_map[col] = "low"
                elif "close" in col:
                    rename_map[col] = "close"
                elif "vol" in col:
                    rename_map[col] = "volume"

            stock_df.rename(columns=rename_map, inplace=True)
            required_cols = ["date", "open", "high", "low", "close", "volume"]
            if all(rc in stock_df.columns for rc in required_cols):
                stock_df = clean_price_df(stock_df[required_cols])
                if len(stock_df) >= 15:
                    result[clean_t] = stock_df
        except Exception:
            continue

    return result


def _ret_n(series: pd.Series, n: int) -> Optional[float]:
    if len(series) <= n:
        return None
    p0 = float(series.iloc[-1 - n])
    p1 = float(series.iloc[-1])
    return ((p1 / p0) - 1.0) * 100.0 if p0 > 0 else None


def compute_universe_rs_ratings(
    dfs: Dict[str, pd.DataFrame],
    ihsg_df: Optional[pd.DataFrame] = None,
) -> Dict[str, Dict[str, Any]]:
    """
    Hitung Relative Strength (RS) Rating 1–99 ala O'Neil / Minervini vs IHSG.
    Bobot: 40% 1-bulan (21H) + 30% 3-bulan (63H) + 30% 6-bulan (126H) excess return vs IHSG.
    """
    ihsg_clean = clean_price_df(ihsg_df) if (ihsg_df is not None and not ihsg_df.empty) else pd.DataFrame()
    ihsg_1m = _ret_n(ihsg_clean["close"], 21) if len(ihsg_clean) > 21 else 0.0
    ihsg_3m = _ret_n(ihsg_clean["close"], 63) if len(ihsg_clean) > 63 else 0.0
    ihsg_6m = _ret_n(ihsg_clean["close"], 126) if len(ihsg_clean) > 126 else 0.0

    raw_scores = {}
    meta_out = {}
    for t, df in dfs.items():
        c = df["close"]
        r1 = _ret_n(c, 21)
        r3 = _ret_n(c, 63)
        r6 = _ret_n(c, 126)
        parts, weights = [], []
        if r1 is not None:
            parts.append(r1 - (ihsg_1m or 0.0))
            weights.append(0.40)
        if r3 is not None:
            parts.append(r3 - (ihsg_3m or 0.0))
            weights.append(0.30)
        if r6 is not None:
            parts.append(r6 - (ihsg_6m or 0.0))
            weights.append(0.30)
        if not parts:
            continue
        score = sum(p * w for p, w in zip(parts, weights)) / sum(weights)
        raw_scores[t] = score
        meta_out[t] = {
            "rs_excess_pct": round(score, 1),
            "ret_1m": round(r1, 1) if r1 is not None else None,
            "ret_3m": round(r3, 1) if r3 is not None else None,
        }

    if not raw_scores:
        return {}

    sorted_tickers = sorted(raw_scores.keys(), key=lambda x: raw_scores[x])
    n = len(sorted_tickers)
    for rank_idx, t in enumerate(sorted_tickers):
        pct_rank = int(round(1 + (rank_idx / max(n - 1, 1)) * 98))
        meta_out[t]["rs_rating"] = max(1, min(99, pct_rank))
    return meta_out


def run_full_market_scan(
    dfs: Dict[str, pd.DataFrame] = None,
    ihsg_df: Optional[pd.DataFrame] = None,
) -> Dict[str, Any]:
    """
    Eksekusi algoritma screening pasar kuantitatif terhadap seluruh data OHLCV BEI:
    1. 'trending': Breakout & lonjakan volume + RS Rating + ADTV
    2. 'scalping': Anchor Paten & Buy Zone Tracking + fraksi BEI + Flow Score
    3. 'swing': Minervini Stage 2 Trend Template + VCP Tightness + RS Leader + ATR SL/TP
    4. 'forecast': Calibrated 3-Way Probability T+1 (Edge > 0% atau Prob >= 48% & Edge >= +2%)
    5. 'smart_money': Aliran Dana Institusi (CMF, OBV Divergence, CLV) + filter likuiditas
    """
    if dfs is None:
        dfs = fetch_universe_ohlcv_batch(period="1y")

    if ihsg_df is None or ihsg_df.empty:
        try:
            ihsg_df = get_ihsg_history()
        except Exception:
            ihsg_df = pd.DataFrame()

    ihsg_regime = analyze_ihsg_regime(ihsg_df) if (ihsg_df is not None and len(ihsg_df) >= 30) else {}
    rs_map = compute_universe_rs_ratings(dfs, ihsg_df)
    universe_dict = {item["ticker"]: item for item in IDX_UNIVERSE}

    trending_list = []
    scalping_list = []
    swing_list = []
    forecast_list = []
    smart_money_list = []

    for ticker, df in dfs.items():
        if df.empty or len(df) < 20:
            continue

        meta = universe_dict.get(ticker, {"name": ticker, "sector": "Umum", "tags": []})
        rs_info = rs_map.get(ticker, {"rs_rating": 50, "rs_excess_pct": 0.0, "ret_1m": None, "ret_3m": None})
        rs_rating = rs_info["rs_rating"]

        last = df.iloc[-1]
        prev = df.iloc[-2] if len(df) > 1 else last
        c = float(last["close"])
        p_c = float(prev["close"])
        h = float(last["high"])
        l = float(last["low"])
        o = float(last["open"])
        v = float(last["volume"])
        change_pct = ((c - p_c) / p_c * 100) if p_c > 0 else 0.0

        # Likuiditas: Average Daily Trading Value (ADTV 20H dalam Rupiah)
        adtv_series = df["close"].tail(20) * df["volume"].tail(20)
        adtv_idr = float(adtv_series.mean()) if len(adtv_series) else 0.0
        vol_ma = float(df["volume"].tail(min(20, len(df))).mean())
        vol_ratio = v / max(vol_ma, 1.0)

        # Indikator teknikal dihitung 1x per ticker agar cepat
        df_tech = add_indicators(df) if len(df) >= 30 else df.copy()
        last_tech = df_tech.iloc[-1]
        cmf_val = float(last_tech.get("CMF", 0)) if ("CMF" in df_tech.columns and not pd.isna(last_tech.get("CMF"))) else 0.0
        atr14 = float(last_tech.get("ATR", 0)) if ("ATR" in df_tech.columns and not pd.isna(last_tech.get("ATR"))) else max(h - l, c * 0.02)

        # Closing Location Value (CLV): jika high == low dianggap netral 0.0 (bukan -1.0!)
        day_rng = h - l
        clv = (((c - l) - (h - c)) / day_rng) if day_rng > 0 else 0.0

        # Skor Aliran Dana (0–100) — jujur sebagai skor, bukan probabilitas
        flow_raw = 50.0 + (cmf_val * 90.0) + (clv * 18.0)
        if vol_ratio >= 1.3 and c >= o:
            flow_raw += 12.0
        elif vol_ratio >= 1.3 and c < o:
            flow_raw -= 12.0
        flow_score = int(round(max(5, min(95, flow_raw))))

        # ── 1. TRENDING & VOLUME SURGE SCREENER ──────────────────
        high_20d = float(df["high"].tail(20).max())
        high_52w = float(df["high"].tail(min(252, len(df))).max())
        dist_52w_pct = round(((c - high_52w) / high_52w) * 100, 1) if high_52w > 0 else 0.0
        is_breakout = c >= (high_20d * 0.985)

        trend_score = 0
        reasons_trend = []
        if vol_ratio >= 2.0:
            trend_score += 35
            reasons_trend.append(f"Volume meledak {vol_ratio:.1f}x MA20")
        elif vol_ratio >= 1.3:
            trend_score += 20
            reasons_trend.append(f"Volume di atas rata-rata ({vol_ratio:.1f}x)")

        if change_pct >= 4.0:
            trend_score += 25
            reasons_trend.append(f"Kenaikan agresif +{change_pct:.1f}%")
        elif change_pct >= 1.5:
            trend_score += 15
            reasons_trend.append(f"Kenaikan solid +{change_pct:.1f}%")

        if is_breakout:
            trend_score += 25
            reasons_trend.append("Breakout / Dekat High 20H")

        if rs_rating >= 75:
            trend_score += 15
            reasons_trend.append(f"Market Leader (RS {rs_rating})")

        if trend_score >= 45 or (vol_ratio >= 1.4 and change_pct > 0):
            trending_list.append({
                "ticker": ticker,
                "name": meta["name"],
                "sector": meta["sector"],
                "price": c,
                "change_pct": change_pct,
                "vol_ratio": round(vol_ratio, 2),
                "volume": int(v),
                "adtv_idr": adtv_idr,
                "rs_rating": rs_rating,
                "rs_excess_pct": rs_info["rs_excess_pct"],
                "dist_52w_pct": dist_52w_pct,
                "trend_score": min(100, trend_score),
                "reason": " • ".join(reasons_trend) if reasons_trend else "Momentum positif",
                "is_breakout": is_breakout,
            })

        # ── 2. SCALPING ENGINE SCREENER (ANCHOR PATEN & BUY ZONE) ──
        try:
            df_base = df.iloc[:-1].copy() if len(df) > 1 else df.copy()
            scalp_base = generate_scalping_signals(df_base)
            risk_base = scalp_base.get("risk_mgmt", {})
            is_buy_bias = risk_base.get("is_buy_bias", False)

            if scalp_base and is_buy_bias and "SELL" not in scalp_base.get("signal", ""):
                snap_base = scalp_base.get("snapshot", {})
                setups_base = scalp_base.get("setups", [])
                primary_setup = setups_base[0]["name"] if setups_base else "Momentum Scalp"

                entry_paten = round_to_tick(risk_base.get("entry_price", p_c), "nearest")
                tp_paten = round_to_tick(risk_base.get("take_profit", entry_paten * 1.03), "up")
                sl_paten = round_to_tick(risk_base.get("stop_loss", entry_paten * 0.98), "down")
                reward_pct = round((tp_paten - entry_paten) / max(entry_paten, 1.0) * 100, 1)
                risk_pct = round((entry_paten - sl_paten) / max(entry_paten, 1.0) * 100, 1)
                rr_ratio = f"1 : {reward_pct / max(risk_pct, 0.1):.1f}"

                diff_entry_pct = ((c - entry_paten) / entry_paten * 100) if entry_paten > 0 else 0.0

                if h >= tp_paten and l <= sl_paten:
                    zone_label = "⚠️ VOLATIL (TP & SL TERSENTUH)"
                    zone_badge = "WARN"
                    zone_desc = f"Rentang harian lebar (Low {l:,.0f} – High {h:,.0f}); pastikan tidak kejar harga."
                elif h >= tp_paten:
                    zone_label = "🎯 TARGET TERCAPAI"
                    zone_badge = "WIN"
                    zone_desc = f"Harga sempat menyentuh Rp {h:,.0f} (target profit tercapai)."
                elif l <= sl_paten:
                    zone_label = "🛑 HIT STOP LOSS"
                    zone_badge = "LOSS"
                    zone_desc = f"Harga sempat turun ke Rp {l:,.0f} melewati batas risiko."
                elif diff_entry_pct > 2.5:
                    zone_label = f"🚀 SUDAH TERBANG (+{diff_entry_pct:.1f}%)"
                    zone_badge = "CHASE"
                    zone_desc = "Harga sudah melesat jauh dari entry paten, jangan kejar (hindari FOMO)!"
                elif -1.5 <= diff_entry_pct <= 1.5:
                    zone_label = f"🟢 IDEAL BUY ZONE ({diff_entry_pct:+.1f}%)"
                    zone_badge = "BUY"
                    zone_desc = "Harga masih di dekat rencana beli. Siap antre dengan SL ketat."
                elif diff_entry_pct < -1.5:
                    zone_label = f"⚠️ DEKAT STOP LOSS ({diff_entry_pct:+.1f}%)"
                    zone_badge = "WARN"
                    zone_desc = "Harga di bawah entry paten, awasi batas cut loss ketat."
                else:
                    zone_label = f"🟡 RUNNING ({diff_entry_pct:+.1f}%)"
                    zone_badge = "NEUTRAL"
                    zone_desc = "Harga bergerak di dalam rentang rencana trading."

                buffer_low_pct = max(0.0, round((c - l) / c * 100, 2))
                buffer_sl_pct = max(0.0, round((c - sl_paten) / c * 100, 2))

                scalping_list.append({
                    "ticker": ticker,
                    "name": meta["name"],
                    "sector": meta["sector"],
                    "price": c,
                    "change_pct": change_pct,
                    "adtv_idr": adtv_idr,
                    "rs_rating": rs_rating,
                    "signal": scalp_base["signal"],
                    "score": scalp_base["score"],
                    "entry": entry_paten,
                    "stop_loss": sl_paten,
                    "take_profit": tp_paten,
                    "risk_pct": risk_pct,
                    "reward_pct": reward_pct,
                    "rr_ratio": rr_ratio,
                    "atr5": snap_base.get("atr5", 0),
                    "is_squeeze": snap_base.get("is_squeeze", False),
                    "vol_ratio": snap_base.get("vol_ratio", 1.0),
                    "setup_name": primary_setup,
                    "action_guide": risk_base.get("action_guide", ""),
                    "diff_entry_pct": round(diff_entry_pct, 2),
                    "zone_label": zone_label,
                    "zone_badge": zone_badge,
                    "zone_desc": zone_desc,
                    "flow_score": flow_score,
                    "prob_accum": flow_score,  # backward compat
                    "buffer_low_pct": buffer_low_pct,
                    "buffer_sl_pct": buffer_sl_pct,
                    "cmf_val": round(cmf_val, 3),
                })
        except Exception:
            pass

        # ── 3. SWING TRADING (MINERVINI STAGE 2 + VCP + RS LEADER) ──
        if len(df) >= 50:
            try:
                c_s = df["close"]
                sma20 = float(c_s.tail(20).mean())
                sma50 = float(c_s.tail(50).mean())
                sma150 = float(c_s.tail(150).mean()) if len(c_s) >= 150 else sma50
                sma200 = float(c_s.tail(200).mean()) if len(c_s) >= 200 else sma150
                sma200_prev = float(c_s.iloc[-220:-20].mean()) if len(c_s) >= 220 else sma200

                dist_sma20_pct = (c - sma20) / sma20 * 100
                # Minervini Stage 2 Uptrend Template
                is_stage2 = (c > sma50) and (sma50 >= sma150) and (c >= sma200) and (sma200 >= sma200_prev * 0.995)
                is_near_high = dist_52w_pct >= -22.0
                is_not_extended = -3.0 <= dist_sma20_pct <= 7.0
                is_pullback = (-2.0 <= dist_sma20_pct <= 3.0)

                # VCP (Volatility Contraction): rentang 10 hari terakhir < 80% rentang 30 hari sebelumnya
                rng10 = float((df["high"].tail(10) - df["low"].tail(10)).mean())
                rng30 = float((df["high"].tail(40).head(30) - df["low"].tail(40).head(30)).mean()) if len(df) >= 40 else rng10
                vcp_ratio = round(rng10 / max(rng30, 1e-6), 2)
                is_vcp = (vcp_ratio <= 0.80) and is_not_extended

                swing_score = 0
                swing_reasons = []

                if is_stage2:
                    swing_score += 30
                    swing_reasons.append("Stage 2 Minervini (Close > MA50 ≥ MA150 ≥ MA200)")
                elif c >= sma20 and sma20 >= sma50:
                    swing_score += 18
                    swing_reasons.append("Uptrend Menengah (Close ≥ MA20 ≥ MA50)")

                if rs_rating >= 75:
                    swing_score += 20
                    swing_reasons.append(f"RS Leader ({rs_rating}/99 vs IHSG)")
                elif rs_rating >= 60:
                    swing_score += 10
                    swing_reasons.append(f"RS Solid ({rs_rating}/99)")

                if is_vcp:
                    swing_score += 20
                    swing_reasons.append(f"VCP Tightness (Volatilitas menyempit {vcp_ratio:.2f}x)")

                if is_pullback and (is_stage2 or (c >= sma20 >= sma50)):
                    swing_score += 15
                    swing_reasons.append(f"Pullback Sehat dekat MA20 ({dist_sma20_pct:+.1f}%)")

                if is_near_high:
                    swing_score += 10
                    swing_reasons.append(f"Dekat 52W High ({dist_52w_pct:+.1f}%)")

                if "MACD_Hist" in df_tech.columns and len(df_tech) >= 2:
                    m_hist = float(df_tech["MACD_Hist"].iloc[-1])
                    m_hist_prev = float(df_tech["MACD_Hist"].iloc[-2])
                    if not pd.isna(m_hist) and not pd.isna(m_hist_prev) and m_hist > m_hist_prev:
                        swing_score += 10
                        swing_reasons.append("MACD Momentum Menguat")

                # Hindari saham yang sudah terlalu overextended (> +9% di atas MA20)
                if dist_sma20_pct > 9.0:
                    swing_score -= 20

                if swing_score >= 55 and (is_stage2 or (c >= sma20 >= sma50)):
                    # Stop Loss berbasis ATR & MA20, dibulatkan ke fraksi BEI
                    sl_raw = max(min(sma20 * 0.985, c - 1.5 * atr14), c * 0.92)
                    sl_swing = round_to_tick(min(sl_raw, c * 0.97), "down")
                    risk_pts = max(c - sl_swing, c * 0.025)
                    tp_swing = round_to_tick(c + (risk_pts * 2.2), "up")
                    sl_pct = (c - sl_swing) / c * 100
                    tp_pct = (tp_swing - c) / c * 100

                    swing_list.append({
                        "ticker": ticker,
                        "name": meta["name"],
                        "sector": meta["sector"],
                        "price": c,
                        "change_pct": change_pct,
                        "adtv_idr": adtv_idr,
                        "rs_rating": rs_rating,
                        "rs_excess_pct": rs_info["rs_excess_pct"],
                        "dist_52w_pct": dist_52w_pct,
                        "is_vcp": is_vcp,
                        "vcp_ratio": vcp_ratio,
                        "is_stage2": is_stage2,
                        "cmf_val": round(cmf_val, 3),
                        "swing_score": min(100, swing_score),
                        "entry": round_to_tick(c, "nearest"),
                        "stop_loss": sl_swing,
                        "take_profit": tp_swing,
                        "sl_pct": round(sl_pct, 1),
                        "tp_pct": round(tp_pct, 1),
                        "rr_ratio": f"1 : {tp_pct / max(sl_pct, 0.1):.1f}",
                        "setup": " • ".join(swing_reasons),
                        "dist_ma20": round(dist_sma20_pct, 1),
                    })
            except Exception:
                pass

        # ── 4. PROYEKSI BESOK (CALIBRATED 3-WAY T+1 FORECAST) ────
        try:
            fc = calculate_next_day_forecast(
                df,
                ticker=ticker,
                ihsg_df=ihsg_df,
                ihsg_regime=ihsg_regime,
                include_fundamental=False,
                check_freshness=False,
            )
            # Ambil kandidat yang punya keunggulan naik (edge_up >= +2% dan prob_up >= prob_down)
            if fc and fc.get("edge_up", 0) >= 2 and fc.get("prob_up", 0) >= fc.get("prob_down", 0):
                ihsg_inf = fc.get("ihsg_influence", {})
                forecast_list.append({
                    "ticker": ticker,
                    "name": meta["name"],
                    "sector": meta["sector"],
                    "price": c,
                    "change_pct": change_pct,
                    "adtv_idr": adtv_idr,
                    "rs_rating": rs_rating,
                    "prob_up": fc["prob_up"],
                    "prob_flat": fc.get("prob_flat", 0),
                    "prob_down": fc["prob_down"],
                    "base_up": fc.get("base_up", fc["prob_up"]),
                    "edge_up": fc.get("edge_up", 0),
                    "calibrated": fc.get("calibrated", False),
                    "confidence": fc.get("confidence", "Rendah"),
                    "bias": fc.get("bias_label", "CENDERUNG NAIK"),
                    "est_low": fc.get("proj_min", c * 0.97),
                    "est_high": fc.get("proj_max", c * 1.03),
                    "upside_pct": fc.get("upside_pct", 0.0),
                    "downside_pct": fc.get("downside_pct", 0.0),
                    "pivot": fc.get("pivot", c),
                    "beta": ihsg_inf.get("beta", "-"),
                    "reasons": " • ".join(fc.get("reasons_bullish", [])[:3]) if fc.get("reasons_bullish") else "Keunggulan statistik historis",
                    "tactic": fc.get("action_plan_tomorrow", ""),
                })
        except Exception:
            pass

        # ── 5. SMART MONEY & AKUMULASI FLOW ──────────────────────
        if len(df) >= 30 and "OBV" in df_tech.columns:
            try:
                recent = df_tech.tail(15)
                price_chg = (recent["close"].iloc[-1] - recent["close"].iloc[0]) / max(recent["close"].iloc[0], 1e-6)
                obv_chg = recent["OBV"].iloc[-1] - recent["OBV"].iloc[0]
                is_bull_div = bool(price_chg < -0.015 and obv_chg > 0)

                sm_score = flow_score + (18 if is_bull_div else 0)
                sm_score = int(max(10, min(95, sm_score)))

                if sm_score >= 65 or cmf_val >= 0.08 or is_bull_div:
                    tier = "MASIF 🟢🟢" if sm_score >= 80 else ("MODERAT 🟢" if sm_score >= 70 else "TERDETEKSI ⚪")
                    div_note = "🔥 Bullish Divergence (Harga terkoreksi, OBV naik!)" if is_bull_div else "Akumulasi bertahap"

                    sm_entry = round_to_tick(c, "nearest")
                    sm_sl = round_to_tick(max(c - 1.5 * atr14, c * 0.94), "down")
                    sm_tp = round_to_tick(c + max(c - sm_sl, c * 0.025) * 1.8, "up")
                    sm_rr = round((sm_tp - sm_entry) / max(sm_entry - sm_sl, 1.0), 2)

                    smart_money_list.append({
                        "ticker": ticker,
                        "name": meta["name"],
                        "sector": meta["sector"],
                        "price": c,
                        "change_pct": change_pct,
                        "adtv_idr": adtv_idr,
                        "rs_rating": rs_rating,
                        "flow_score": sm_score,
                        "prob_accum": sm_score,  # backward compat
                        "cmf_val": round(cmf_val, 3),
                        "vol_ratio": round(vol_ratio, 2),
                        "tier": tier,
                        "div_note": div_note,
                        "is_bull_div": is_bull_div,
                        "entry": sm_entry,
                        "take_profit": sm_tp,
                        "stop_loss": sm_sl,
                        "rr_ratio": f"1 : {sm_rr:.1f}",
                    })
            except Exception:
                pass

    trending_list.sort(key=lambda x: (x["trend_score"], x["rs_rating"], x["vol_ratio"]), reverse=True)
    scalping_list.sort(key=lambda x: (x["score"], x["flow_score"], x["rs_rating"]), reverse=True)
    swing_list.sort(key=lambda x: (x["swing_score"], x["rs_rating"]), reverse=True)
    forecast_list.sort(key=lambda x: (x["edge_up"], x["prob_up"]), reverse=True)
    smart_money_list.sort(key=lambda x: (x["flow_score"], x["cmf_val"]), reverse=True)

    return {
        "trending": trending_list,
        "scalping": scalping_list,
        "swing": swing_list,
        "forecast": forecast_list,
        "smart_money": smart_money_list,
        "scanned_count": len(dfs),
    }


def run_historical_validation(
    dfs: Dict[str, pd.DataFrame] = None,
    ihsg_df: Optional[pd.DataFrame] = None,
) -> Dict[str, Any]:
    """
    Audit jujur performa sinyal kemarin (T-1) terhadap pasar hari ini (T),
    memperhitungkan fee transaksi BEI (0.40% PP) dan menandai hari ambigu (TP & SL tersentuh bersamaan).
    """
    if dfs is None:
        dfs = fetch_universe_ohlcv_batch(period="1y")

    if ihsg_df is None or ihsg_df.empty:
        try:
            ihsg_df = get_ihsg_history()
        except Exception:
            ihsg_df = pd.DataFrame()

    universe_dict = {item["ticker"]: item for item in IDX_UNIVERSE}
    history_records = []
    date_signal = ""
    date_eval = ""

    for t, df in dfs.items():
        if len(df) < 30:
            continue
        df_yest = df.iloc[:-1].copy()
        today_bar = df.iloc[-1]
        yest_bar = df_yest.iloc[-1]

        date_signal = str(yest_bar["date"])[:10]
        date_eval = str(today_bar["date"])[:10]

        meta = universe_dict.get(t, {"name": t, "sector": "Umum"})
        c_yest = float(yest_bar["close"])
        t_open = float(today_bar["open"])
        t_high = float(today_bar["high"])
        t_low = float(today_bar["low"])
        t_close = float(today_bar["close"])
        adtv_idr = float((df_yest["close"].tail(20) * df_yest["volume"].tail(20)).mean())

        scalp = generate_scalping_signals(df_yest)
        risk = scalp.get("risk_mgmt", {})
        is_buy_bias = risk.get("is_buy_bias", False)
        bullish_setups = [s for s in scalp.get("setups", []) if s.get("type") == "bullish"]
        is_valid_scalp = is_buy_bias and "SELL" not in scalp.get("signal", "")

        fc = calculate_next_day_forecast(
            df_yest,
            ticker=t,
            ihsg_df=ihsg_df,
            ihsg_regime={},
            include_fundamental=False,
            check_freshness=False,
        )
        prob_up = fc.get("prob_up", 45) if fc else 45
        edge_up = fc.get("edge_up", 0) if fc else 0

        if is_valid_scalp or (edge_up >= 4 and prob_up >= fc.get("prob_down", 50)):
            max_gain_pct = (t_high - c_yest) / c_yest * 100
            close_gain_pct = (t_close - c_yest) / c_yest * 100
            close_net_pct = close_gain_pct - FEE_ROUNDTRIP_PCT
            max_drawdown_pct = (t_low - c_yest) / c_yest * 100

            tp = round_to_tick(risk.get("take_profit", c_yest * 1.03), "up")
            sl = round_to_tick(risk.get("stop_loss", c_yest * 0.98), "down")

            hit_tp = t_high >= tp
            hit_sl = t_low <= sl

            # Evaluasi jujur & konservatif (net fee 0.40%, cek SL vs TP adil)
            if hit_tp and hit_sl:
                outcome = "⚠️ VOLATIL / AMBIGU (TP & SL Kena)"
                badge_type = "AMBIGUOUS"
            elif hit_sl:
                outcome = "🛑 KENA STOP LOSS"
                badge_type = "LOSS"
            elif hit_tp:
                outcome = "🎯 TARGET TP TERCAPAI"
                badge_type = "WIN"
            elif close_net_pct >= 1.1:  # >= +1.5% gross / +1.1% net fee
                outcome = "✅ CUAN BERSIH CLOSE"
                badge_type = "WIN"
            elif max_gain_pct >= 1.8 and close_gain_pct >= 0.4:
                outcome = "✅ PELUANG CUAN INTRADAY"
                badge_type = "WIN"
            elif close_net_pct <= -1.5:
                outcome = "🛑 RUGI CLOSE"
                badge_type = "LOSS"
            else:
                outcome = "⏸️ NETRAL / IMPAS FEE"
                badge_type = "NEUTRAL"

            setup_display = (
                bullish_setups[0]["name"]
                if bullish_setups
                else (scalp.get("setups", [{}])[0].get("name", "Calibrated Edge T+1") if scalp.get("setups") else "Calibrated Edge T+1")
            )

            history_records.append({
                "ticker": t,
                "name": meta["name"],
                "sector": meta["sector"],
                "adtv_idr": adtv_idr,
                "date_signal": date_signal,
                "date_eval": date_eval,
                "price_signal": c_yest,
                "target_tp": tp,
                "stop_loss": sl,
                "gain_pts": t_high - c_yest,
                "today_open": t_open,
                "today_high": t_high,
                "today_low": t_low,
                "today_close": t_close,
                "max_gain_pct": round(max_gain_pct, 2),
                "close_gain_pct": round(close_gain_pct, 2),
                "close_net_pct": round(close_net_pct, 2),
                "max_dd_pct": round(max_drawdown_pct, 2),
                "scalp_signal": scalp.get("signal", "N/A"),
                "scalp_score": scalp.get("score", 0),
                "setup_name": setup_display,
                "prob_up": prob_up,
                "edge_up": edge_up,
                "hit_tp": hit_tp,
                "hit_sl": hit_sl,
                "outcome": outcome,
                "badge_type": badge_type,
            })

    history_records.sort(key=lambda x: x["close_gain_pct"], reverse=True)
    total = len(history_records)
    win_count = sum(1 for r in history_records if r["badge_type"] == "WIN")
    loss_count = sum(1 for r in history_records if r["badge_type"] == "LOSS")
    ambiguous_count = sum(1 for r in history_records if r["badge_type"] == "AMBIGUOUS")
    neutral_count = total - win_count - loss_count - ambiguous_count
    # Win rate jujur terhadap seluruh sinyal tervalidasi (tidak menyembunyikan ambigu/loss)
    win_rate = (win_count / total * 100) if total > 0 else 0.0
    avg_max_gain = sum(r["max_gain_pct"] for r in history_records) / max(total, 1)
    avg_close_net = sum(r["close_net_pct"] for r in history_records) / max(total, 1)

    return {
        "records": history_records,
        "total": total,
        "win_count": win_count,
        "loss_count": loss_count,
        "ambiguous_count": ambiguous_count,
        "neutral_count": neutral_count,
        "win_rate": round(win_rate, 1),
        "avg_max_gain": round(avg_max_gain, 2),
        "avg_close_net": round(avg_close_net, 2),
        "date_signal": date_signal,
        "date_eval": date_eval,
    }
