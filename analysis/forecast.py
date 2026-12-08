"""analysis/forecast.py — Proyeksi Arah Harga Esok Hari (T+1) yang Terkalibrasi Data Historis

Prinsip (standar kuantitatif):
1. Skor teknikal mentah (closing strength, candle, EMA, stochastic, MACD, volume) TIDAK langsung
   dianggap probabilitas. Skor hanya dipakai untuk mencari hari-hari di masa lalu dengan kondisi
   serupa (k-nearest neighbours) pada saham yang sama.
2. Probabilitas = frekuensi riil yang terjadi besoknya pada kondisi serupa (Naik / Flat / Turun),
   di-shrink ke base rate saham tsb (Bayesian shrinkage) agar tidak overconfident saat sampel kecil.
3. Pengaruh IHSG dihitung empiris: seberapa beda perilaku saham ini setelah IHSG naik/flat/turun,
   memakai kondisi IHSG pada TANGGAL YANG SAMA dengan data saham (tanpa bocoran data masa depan).
4. Beta dihitung riil dari regresi return saham vs IHSG 120 hari terakhir.
5. Rentang harga besok = persentil historis pergerakan High/Low (85% / 15%), dibulatkan ke fraksi
   harga (tick size) BEI.
6. Fundamental (Grade A-D) hanya memberi label risiko & gaya trading, tidak memanipulasi angka %.
"""

import math
from datetime import datetime, time as dtime
from typing import Dict, Optional, List

import numpy as np
import pandas as pd

from ta.momentum import StochasticOscillator
from ta.trend import EMAIndicator, MACD
from ta.volatility import AverageTrueRange

WARMUP_BARS = 30          # bar awal yang dibuang karena indikator belum stabil
CALIB_LOOKBACK = 500      # maksimal bar historis untuk kalibrasi
RANGE_LOOKBACK = 120      # bar historis untuk regresi beta
RANGE_QUANTILE_WIN = 60   # bar terbaru untuk persentil rentang harga (adaptif rezim volatilitas)
MIN_CALIB_SAMPLES = 40    # minimal sampel agar probabilitas dianggap terkalibrasi
PRIOR_WEIGHT = 50         # kekuatan shrinkage ke base rate (optimal di backtest walk-forward)
IHSG_KNN_PENALTY = 6.0    # penalti jarak kNN bila rezim harian IHSG berbeda
IHSG_FLAT_BAND = 0.4      # |%chg IHSG| < 0.4% dianggap flat


# ════════════════════════════════════════════════════════════════
# UTILITAS
# ════════════════════════════════════════════════════════════════

def idx_tick_size(price: float) -> float:
    """Fraksi harga (tick size) BEI."""
    if price < 200:
        return 1.0
    if price < 500:
        return 2.0
    if price < 2000:
        return 5.0
    if price < 5000:
        return 10.0
    return 25.0


def round_to_tick(price: float, mode: str = "nearest", is_index: bool = False) -> float:
    if price is None or not np.isfinite(price):
        return price
    if is_index:
        return round(float(price), 1)
    price = max(float(price), 1.0)
    t = idx_tick_size(price)
    q = price / t
    if mode == "up":
        q = math.ceil(q - 1e-9)
    elif mode == "down":
        q = math.floor(q + 1e-9)
    else:
        q = round(q)
    return float(max(q * t, 1.0))


def clean_price_df(df: pd.DataFrame) -> pd.DataFrame:
    """Rapikan data harga: urut tanggal, buang duplikat, buang hari tanpa transaksi, perbaiki OHLC."""
    if df is None or df.empty:
        return pd.DataFrame()
    d = df.copy()
    if "date" in d.columns:
        d["date"] = pd.to_datetime(d["date"])
        if getattr(d["date"].dt, "tz", None) is not None:
            d["date"] = d["date"].dt.tz_localize(None)
        d["date"] = d["date"].dt.normalize()
        d = d.sort_values("date").drop_duplicates("date", keep="last")
    for col in ["open", "high", "low", "close", "volume"]:
        d[col] = pd.to_numeric(d[col], errors="coerce")
    d = d.dropna(subset=["open", "high", "low", "close"])
    d = d[d["close"] > 0]
    d["volume"] = d["volume"].fillna(0)
    # Hari tanpa transaksi (suspensi / saham tidur): volume 0 dan high == low
    no_trade = (d["volume"] <= 0) & (d["high"] == d["low"])
    if no_trade.mean() < 0.9:  # jangan buang jika seluruh data memang tanpa volume (mis. indeks)
        d = d[~no_trade]
    d["high"] = d[["high", "open", "close"]].max(axis=1)
    d["low"] = d[["low", "open", "close"]].min(axis=1)
    return d.reset_index(drop=True)


def _select(conds, vals, default=0.0):
    return np.select([np.asarray(c, dtype=bool) for c in conds], vals, default=default)


