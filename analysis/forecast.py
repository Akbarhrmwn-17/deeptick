"""analysis/forecast.py — Model Proyeksi & Probabilitas Arah Harga Esok Hari (Next-Day Forecast)

Menggunakan kombinasi metode kuantitatif & teknikal standar Wall Street:
1. Multi-Factor Directional Probability (% Naik vs % Turun vs % Sideways)
2. Tom DeMark Next-Day Range Projection
3. ATR Volatility Expansion Range
4. Floor Pivot Point (Level Make-or-Break Penentu Esok Pagi)
5. Skenario Taktis (Bullish vs Bearish) & Panduan Jam 09:00 WIB
"""

import pandas as pd
import numpy as np
from typing import Dict, Optional

from ta.momentum import RSIIndicator, StochasticOscillator
from ta.trend import EMAIndicator, MACD
from ta.volatility import AverageTrueRange


def calculate_next_day_forecast(
    df: pd.DataFrame,
    ticker: str = "",
    fundamental_data: Optional[Dict] = None,
    ihsg_regime: Optional[Dict] = None,
) -> Dict:
    """
    Hitung proyeksi arah pergerakan harga esok hari (T+1) menggunakan 3-Tier Adaptive Model:
    1. Base Technical Momentum (Closing Strength, Candle Body, Moving Average, Stoch, MACD, Volume)
    2. Tier 1: Penyesuaian Makro IHSG Berbasis Beta (Sensitivitas Saham vs IHSG)
    3. Tier 2: Fundamental Safety Overlay (Anti-Trap: Memisahkan Akumulasi Sehat vs Spekulasi Gorengan)
    4. Tier 3: Dual-Timeframe Probabilities (Peluang Lonjakan Pagi 09:00 vs Daya Tahan Sore 16:00)
    """
    if df.empty or len(df) < 25:
        return {}

    df = df.copy()
    c = df["close"]
    h = df["high"]
    l = df["low"]
    o = df["open"]
    v = df["volume"]

    last = df.iloc[-1]
    prev = df.iloc[-2] if len(df) > 1 else last
    prev2 = df.iloc[-3] if len(df) > 2 else prev

    curr_p = float(last["close"])
    open_p = float(last["open"])
    high_p = float(last["high"])
    low_p = float(last["low"])
    vol_p = float(last["volume"])

    # ─────────────────────────────────────────────────────────
    # 1. HITUNG INDIKATOR PENDUKUNG PROYEKSI
    # ─────────────────────────────────────────────────────────
    ema5_s = EMAIndicator(c, window=5).ema_indicator()
    ema13_s = EMAIndicator(c, window=13).ema_indicator()
    ema20_s = EMAIndicator(c, window=20).ema_indicator()
    ema5 = float(ema5_s.iloc[-1]) if not pd.isna(ema5_s.iloc[-1]) else curr_p
    ema13 = float(ema13_s.iloc[-1]) if not pd.isna(ema13_s.iloc[-1]) else curr_p
    ema20 = float(ema20_s.iloc[-1]) if not pd.isna(ema20_s.iloc[-1]) else curr_p

    atr_s = AverageTrueRange(h, l, c, window=14).average_true_range()
    atr = float(atr_s.iloc[-1]) if not pd.isna(atr_s.iloc[-1]) else max(high_p - low_p, curr_p * 0.02)

    stoch = StochasticOscillator(h, l, c, window=5, smooth_window=3)
    stoch_k = float(stoch.stoch().iloc[-1]) if not pd.isna(stoch.stoch().iloc[-1]) else 50.0
    stoch_d = float(stoch.stoch_signal().iloc[-1]) if not pd.isna(stoch.stoch_signal().iloc[-1]) else 50.0
    stoch_k_prev = float(stoch.stoch().iloc[-2]) if len(stoch.stoch()) > 1 and not pd.isna(stoch.stoch().iloc[-2]) else stoch_k

    rsi_s = RSIIndicator(c, window=14).rsi()
    rsi = float(rsi_s.iloc[-1]) if not pd.isna(rsi_s.iloc[-1]) else 50.0

    macd_obj = MACD(c, window_fast=12, window_slow=26, window_sign=9)
    macd_hist = float(macd_obj.macd_diff().iloc[-1]) if not pd.isna(macd_obj.macd_diff().iloc[-1]) else 0.0
    macd_hist_prev = float(macd_obj.macd_diff().iloc[-2]) if len(macd_obj.macd_diff()) > 1 and not pd.isna(macd_obj.macd_diff().iloc[-2]) else macd_hist

    vol_ma20 = float(v.tail(20).mean()) if len(v) >= 20 else vol_p
    vol_ratio = vol_p / max(vol_ma20, 1.0)

    # ─────────────────────────────────────────────────────────
    # 2. MODEL PROBABILITAS ARAH BESOK (MULTI-FACTOR SCORING)
    # ─────────────────────────────────────────────────────────
    score = 50.0
    reasons_bullish = []
    reasons_bearish = []

    # Faktor A: Posisi harga penutupan di dalam rentang harian (Closing Strength)
    day_range = max(high_p - low_p, 0.001)
    pos_in_range = (curr_p - low_p) / day_range
    if pos_in_range >= 0.70:
        score += 14.0
        reasons_bullish.append(f"Penutupan kuat di area atas rentang harian ({pos_in_range*100:.0f}% dari Low-High)")
    elif pos_in_range <= 0.30:
        score -= 14.0
        reasons_bearish.append(f"Penutupan lemah di area bawah rentang harian ({pos_in_range*100:.0f}% dari Low-High)")

    # Faktor B: Body Candle Hari Ini (Bullish vs Bearish candle)
    body_pct = (curr_p - open_p) / max(open_p, 1.0) * 100
    if body_pct >= 1.5:
        score += 8.0
        reasons_bullish.append(f"Candle harian hijau solid (+{body_pct:.1f}%)")
    elif body_pct <= -1.5:
        score -= 8.0
        reasons_bearish.append(f"Candle harian merah solid ({body_pct:.1f}%)")

    # Faktor C: Posisi vs EMA 5 dan EMA 20
    if curr_p > ema5 and ema5 > ema20:
        score += 10.0
        reasons_bullish.append(f"Harga berada di atas EMA5 (Rp {ema5:,.0f}) & EMA20 (Rp {ema20:,.0f})")
    elif curr_p < ema5 and ema5 < ema20:
        score -= 10.0
        reasons_bearish.append(f"Harga tertahan di bawah EMA5 (Rp {ema5:,.0f}) & EMA20 (Rp {ema20:,.0f})")
    elif curr_p > ema5:
        score += 4.0
    else:
        score -= 4.0

    # Faktor D: Fast Stochastic Slope & Cross
    if stoch_k > stoch_d and stoch_k > stoch_k_prev:
        score += 8.0
        reasons_bullish.append("Stochastic mengarah naik (momentum pembeli bertambah)")
    elif stoch_k < stoch_d and stoch_k < stoch_k_prev:
        score -= 8.0
        reasons_bearish.append("Stochastic mengarah turun (momentum penjual bertambah)")

    # Faktor E: MACD Histogram Delta
    if macd_hist > macd_hist_prev:
        score += 6.0
        reasons_bullish.append("Histogram MACD menguat ke atas")
    elif macd_hist < macd_hist_prev:
        score -= 6.0
        reasons_bearish.append("Histogram MACD melemah ke bawah")

    # Faktor F: Konfirmasi Volume
    if vol_ratio >= 1.5:
        if curr_p >= open_p:
            score += 6.0
            reasons_bullish.append(f"Volume akumulasi tebal ({vol_ratio:.1f}x rata-rata)")
        else:
            score -= 6.0
            reasons_bearish.append(f"Volume distribusi / tekanan jual tebal ({vol_ratio:.1f}x rata-rata)")

    raw_tech_score = score

    # ─────────────────────────────────────────────────────────
    # 2B. TIER 1: PENYESUAIAN MAKRO IHSG (BETA-SENSITIVE)
    # ─────────────────────────────────────────────────────────
    if ihsg_regime is None:
        try:
            from analysis.ihsg import analyze_ihsg_regime
            ihsg_regime = analyze_ihsg_regime()
        except Exception:
            ihsg_regime = {}

    ihsg_score = float(ihsg_regime.get("score", 0))
    ihsg_light = ihsg_regime.get("traffic_light", "🟡")
    ihsg_title = ihsg_regime.get("regime_title", "IHSG Netral")
    ihsg_change = float(ihsg_regime.get("change_pct", 0.0))

    blue_chips = {
        "BBCA", "BBRI", "BMRI", "BBNI", "TLKM", "ASII", "UNTR", "ICBP",
        "INDF", "PGAS", "ADRO", "PTBA", "ITMG", "SMGR", "CPIN", "AMRT", "MDKA", "ANTM"
    }
    clean_ticker = ticker.upper().replace(".JK", "").strip() if ticker else ""
    is_blue_chip = clean_ticker in blue_chips

    if is_blue_chip:
        beta_val = 0.95
        beta_label = "Tinggi (Selaras Tren IHSG)"
    elif clean_ticker:
        beta_val = 0.35
        beta_label = "Rendah (Small-Cap Mandiri)"
    else:
        beta_val = 0.60
        beta_label = "Moderat"

    ihsg_adj = 0.0
    if ihsg_light == "🟢":
        ihsg_adj = round(ihsg_score * (0.8 if is_blue_chip else 0.25), 1)
        ihsg_desc = f"IHSG Bullish ({ihsg_change:+.2f}%) memberi dorongan makro (+{ihsg_adj:.1f}%)"
    elif ihsg_light == "🔴":
        ihsg_adj = -round(abs(ihsg_score) * (1.2 if is_blue_chip else 0.4), 1)
        ihsg_desc = f"IHSG Tertekan ({ihsg_change:+.2f}%) menjadi beban resistensi ({ihsg_adj:.1f}%)"
    else:
        ihsg_adj = 0.0
        ihsg_desc = f"IHSG Konsolidasi ({ihsg_change:+.2f}%), pengaruh netral (0%)"

    score += ihsg_adj

    if ihsg_change <= -1.5 or ihsg_score <= -6:
        score = min(score, 45.0)
        reasons_bearish.append("⚠️ Peringatan Panik Makro: IHSG anjlok tajam, probabilitas kenaikan dibatasi!")

    # ─────────────────────────────────────────────────────────
    # 2C. TIER 2: FUNDAMENTAL SAFETY OVERLAY (ANTI-TRAP)
    # ─────────────────────────────────────────────────────────
    if fundamental_data is None and clean_ticker:
        try:
            from data.fundamental import fetch_quarterly_financials
            fundamental_data = fetch_quarterly_financials(clean_ticker)
        except Exception:
            fundamental_data = {}

    grade_code = "C"
    grade_title = "GRADE C (SPEKULATIF)"
    grade_desc = ""

    if fundamental_data:
        try:
            from data.fundamental import classify_tri_factor_grade
            grade_res = classify_tri_factor_grade(clean_ticker, fundamental_data)
            grade_code = grade_res.get("grade", "C")
            grade_title = grade_res.get("title", "GRADE C")
            grade_desc = grade_res.get("desc", "")
        except Exception:
            pass

    # ─────────────────────────────────────────────────────────
    # 3. PROYEKSI RENTANG HARGA BESOK (TOM DEMARK & ATR)
    # ─────────────────────────────────────────────────────────
    if curr_p < open_p:
        x = high_p + (2 * low_p) + curr_p
    elif curr_p > open_p:
        x = (2 * high_p) + low_p + curr_p
    else:
        x = high_p + low_p + (2 * curr_p)

    demark_high = max(curr_p, round((x / 2.0) - low_p, 0))
    demark_low = min(curr_p, max(1.0, round((x / 2.0) - high_p, 0)))

    atr_buffer = round(atr * 0.8, 0)
    expected_high = round(curr_p + atr_buffer, 0)
    expected_low = max(1.0, round(curr_p - atr_buffer, 0))

    proj_max = round(max(demark_high, expected_high), 0)
    proj_min = round(min(demark_low, expected_low), 0)
    upside_pct = round((proj_max - curr_p) / curr_p * 100, 1) if curr_p else 0
    downside_pct = round((curr_p - proj_min) / curr_p * 100, 1) if curr_p else 0

    # ─────────────────────────────────────────────────────────
    # 4. PIVOT POINT (LEVEL PENENTU BESOK PAGI)
    # ─────────────────────────────────────────────────────────
    pivot = round((high_p + low_p + curr_p) / 3.0, 0)
    r1 = round((2 * pivot) - low_p, 0)
    r2 = round(pivot + (high_p - low_p), 0)
    s1 = round((2 * pivot) - high_p, 0)
    s2 = round(pivot - (high_p - low_p), 0)

    # ─────────────────────────────────────────────────────────
    # 2D. TIER 3: DUAL-TIMEFRAME PROBABILITIES & LABELING
    # ─────────────────────────────────────────────────────────
    prob_up = max(10, min(90, int(round(score))))
    prob_down = 100 - prob_up

    open_inertia = 8 if pos_in_range >= 0.70 else (-6 if pos_in_range <= 0.30 else 0)
    prob_open_pop = max(12, min(88, int(round(raw_tech_score + open_inertia))))

    if grade_code == "D":
        prob_close_sustain = max(15, min(75, prob_up - 22))
    elif grade_code in ["A", "B"]:
        prob_close_sustain = max(20, min(85, prob_up + 4))
    else:
        prob_close_sustain = max(15, min(80, prob_up - 8))

    if grade_code == "D":
        signal_character = "⚡ SPEKULATIF (HIGH RISK - SCALPING ONLY)"
        confidence_tag = "Rendah (Hanya Scalping Kilat)"
        if prob_up >= 55:
            bias_label = "CENDERUNG NAIK (SPEKULATIF - SCALP ONLY)"
            bias_color = "#f59e0b"
            bias_emoji = "⚡"
            confidence = "Moderat (Khusus Pagi)"
            action_plan_tomorrow = (
                f"⚠️ Peringatan Fundamental Grade D: Perusahaan mencatat rugi/arus kas defisit. "
                f"Secara teknikal terdapat momentum pembukaan pagi ({prob_open_pop}%), namun risiko guyuran siang sangat tinggi "
                f"(peluang bertahan sore hanya {prob_close_sustain}%). Boleh scalping cepat jam 09:00-09:30 WIB, "
                f"wajib pasang Stop Loss disiplin di Rp {s1:,.0f} dan DILARANG SWING!"
            )
        else:
            bias_label = "CENDERUNG TURUN (RISIKO TINGGI)"
            bias_color = "#ef4444"
            bias_emoji = "☠️"
            confidence = "Tinggi (Hindari Beli)"
            action_plan_tomorrow = "Hindari pembelian. Saham memiliki fundamental rapuh dan tekanan jual teknikal."
    elif grade_code in ["A", "B"]:
        signal_character = f"🌟 INSTITUTIONAL / SWING GRADE ({grade_code})"
        confidence_tag = "Tinggi (Didukung Fundamental)"
        if prob_up >= 60:
            bias_label = "CENDERUNG NAIK (BULLISH AKUMULASI SEHAT)"
            bias_color = "#00C853"
            bias_emoji = "📈"
            confidence = "Tinggi"
            action_plan_tomorrow = (
                f"Saham memiliki fundamental Grade {grade_code} prima dan struktur akumulasi sehat. "
                f"Bias esok hari BULLISH ({prob_up}%). Boleh akumulasi beli saat pembukaan atau antre pullback di area Pivot Rp {pivot:,.0f}."
            )
        elif prob_up <= 40:
            bias_label = "CENDERUNG TURUN / KOREKSI SEHAT"
            bias_color = "#D50000"
            bias_emoji = "📉"
            confidence = "Moderat"
            action_plan_tomorrow = f"Tunggu konfirmasi pantulan di area support Rp {s1:,.0f} sebelum masuk."
        else:
            bias_label = "KONSOLIDASI SEHAT (AKUMULASI)"
            bias_color = "#FFD740"
            bias_emoji = "⚖️"
            confidence = "Netral"
            action_plan_tomorrow = f"Pantau pergerakan di rentang Rp {s1:,.0f} s/d Rp {r1:,.0f}."
    else:
        signal_character = "⚖️ TRADING ONLY (MOMENTUM TEKNIKAL)"
        confidence_tag = "Moderat"
        if prob_up >= 60:
            bias_label = "CENDERUNG NAIK (MOMENTUM TEKNIKAL)"
            bias_color = "#00C853"
            bias_emoji = "📈"
            confidence = "Moderat"
            action_plan_tomorrow = f"Momentum teknikal menguat ({prob_up}%). Entry aman di dekat Pivot Rp {pivot:,.0f} dengan Stop Loss ketat."
        elif prob_up <= 40:
            bias_label = "CENDERUNG TURUN (BEARISH)"
            bias_color = "#D50000"
            bias_emoji = "📉"
            confidence = "Moderat"
            action_plan_tomorrow = f"Tekanan jual aktif. Hindari beli selama harga di bawah Rp {pivot:,.0f}."
        else:
            bias_label = "KONSOLIDASI / SIDEWAYS"
            bias_color = "#FFD740"
            bias_emoji = "⚖️"
            confidence = "Netral"
            action_plan_tomorrow = f"Wait and see di rentang Rp {s1:,.0f} s/d Rp {r1:,.0f}."

    # ─────────────────────────────────────────────────────────
    # 5. DUA SKENARIO TAKTIS (BULLISH VS BEARISH)
    # ─────────────────────────────────────────────────────────
    scenario_bullish = {
        "title": "🟢 Skenario Bullish (Jika Pasar Positif)",
        "trigger": f"Harga pembukaan / awal sesi bertahan di atas Pivot Rp {pivot:,.0f}",
        "target_1": f"Rp {r1:,.0f} (+{round((r1-curr_p)/curr_p*100, 1)}%)",
        "target_2": f"Rp {r2:,.0f} (+{round((r2-curr_p)/curr_p*100, 1)}%)",
        "action": f"Boleh follow buy / scalping buy jika pembukaan di atas Rp {pivot:,.0f} disertai antrean bid tebal. Pasang target profit di Rp {r1:,.0f} s/d Rp {r2:,.0f}.",
    }

    scenario_bearish = {
        "title": "🔴 Skenario Bearish (Jika Tekanan Jual Berlanjut)",
        "trigger": f"Harga pembukaan / awal sesi gagal menembus atau jebol di bawah Pivot Rp {pivot:,.0f}",
        "support_1": f"Rp {s1:,.0f} (-{round((curr_p-s1)/curr_p*100, 1)}%)",
        "support_2": f"Rp {s2:,.0f} (-{round((curr_p-s2)/curr_p*100, 1)}%)",
        "action": f"Waspada penurunan lanjutan! Jika harga jebol di bawah Rp {pivot:,.0f}, hindari beli. Yang sudah punya barang, pasang stop loss/exit di bawah Rp {s1:,.0f}.",
    }

    return {
        "current_price": curr_p,
        "prob_up": prob_up,
        "prob_down": prob_down,
        "prob_open_pop": prob_open_pop,
        "prob_close_sustain": prob_close_sustain,
        "raw_tech_score": round(raw_tech_score, 1),
        "bias_label": bias_label,
        "bias_color": bias_color,
        "bias_emoji": bias_emoji,
        "confidence": confidence,
        "signal_character": signal_character,
        "reasons_bullish": reasons_bullish,
        "reasons_bearish": reasons_bearish,
        "demark_high": demark_high,
        "demark_low": demark_low,
        "expected_high": expected_high,
        "expected_low": expected_low,
        "proj_max": proj_max,
        "proj_min": proj_min,
        "upside_pct": upside_pct,
        "downside_pct": downside_pct,
        "pivot": pivot,
        "r1": r1,
        "r2": r2,
        "s1": s1,
        "s2": s2,
        "scenario_bullish": scenario_bullish,
        "scenario_bearish": scenario_bearish,
        "action_plan_tomorrow": action_plan_tomorrow,
        "atr": round(atr, 1),
        "ihsg_influence": {
            "regime_title": ihsg_title,
            "traffic_light": ihsg_light,
            "change_pct": ihsg_change,
            "beta": beta_val,
            "beta_label": beta_label,
            "adjustment_pct": ihsg_adj,
            "desc": ihsg_desc,
        },
        "fundamental_context": {
            "grade": grade_code,
            "title": grade_title,
            "character": signal_character,
            "confidence_tag": confidence_tag,
            "is_toxic": grade_code == "D",
        },
    }