def compute_score_frame(d: pd.DataFrame) -> pd.DataFrame:
    """Skor teknikal mentah per bar (vektor) + outcome hari berikutnya."""
    c, h, l, o, v = d["close"], d["high"], d["low"], d["open"], d["volume"]
    rng = (h - l)
    pos = np.where(rng > 0, (c - l) / rng.replace(0, np.nan), 0.5)
    pos = np.nan_to_num(pos, nan=0.5)

    body = (c - o) / o.clip(lower=1.0) * 100
    ema5 = EMAIndicator(c, window=5).ema_indicator()
    ema20 = EMAIndicator(c, window=20).ema_indicator()
    st = StochasticOscillator(h, l, c, window=5, smooth_window=3)
    k = st.stoch().fillna(50.0)
    dd = st.stoch_signal().fillna(50.0)
    kprev = k.shift(1)
    mh = MACD(c, window_fast=12, window_slow=26, window_sign=9).macd_diff()
    mh_prev = mh.shift(1)
    vol_ma = v.rolling(20, min_periods=5).mean()
    vr = v / vol_ma.clip(lower=1.0)

    f = pd.DataFrame(index=d.index)
    f["pos"] = pos
    f["body"] = body
    f["ema5"] = ema5
    f["ema20"] = ema20
    f["vol_ratio"] = vr
    f["fA"] = _select([pos >= 0.70, pos <= 0.30], [14, -14])
    f["fB"] = _select([body >= 1.5, body <= -1.5], [8, -8])
    f["fC"] = _select(
        [(c > ema5) & (ema5 > ema20), (c < ema5) & (ema5 < ema20), c > ema5], [10, -10, 4], default=-4
    )
    f["fD"] = _select([(k > dd) & (k > kprev), (k < dd) & (k < kprev)], [8, -8])
    f["fE"] = _select([mh > mh_prev, mh < mh_prev], [6, -6])
    f["fF"] = _select([(vr >= 1.5) & (c >= o), (vr >= 1.5) & (c < o)], [6, -6])
    f["score"] = 50 + f[["fA", "fB", "fC", "fD", "fE", "fF"]].sum(axis=1)

    nc, nh, nl, no = c.shift(-1), h.shift(-1), l.shift(-1), o.shift(-1)
    f["ret"] = nc / c - 1
    f["up_exc"] = nh / c - 1
    f["dn_exc"] = nl / c - 1
    tick_pct = c.apply(idx_tick_size) / c
    f["pop_thr"] = np.maximum(0.01, tick_pct)
    f["pop_hit"] = (f["up_exc"] >= f["pop_thr"]).astype(float)
    f["sustain_hit"] = (nc > no).astype(float)
    f.loc[nc.isna(), ["pop_hit", "sustain_hit"]] = np.nan
    return f


def _ihsg_change_series(ihsg_df: pd.DataFrame) -> pd.Series:
    i = clean_price_df(ihsg_df)
    if i.empty:
        return pd.Series(dtype=float)
    s = i.set_index("date")["close"].pct_change() * 100
    return s


def _ihsg_state(chg: float) -> str:
    if chg is None or not np.isfinite(chg):
        return "flat"
    if chg >= IHSG_FLAT_BAND:
        return "up"
    if chg <= -IHSG_FLAT_BAND:
        return "down"
    return "flat"


def _data_status(last_date: pd.Timestamp) -> Dict:
    try:
        from config import TZ
        now = datetime.now(TZ)
    except Exception:
        now = datetime.now()
    today = now.date()
    last = pd.Timestamp(last_date).date()
    after_close = now.time() >= dtime(16, 15)
    today_is_bday = bool(np.is_busday(today))
    if today_is_bday and after_close:
        expected = today
    else:
        expected = pd.Timestamp(np.busday_offset(today, -1, roll="backward")).date() if today_is_bday \
            else pd.Timestamp(np.busday_offset(today, 0, roll="backward")).date()
    lag = int(np.busday_count(last, expected)) if last < expected else 0
    is_partial = bool(last == today and today_is_bday and not after_close)
    if lag >= 1:
        msg = (f"⚠️ Data harga terakhir {last:%d %b %Y} — tertinggal ±{lag} hari bursa. "
               f"Klik 'Refresh Data' agar proyeksi memakai data terbaru (abaikan jika kemarin libur bursa).")
    elif is_partial:
        msg = (f"⏳ Candle {last:%d %b %Y} masih berjalan (bursa belum tutup). Proyeksi besok baru valid "
               f"setelah penutupan 16:00 WIB.")
    else:
        msg = f"✅ Data up-to-date (penutupan {last:%d %b %Y})."
    return {"last_date": str(last), "lag_days": lag, "is_stale": lag >= 1, "is_partial": is_partial, "message": msg}


# ════════════════════════════════════════════════════════════════
# MODEL UTAMA
# ════════════════════════════════════════════════════════════════