def get_watchlist_forecast_radar(watchlist: list) -> list:
    """
    Screening seluruh saham di watchlist untuk menghasilkan Leaderboard Radar Esok Hari.
    Return list of dict terurut dari probabilitas naik tertinggi ke terendah.
    """
    from data.fetcher import get_price_df_from_db
    from analysis.scalping import generate_scalping_signals
    from analysis.technical import get_smart_money_flow

    results = []
    for item in watchlist:
        ticker = item.get("ticker", "")
        name = item.get("name", "")
        sector = item.get("sector", "")
        if not ticker:
            continue

        df = get_price_df_from_db(ticker, limit=100)
        if df.empty or len(df) < 25:
            continue

        fc = calculate_next_day_forecast(df)
        if not fc:
            continue

        # Setup scalping jika ada
        sc = generate_scalping_signals(df)
        setups = sc.get("setups", [])
        setup_names = ", ".join([s["name"].split("(")[0].strip() for s in setups]) if setups else "Tidak ada"

        # Smart money flow (CMF & OBV)
        smf = get_smart_money_flow(df)

        curr = fc["current_price"]
        pivot = fc["pivot"]
        dist_pivot = round((curr - pivot) / max(pivot, 1) * 100, 1)

        results.append({
            "ticker": ticker,
            "name": name,
            "sector": sector,
            "price": curr,
            "prob_up": fc["prob_up"],
            "prob_down": fc["prob_down"],
            "bias_label": fc["bias_label"],
            "bias_color": fc["bias_color"],
            "bias_emoji": fc["bias_emoji"],
            "confidence": fc["confidence"],
            "pivot": pivot,
            "dist_pivot": dist_pivot,
            "proj_max": fc["proj_max"],
            "proj_min": fc["proj_min"],
            "upside_pct": fc["upside_pct"],
            "downside_pct": fc["downside_pct"],
            "scalp_signal": sc.get("signal", "—"),
            "scalp_setups": setup_names,
            "cmf_status": smf.get("cmf_status", "—"),
            "cmf_val": smf.get("cmf", 0),
            "cmf_color": smf.get("cmf_color", "#888"),
            "obv_trend": smf.get("obv_trend", "—"),
            "divergence": smf.get("divergence", "Tidak ada"),
            "action_plan_tomorrow": fc["action_plan_tomorrow"],
        })

    # Urutkan berdasarkan probabilitas naik tertinggi
    results.sort(key=lambda x: x["prob_up"], reverse=True)
    return results