def calculate_next_day_forecast(
    df: pd.DataFrame,
    ticker: str = "",
    fundamental_data: Optional[Dict] = None,
    ihsg_regime: Optional[Dict] = None,
    ihsg_df: Optional[pd.DataFrame] = None,
    include_fundamental: bool = True,
    is_index: bool = False,
    check_freshness: bool = True,
    use_ihsg_conditional: bool = True,
) -> Dict:
    """Proyeksi T+1 terkalibrasi. Return {} jika data < 25 bar."""
    d = clean_price_df(df)
    if d.empty or len(d) < 25:
        return {}

    clean_ticker = ticker.upper().replace(".JK", "").strip() if ticker else ""
    last = d.iloc[-1]
    curr_p = float(last["close"])
    open_p = float(last["open"])
    high_p = float(last["high"])
    low_p = float(last["low"])
    last_date = last["date"] if "date" in d.columns else None

    f = compute_score_frame(d)
    raw_score = float(f["score"].iloc[-1])
    fl = f.iloc[-1]

    # ── Alasan teknikal (bar terakhir) ──────────────────────
    reasons_bullish: List[str] = []
    reasons_bearish: List[str] = []
    if fl["fA"] > 0:
        reasons_bullish.append(f"Penutupan kuat di area atas rentang harian ({fl['pos']*100:.0f}% dari Low-High)")
    elif fl["fA"] < 0:
        reasons_bearish.append(f"Penutupan lemah di area bawah rentang harian ({fl['pos']*100:.0f}% dari Low-High)")
    if fl["fB"] > 0:
        reasons_bullish.append(f"Candle harian hijau solid (+{fl['body']:.1f}%)")
    elif fl["fB"] < 0:
        reasons_bearish.append(f"Candle harian merah solid ({fl['body']:.1f}%)")
    if fl["fC"] == 10:
        reasons_bullish.append(f"Harga di atas EMA5 (Rp {fl['ema5']:,.0f}) & EMA20 (Rp {fl['ema20']:,.0f})")
    elif fl["fC"] == -10:
        reasons_bearish.append(f"Harga di bawah EMA5 (Rp {fl['ema5']:,.0f}) & EMA20 (Rp {fl['ema20']:,.0f})")
    if fl["fD"] > 0:
        reasons_bullish.append("Stochastic mengarah naik (momentum pembeli bertambah)")
    elif fl["fD"] < 0:
        reasons_bearish.append("Stochastic mengarah turun (momentum penjual bertambah)")
    if fl["fE"] > 0:
        reasons_bullish.append("Histogram MACD menguat")
    elif fl["fE"] < 0:
        reasons_bearish.append("Histogram MACD melemah")
    if fl["fF"] > 0:
        reasons_bullish.append(f"Volume akumulasi tebal ({fl['vol_ratio']:.1f}x rata-rata)")
    elif fl["fF"] < 0:
        reasons_bearish.append(f"Volume distribusi tebal ({fl['vol_ratio']:.1f}x rata-rata)")

    # ── Sampel historis untuk kalibrasi (hanya data yang sudah punya outcome) ──
    hist = f.iloc[WARMUP_BARS:-1].dropna(subset=["ret"]).tail(CALIB_LOOKBACK)
    n_hist = len(hist)
    calibrated = n_hist >= MIN_CALIB_SAMPLES

    if n_hist > 0:
        base_up = float((hist["ret"] > 0).mean())
        base_flat = float((hist["ret"] == 0).mean())
        base_down = float((hist["ret"] < 0).mean())
        base_pop = float(hist["pop_hit"].astype(float).mean())
        base_sus = float(hist["sustain_hit"].astype(float).mean())
    else:
        base_up, base_flat, base_down, base_pop, base_sus = 0.45, 0.10, 0.45, 0.5, 0.45

    p_up, p_flat, p_down = base_up, base_flat, base_down
    p_pop, p_sus = base_pop, base_sus
    n_similar = 0
    signal_corr = 0.0
    if calibrated:
        k = int(np.clip(round(n_hist * 0.25), 30, 80))
        k = min(k, n_hist)
        dist = (hist["score"] - raw_score).abs().values
        idx = np.argsort(dist, kind="stable")[:k]
        nb = hist.iloc[idx]
        n_similar = k
        m = PRIOR_WEIGHT
        p_up = ((nb["ret"] > 0).sum() + m * base_up) / (k + m)
        p_flat = ((nb["ret"] == 0).sum() + m * base_flat) / (k + m)
        p_down = ((nb["ret"] < 0).sum() + m * base_down) / (k + m)
        p_pop = (nb["pop_hit"].astype(float).sum() + m * base_pop) / (k + m)
        p_sus = (nb["sustain_hit"].astype(float).sum() + m * base_sus) / (k + m)
        try:
            signal_corr = float(hist[["score", "ret"]].corr(method="spearman").iloc[0, 1])
            if not np.isfinite(signal_corr):
                signal_corr = 0.0
        except Exception:
            signal_corr = 0.0

    # ── Tier IHSG: regime as-of tanggal yang sama + beta riil + kondisional empiris ──
    ihsg_adj_pts = 0.0
    beta_val = None
    beta_corr = None
    ihsg_change = 0.0
    if ihsg_regime is None and not is_index:
        if ihsg_df is None:
            try:
                from analysis.ihsg import get_ihsg_history
                ihsg_df = get_ihsg_history()
            except Exception:
                ihsg_df = None
        ihsg_regime = {}
        if ihsg_df is not None and not ihsg_df.empty and last_date is not None:
            try:
                from analysis.ihsg import analyze_ihsg_regime
                idf = clean_price_df(ihsg_df)
                idf = idf[idf["date"] <= last_date]
                if len(idf) >= 30:
                    ihsg_regime = analyze_ihsg_regime(idf)
            except Exception:
                ihsg_regime = {}
    ihsg_regime = ihsg_regime or {}
    ihsg_light = ihsg_regime.get("traffic_light", "🟡")
    ihsg_title = ihsg_regime.get("regime_title", "Data IHSG tidak tersedia" if not is_index else "Indeks acuan")
    ihsg_change = float(ihsg_regime.get("change_pct", 0.0) or 0.0)

    if not is_index and ihsg_df is not None and not ihsg_df.empty and "date" in d.columns:
        try:
            ichg = _ihsg_change_series(ihsg_df)
            s_ret = d.set_index("date")["close"].pct_change() * 100
            joined = pd.concat([s_ret.rename("s"), ichg.rename("i")], axis=1, join="inner").dropna()
            joined = joined[joined.index <= last_date]
            jb = joined.tail(RANGE_LOOKBACK)
            if len(jb) >= 40 and jb["i"].var() > 0:
                beta_val = round(float(jb["s"].cov(jb["i"]) / jb["i"].var()), 2)
                beta_corr = round(float(jb["s"].corr(jb["i"])), 2)

            if use_ihsg_conditional and calibrated:
                h_dates = d.loc[hist.index, "date"]
                h_state = np.array([_ihsg_state(v) for v in ichg.reindex(h_dates.values).values])
                cur_state = _ihsg_state(ichg.get(last_date, np.nan))
                k = int(np.clip(round(n_hist * 0.25), 30, 80))
                k = min(k, n_hist)
                dist_ihsg = (hist["score"] - raw_score).abs().values + np.where(
                    h_state == cur_state, 0.0, IHSG_KNN_PENALTY
                )
                idx_i = np.argsort(dist_ihsg, kind="stable")[:k]
                nb_i = hist.iloc[idx_i]
                m = PRIOR_WEIGHT
                before_up = p_up
                p_up = ((nb_i["ret"] > 0).sum() + m * base_up) / (k + m)
                p_flat = ((nb_i["ret"] == 0).sum() + m * base_flat) / (k + m)
                p_down = ((nb_i["ret"] < 0).sum() + m * base_down) / (k + m)
                p_pop = (nb_i["pop_hit"].astype(float).sum() + m * base_pop) / (k + m)
                p_sus = (nb_i["sustain_hit"].astype(float).sum() + m * base_sus) / (k + m)
                ihsg_adj_pts = round((p_up - before_up) * 100, 1)
        except Exception:
            pass

    if is_index:
        beta_val, beta_label = 1.0, "Indeks acuan"
    elif beta_val is None:
        beta_label = "Tidak cukup data"
    elif beta_val >= 1.1:
        beta_label = "Tinggi (lebih liar dari IHSG)"
    elif beta_val >= 0.7:
        beta_label = "Sedang-Tinggi (searah IHSG)"
    elif beta_val >= 0.3:
        beta_label = "Rendah (cukup mandiri)"
    else:
        beta_label = "Sangat rendah (bergerak mandiri)"

    if is_index:
        ihsg_desc = "Ini adalah indeks acuan itu sendiri."
    elif ihsg_adj_pts > 0:
        ihsg_desc = f"IHSG {ihsg_change:+.2f}% — historis saham ini lebih sering naik setelah kondisi IHSG serupa (+{ihsg_adj_pts:.1f} poin)"
    elif ihsg_adj_pts < 0:
        ihsg_desc = f"IHSG {ihsg_change:+.2f}% — historis saham ini lebih sering melemah setelah kondisi IHSG serupa ({ihsg_adj_pts:.1f} poin)"
    else:
        ihsg_desc = f"IHSG {ihsg_change:+.2f}% — tidak ada pengaruh signifikan secara historis"

    # ── Angka akhir (integer, total 100) ─────────────────────
    prob_up = int(round(p_up * 100))
    prob_down = int(round(p_down * 100))
    if prob_up + prob_down > 100:
        if prob_up >= prob_down:
            prob_up = 100 - prob_down
        else:
            prob_down = 100 - prob_up
    prob_flat = 100 - prob_up - prob_down
    base_up_pct = round(base_up * 100)
    base_down_pct = round(base_down * 100)
    base_flat_pct = round(base_flat * 100)
    edge_up = prob_up - base_up_pct
    edge_down = prob_down - base_down_pct
    prob_open_pop = int(round(p_pop * 100))
    prob_close_sustain = int(round(p_sus * 100))
    pop_thr_pct = round(float(fl["pop_thr"]) * 100, 1)

    if n_hist >= 150 and abs(signal_corr) >= 0.10:
        reliability = "Cukup"
    elif abs(signal_corr) >= 0.05:
        reliability = "Lemah"
    else:
        reliability = "Sangat lemah"

    # ── Fundamental (label risiko saja) ─────────────────────
    grade_code, grade_title = "C", "GRADE C (SPEKULATIF)"
    if include_fundamental and not is_index:
        if fundamental_data is None and clean_ticker:
            try:
                from data.fundamental import fetch_quarterly_financials
                fundamental_data = fetch_quarterly_financials(clean_ticker)
            except Exception:
                fundamental_data = {}
        if fundamental_data:
            try:
                from data.fundamental import classify_tri_factor_grade
                g = classify_tri_factor_grade(clean_ticker, fundamental_data)
                grade_code = g.get("grade", "C")
                grade_title = g.get("title", grade_title)
            except Exception:
                pass

    # ── Rentang harga besok (persentil P75 / P25 60 hari terakhir) ──
    atr_s = AverageTrueRange(d["high"], d["low"], d["close"], window=14).average_true_range()
    atr = float(atr_s.iloc[-1]) if not pd.isna(atr_s.iloc[-1]) else max(high_p - low_p, curr_p * 0.02)
    rh = f.iloc[WARMUP_BARS:-1].dropna(subset=["ret"]).tail(RANGE_QUANTILE_WIN)
    if len(rh) >= 30:
        q_hi = float(rh["up_exc"].quantile(0.75))
        q_lo = float(rh["dn_exc"].quantile(0.25))
        q_hi_med = float(rh["up_exc"].median())
        q_lo_med = float(rh["dn_exc"].median())
    else:
        q_hi, q_lo = 0.6 * atr / curr_p, -0.6 * atr / curr_p
        q_hi_med, q_lo_med = 0.35 * atr / curr_p, -0.35 * atr / curr_p
    proj_max = round_to_tick(curr_p * (1 + max(q_hi, 0)), "up", is_index)
    proj_min = round_to_tick(curr_p * (1 + min(q_lo, 0)), "down", is_index)
    expected_high = round_to_tick(curr_p * (1 + max(q_hi_med, 0)), "up", is_index)
    expected_low = round_to_tick(curr_p * (1 + min(q_lo_med, 0)), "down", is_index)
    upside_pct = round((proj_max - curr_p) / curr_p * 100, 1)
    downside_pct = round((curr_p - proj_min) / curr_p * 100, 1)

    # DeMark (referensi klasik)
    if curr_p < open_p:
        x = high_p + 2 * low_p + curr_p
    elif curr_p > open_p:
        x = 2 * high_p + low_p + curr_p
    else:
        x = high_p + low_p + 2 * curr_p
    demark_high = round_to_tick(max(curr_p, x / 2.0 - low_p), "nearest", is_index)
    demark_low = round_to_tick(min(curr_p, max(1.0, x / 2.0 - high_p)), "nearest", is_index)

    # ── Pivot klasik (dibulatkan ke tick) ────────────────────
    pv = (high_p + low_p + curr_p) / 3.0
    pivot = round_to_tick(pv, "nearest", is_index)
    r1 = round_to_tick(2 * pv - low_p, "nearest", is_index)
    r2 = round_to_tick(pv + (high_p - low_p), "nearest", is_index)
    s1 = round_to_tick(2 * pv - high_p, "nearest", is_index)
    s2 = round_to_tick(pv - (high_p - low_p), "nearest", is_index)

    # ── Bias & keyakinan ─────────────────────────────────────
    if edge_up >= 3 and prob_up >= prob_down:
        direction = "UP"
    elif edge_down >= 3 and prob_down >= prob_up:
        direction = "DOWN"
    else:
        direction = "NEUTRAL"

    max_edge = max(abs(edge_up), abs(edge_down))
    if not calibrated:
        confidence = "Rendah (data historis < 40 hari)"
    elif max_edge >= 12 and reliability == "Cukup":
        confidence = "Tinggi"
    elif max_edge >= 7 and reliability != "Sangat lemah":
        confidence = "Sedang"
    else:
        confidence = "Rendah"

    if grade_code == "D":
        signal_character = "⚡ SPEKULATIF (FUNDAMENTAL LEMAH — SCALPING ONLY)"
        confidence_tag = "Risiko fundamental tinggi"
    elif grade_code in ("A", "B"):
        signal_character = f"🌟 FUNDAMENTAL KUAT (GRADE {grade_code}) — LAYAK SWING"
        confidence_tag = "Didukung fundamental"
    else:
        signal_character = "⚖️ TRADING (MOMENTUM TEKNIKAL)"
        confidence_tag = "Netral"

    base_txt = f"(normalnya naik {base_up_pct}% / turun {base_down_pct}% / flat {base_flat_pct}%)"
    if direction == "UP":
        bias_emoji = "📈" if grade_code != "D" else "⚡"
        bias_color = "#00C853" if grade_code != "D" else "#f59e0b"
        bias_label = "CENDERUNG NAIK" + (" (SPEKULATIF)" if grade_code == "D" else "")
        if grade_code == "D":
            action_plan_tomorrow = (
                f"Peluang naik {prob_up}% {base_txt}. Fundamental Grade D: hanya untuk scalping cepat, "
                f"jangan menginap. Entry dekat Pivot Rp {pivot:,.0f}, Stop Loss disiplin di bawah Rp {s1:,.0f}."
            )
        else:
            action_plan_tomorrow = (
                f"Peluang naik {prob_up}% {base_txt}. Entry bertahap dekat Pivot Rp {pivot:,.0f}, "
                f"target Rp {r1:,.0f}–{proj_max:,.0f}, Stop Loss di bawah Rp {s1:,.0f}."
            )
    elif direction == "DOWN":
        bias_emoji, bias_color = "📉", "#D50000"
        bias_label = "CENDERUNG TURUN"
        action_plan_tomorrow = (
            f"Peluang turun {prob_down}% {base_txt}. Hindari beli di pembukaan; tunggu harga kembali di atas "
            f"Pivot Rp {pivot:,.0f} atau pantulan di support Rp {s1:,.0f}–{proj_min:,.0f}."
        )
    else:
        bias_emoji, bias_color = "⚖️", "#FFD740"
        bias_label = "NETRAL / TIDAK ADA KEUNGGULAN"
        action_plan_tomorrow = (
            f"Kondisi serupa di masa lalu tidak memberi arah jelas {base_txt}. Wait & see; jadikan Pivot "
            f"Rp {pivot:,.0f} sebagai kompas, rentang wajar Rp {proj_min:,.0f}–{proj_max:,.0f}."
        )
    if confidence.startswith("Rendah") and direction != "NEUTRAL":
        action_plan_tomorrow += " Keyakinan model rendah — kecilkan ukuran lot."

    if calibrated:
        stat_reason = (f"📊 Dari {n_similar} hari dengan kondisi teknikal serupa: besoknya naik {round(p_up*100)}%, "
                       f"flat {prob_flat}%, turun {round(p_down*100)}%")
        (reasons_bullish if direction == "UP" else reasons_bearish if direction == "DOWN" else reasons_bullish).insert(0, stat_reason)

    scenario_bullish = {
        "title": "🟢 Skenario Bullish (Jika Pasar Positif)",
        "trigger": f"Harga pembukaan / awal sesi bertahan di atas Pivot Rp {pivot:,.0f}",
        "target_1": f"Rp {r1:,.0f} (+{round((r1-curr_p)/curr_p*100, 1)}%)",
        "target_2": f"Rp {r2:,.0f} (+{round((r2-curr_p)/curr_p*100, 1)}%)",
        "action": f"Boleh follow buy jika pembukaan di atas Rp {pivot:,.0f} disertai antrean bid tebal. Target Rp {r1:,.0f} s/d Rp {r2:,.0f}.",
    }
    scenario_bearish = {
        "title": "🔴 Skenario Bearish (Jika Tekanan Jual Berlanjut)",
        "trigger": f"Harga pembukaan / awal sesi gagal bertahan di atas Pivot Rp {pivot:,.0f}",
        "support_1": f"Rp {s1:,.0f} (-{round((curr_p-s1)/curr_p*100, 1)}%)",
        "support_2": f"Rp {s2:,.0f} (-{round((curr_p-s2)/curr_p*100, 1)}%)",
        "action": f"Jika harga jebol di bawah Rp {pivot:,.0f}, hindari beli. Yang sudah punya barang, pasang stop loss di bawah Rp {s1:,.0f}.",
    }

    data_status = _data_status(last_date) if (check_freshness and last_date is not None) else {}

    return {
        "current_price": curr_p,
        "as_of_date": str(pd.Timestamp(last_date).date()) if last_date is not None else "",
        "prob_up": prob_up,
        "prob_flat": prob_flat,
        "prob_down": prob_down,
        "base_up": base_up_pct,
        "base_flat": base_flat_pct,
        "base_down": base_down_pct,
        "edge_up": edge_up,
        "edge_down": edge_down,
        "direction": direction,
        "prob_open_pop": prob_open_pop,
        "prob_close_sustain": prob_close_sustain,
        "pop_threshold_pct": pop_thr_pct,
        "raw_tech_score": round(raw_score, 1),
        "calibrated": calibrated,
        "sample_size": n_hist,
        "n_similar": n_similar,
        "signal_corr": round(signal_corr, 3),
        "signal_reliability": reliability,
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
        "data_status": data_status,
        "ihsg_influence": {
            "regime_title": ihsg_title,
            "traffic_light": ihsg_light,
            "change_pct": ihsg_change,
            "beta": beta_val if beta_val is not None else "-",
            "beta_corr": beta_corr,
            "beta_label": beta_label,
            "adjustment_pct": ihsg_adj_pts,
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


# ════════════════════════════════════════════════════════════════
# RAPOR AKURASI (WALK-FORWARD BACKTEST)
# ════════════════════════════════════════════════════════════════

def evaluate_forecast_accuracy(
    df: pd.DataFrame,
    ticker: str = "",
    ihsg_df: Optional[pd.DataFrame] = None,
    n_days: int = 120,
    min_history: int = 120,
    is_index: bool = False,
) -> Dict:
    """Uji jujur: untuk setiap hari t, model hanya melihat data s/d t, lalu dicocokkan dengan t+1.

    Metrik:
    - hit rate sinyal NAIK/TURUN vs base rate
    - Brier score 3-kelas (naik/flat/turun) model vs baseline (base rate) → Brier Skill Score
    - tabel kalibrasi (prediksi vs realisasi)
    - cakupan rentang harga & sentuhan R1/S1
    """
    d = clean_price_df(df)
    if len(d) < min_history + 10:
        return {"available": False, "reason": f"Butuh minimal {min_history + 10} hari bursa (tersedia {len(d)})."}
    if ihsg_df is None and not is_index:
        try:
            from analysis.ihsg import get_ihsg_history
            ihsg_df = get_ihsg_history()
        except Exception:
            ihsg_df = None

    start = max(min_history, len(d) - 1 - n_days)
    f = compute_score_frame(d)
    sc = f["score"].values
    ret_arr = f["ret"].values
    up_exc = f["up_exc"].values
    dn_exc = f["dn_exc"].values
    c_arr, h_arr, l_arr = d["close"].values, d["high"].values, d["low"].values
    dates_arr = d["date"].values

    has_ihsg = (not is_index) and (ihsg_df is not None) and (not ihsg_df.empty)
    if has_ihsg:
        ichg = _ihsg_change_series(ihsg_df)
        istates = np.array([_ihsg_state(v) for v in ichg.reindex(dates_arr).values])
    else:
        istates = None

    rows = []
    for i in range(start, len(d) - 1):
        s0 = max(WARMUP_BARS, i - CALIB_LOOKBACK)
        r_h = ret_arr[s0:i]
        sc_h = sc[s0:i]
        n_h = len(r_h)
        if n_h < MIN_CALIB_SAMPLES:
            continue
        up_h = (r_h > 0).astype(float)
        fl_h = (r_h == 0).astype(float)
        dn_h = (r_h < 0).astype(float)
        bu, bf, bd = float(up_h.mean()), float(fl_h.mean()), float(dn_h.mean())
        k = min(int(np.clip(round(n_h * 0.25), 30, 80)), n_h)
        dist = np.abs(sc_h - sc[i])
        if istates is not None:
            dist = dist + np.where(istates[s0:i] == istates[i], 0.0, IHSG_KNN_PENALTY)
        idx = np.argsort(dist, kind="stable")[:k]
        m = PRIOR_WEIGHT
        pu = float((up_h[idx].sum() + m * bu) / (k + m))
        pf = float((fl_h[idx].sum() + m * bf) / (k + m))
        pd_ = float((dn_h[idx].sum() + m * bd) / (k + m))

        pu_i, pd_i = int(round(pu * 100)), int(round(pd_ * 100))
        bu_i, bd_i = round(bu * 100), round(bd * 100)
        if pu_i - bu_i >= 3 and pu_i >= pd_i:
            direction = "UP"
        elif pd_i - bd_i >= 3 and pd_i >= pu_i:
            direction = "DOWN"
        else:
            direction = "NEUTRAL"

        rs0 = max(WARMUP_BARS, i - RANGE_QUANTILE_WIN)
        q_hi = float(np.quantile(up_exc[rs0:i], 0.75))
        q_lo = float(np.quantile(dn_exc[rs0:i], 0.25))
        c0 = float(c_arr[i])
        pmax = round_to_tick(c0 * (1 + max(q_hi, 0)), "up", is_index)
        pmin = round_to_tick(c0 * (1 + min(q_lo, 0)), "down", is_index)
        pv = (h_arr[i] + l_arr[i] + c0) / 3.0
        r1 = round_to_tick(2 * pv - l_arr[i], "nearest", is_index)
        s1 = round_to_tick(2 * pv - h_arr[i], "nearest", is_index)

        ret = float(ret_arr[i])
        rows.append({
            "date": str(pd.Timestamp(dates_arr[i]).date()),
            "pu": pu, "pf": pf, "pd": pd_,
            "bu": bu, "bf": bf, "bd": bd,
            "direction": direction,
            "up": ret > 0, "flat": ret == 0, "down": ret < 0, "ret": ret,
            "in_range": float(h_arr[i + 1]) <= pmax and float(l_arr[i + 1]) >= pmin,
            "r1_hit": float(h_arr[i + 1]) >= r1, "s1_hit": float(l_arr[i + 1]) <= s1,
        })
    r = pd.DataFrame(rows)
    if r.empty:
        return {"available": False, "reason": "Tidak ada titik evaluasi."}

    yu, yf_, yd = r["up"].astype(float), r["flat"].astype(float), r["down"].astype(float)
    brier_model = float(((r["pu"] - yu) ** 2 + (r["pf"] - yf_) ** 2 + (r["pd"] - yd) ** 2).mean())
    brier_base = float(((r["bu"] - yu) ** 2 + (r["bf"] - yf_) ** 2 + (r["bd"] - yd) ** 2).mean())
    bss = 1 - brier_model / brier_base if brier_base > 0 else 0.0

    up_calls = r[r["direction"] == "UP"]
    dn_calls = r[r["direction"] == "DOWN"]

    r["bucket"] = pd.cut(r["pu"] * 100, [0, 30, 40, 50, 60, 100], labels=["<30%", "30-40%", "40-50%", "50-60%", ">60%"])
    cal = (r.groupby("bucket", observed=True)
            .agg(n=("up", "size"), prediksi=("pu", "mean"), realisasi=("up", "mean"))
            .reset_index())
    cal["prediksi"] = (cal["prediksi"] * 100).round(1)
    cal["realisasi"] = (cal["realisasi"] * 100).round(1)

    if bss > 0.005:
        verdict = "✅ Model lebih baik dari tebakan base rate — angka % terkalibrasi & layak dipakai sebagai acuan."
    elif bss >= -0.005:
        verdict = "🟡 Model setara base rate (pergerakan harian saham ini sangat acak) — utamakan level Pivot/S1/R1."
    else:
        verdict = "🔴 Model sedikit di bawah base rate pada periode ini — abaikan bias arah, fokus pada level harga & manajemen risiko."

    return {
        "available": True,
        "n": int(len(r)),
        "period": f"{r['date'].iloc[0]} s/d {r['date'].iloc[-1]}",
        "base_up_rate": round(float(yu.mean()) * 100, 1),
        "base_down_rate": round(float(yd.mean()) * 100, 1),
        "base_flat_rate": round(float(yf_.mean()) * 100, 1),
        "up_calls": int(len(up_calls)),
        "up_hit": round(float(up_calls["up"].mean()) * 100, 1) if len(up_calls) else None,
        "up_avg_ret": round(float(up_calls["ret"].mean()) * 100, 2) if len(up_calls) else None,
        "down_calls": int(len(dn_calls)),
        "down_hit": round(float(dn_calls["down"].mean()) * 100, 1) if len(dn_calls) else None,
        "down_avg_ret": round(float(dn_calls["ret"].mean()) * 100, 2) if len(dn_calls) else None,
        "brier_model": round(brier_model, 4),
        "brier_base": round(brier_base, 4),
        "brier_skill": round(bss * 100, 1),
        "range_coverage": round(float(r["in_range"].mean()) * 100, 1),
        "r1_touch": round(float(r["r1_hit"].mean()) * 100, 1),
        "s1_touch": round(float(r["s1_hit"].mean()) * 100, 1),
        "calibration": cal.to_dict("records"),
        "verdict": verdict,
    }


def get_watchlist_forecast_radar(watchlist: list) -> list:
    """Leaderboard proyeksi esok hari seluruh watchlist, urut dari keunggulan naik terbesar."""
    from data.fetcher import get_price_df_from_db
    from analysis.scalping import generate_scalping_signals
    from analysis.technical import get_smart_money_flow

    try:
        from analysis.ihsg import get_ihsg_history
        ihsg_df = get_ihsg_history()
    except Exception:
        ihsg_df = None

    results = []
    for item in watchlist:
        ticker = item.get("ticker", "")
        if not ticker:
            continue
        df = get_price_df_from_db(ticker, limit=600)
        if df.empty or len(df) < 25:
            continue
        fc = calculate_next_day_forecast(df, ticker=ticker, ihsg_df=ihsg_df, include_fundamental=False)
        if not fc:
            continue
        sc = generate_scalping_signals(df)
        setups = sc.get("setups", [])
        setup_names = ", ".join([s["name"].split("(")[0].strip() for s in setups]) if setups else "Tidak ada"
        smf = get_smart_money_flow(df)
        curr = fc["current_price"]
        pivot = fc["pivot"]
        results.append({
            "ticker": ticker,
            "name": item.get("name", ""),
            "sector": item.get("sector", ""),
            "price": curr,
            "prob_up": fc["prob_up"],
            "prob_flat": fc["prob_flat"],
            "prob_down": fc["prob_down"],
            "edge_up": fc["edge_up"],
            "bias_label": fc["bias_label"],
            "bias_color": fc["bias_color"],
            "bias_emoji": fc["bias_emoji"],
            "confidence": fc["confidence"],
            "pivot": pivot,
            "dist_pivot": round((curr - pivot) / max(pivot, 1) * 100, 1),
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
            "data_status": fc.get("data_status", {}),
        })
    results.sort(key=lambda x: (x["edge_up"], x["prob_up"]), reverse=True)
    return results
