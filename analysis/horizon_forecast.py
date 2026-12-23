"""analysis/horizon_forecast.py — Proyeksi 1 Minggu (T+5) & 1 Bulan (T+20) + Radar Bottoming/Rebound

Menggabungkan 5 Pilar Standar Kuantitatif (100% Data Gratis):
1. Historis 5 Tahun Emiten / IHSG (~1.200 hari bursa) untuk mencari pola jenuh jual / tren serupa (kNN + Bayesian Shrinkage).
2. Multi-Horizon Calibration: Probabilitas Naik T+5 (1 Minggu) & T+20 (1 Bulan), Rentang P20–P50–P80 (fraksi BEI),
   serta Risiko Penurunan Maksimal (Median Max Drawdown) sebelum rebound.
3. Radar Bottoming / Rebound Readiness Checklist (termasuk William O'Neil Follow-Through Day untuk IHSG
   dan OBV/CMF Bullish Divergence untuk emiten).
4. Seasonality Bulanan 5 Tahun (kebiasaan historis tiap bulan kalender).
5. Walk-Forward Backtest Jujur (tanpa bocoran data masa depan) dengan Brier Skill Score & Hit Rate.
"""

import time
from typing import Dict, Any, Optional, List

import numpy as np
import pandas as pd
import yfinance as yf
from ta.momentum import RSIIndicator
from ta.trend import SMAIndicator, MACD
from ta.volatility import AverageTrueRange
from ta.volume import ChaikinMoneyFlowIndicator, OnBalanceVolumeIndicator

from config import YF_SUFFIX
from analysis.forecast import clean_price_df, round_to_tick

_LONG_HIST_CACHE: Dict[str, Any] = {}
_LONG_HIST_TTL = 900  # 15 menit

WARMUP = 60
PRIOR_WEIGHT = 50
FEATURE_COLS = ["z_ma20", "dist_ma50", "rsi14", "rsi_slow", "ret20", "cmf20"]
BULAN_ID = {
    1: "Januari", 2: "Februari", 3: "Maret", 4: "April",
    5: "Mei", 6: "Juni", 7: "Juli", 8: "Agustus",
    9: "September", 10: "Oktober", 11: "November", 12: "Desember",
}


def fetch_long_history(ticker: str, is_index: bool = False, period: str = "5y") -> pd.DataFrame:
    """Unduh riwayat 5 tahun (~1.200 hari bursa) untuk kalibrasi 1 minggu & 1 bulan, fallback ke DB lokal."""
    clean_t = "^JKSE" if is_index else ticker.upper().replace(".JK", "").strip()
    yf_sym = "^JKSE" if is_index else f"{clean_t}{YF_SUFFIX}"
    now = time.time()

    cached = _LONG_HIST_CACHE.get(yf_sym)
    if cached and (now - cached["ts"] < _LONG_HIST_TTL) and not cached["df"].empty:
        return cached["df"]

    df_out = pd.DataFrame()
    try:
        raw = yf.download(yf_sym, period=period, interval="1d", progress=False, auto_adjust=True)
        if not raw.empty:
            if isinstance(raw.columns, pd.MultiIndex):
                raw.columns = raw.columns.get_level_values(0)
            df = raw.reset_index().copy()
            df.columns = [str(c).lower() for c in df.columns]
            rmap = {}
            for col in df.columns:
                if "date" in col: rmap[col] = "date"
                elif "open" in col: rmap[col] = "open"
                elif "high" in col: rmap[col] = "high"
                elif "low" in col: rmap[col] = "low"
                elif "close" in col: rmap[col] = "close"
                elif "vol" in col: rmap[col] = "volume"
            df.rename(columns=rmap, inplace=True)
            req = ["date", "open", "high", "low", "close", "volume"]
            if all(r in df.columns for r in req):
                df_out = clean_price_df(df[req])
    except Exception as e:
        print(f"[Horizon] Error fetching 5y history for {yf_sym}: {e}")

    if df_out.empty:
        try:
            if is_index:
                from analysis.ihsg import _load_ihsg_from_db
                df_out = clean_price_df(_load_ihsg_from_db(limit=1500))
            else:
                from data.fetcher import get_price_df_from_db
                df_out = clean_price_df(get_price_df_from_db(clean_t, limit=1500))
        except Exception:
            pass

    if not df_out.empty:
        _LONG_HIST_CACHE[yf_sym] = {"ts": now, "df": df_out}
    return df_out


def compute_horizon_features(d: pd.DataFrame) -> pd.DataFrame:
    """Bangun fitur teknikal kausal per bar (hanya memakai data s/d hari t, tanpa look-ahead)."""
    c, h, l, v = d["close"], d["high"], d["low"], d["volume"]
    ma20 = SMAIndicator(c, window=20).sma_indicator()
    ma50 = SMAIndicator(c, window=50).sma_indicator()
    atr14 = AverageTrueRange(h, l, c, window=14).average_true_range().replace(0, np.nan)
    rsi14 = RSIIndicator(c, window=14).rsi()
    rsi_slow = RSIIndicator(c, window=35).rsi()  # Proksi RSI mingguan tanpa bocoran akhir minggu
    ret20 = (c / c.shift(20) - 1.0) * 100.0
    cmf20 = ChaikinMoneyFlowIndicator(h, l, c, v, window=20).chaikin_money_flow().fillna(0.0)
    macd_hist = MACD(c, window_fast=12, window_slow=26, window_sign=9).macd_diff().fillna(0.0)
    obv = OnBalanceVolumeIndicator(c, v).on_balance_volume().fillna(0.0)

    f = pd.DataFrame(index=d.index)
    f["z_ma20"] = ((c - ma20) / atr14).clip(-4.0, 4.0).fillna(0.0)
    f["dist_ma50"] = ((c / ma50 - 1.0) * 100.0).clip(-30.0, 30.0).fillna(0.0)
    f["rsi14"] = rsi14.fillna(50.0)
    f["rsi_slow"] = rsi_slow.fillna(50.0)
    f["ret20"] = ret20.clip(-40.0, 40.0).fillna(0.0)
    f["cmf20"] = cmf20.clip(-1.0, 1.0)
    f["macd_hist"] = macd_hist
    f["obv"] = obv
    f["ma20"] = ma20
    f["ma50"] = ma50
    return f


def _forward_arrays(d: pd.DataFrame, horizon: int):
    """Hitung return H hari ke depan dan drawdown terburuk di dalam jendela H hari."""
    c = d["close"].values
    l = d["low"].values
    n = len(c)
    fwd_ret = np.full(n, np.nan)
    fwd_dd = np.full(n, np.nan)
    for i in range(n - horizon):
        if c[i] > 0:
            fwd_ret[i] = c[i + horizon] / c[i] - 1.0
            fwd_dd[i] = np.min(l[i + 1 : i + horizon + 1]) / c[i] - 1.0
    return fwd_ret, fwd_dd


def _predict_at_index(
    feat_mat: np.ndarray,
    fwd_ret: np.ndarray,
    fwd_dd: np.ndarray,
    cur_idx: int,
    horizon: int,
) -> Optional[Dict[str, float]]:
    """Prediksi kNN terkalibrasi secara ketat hanya menggunakan pool historis yang sudah selesai (i <= cur_idx - H)."""
    pool_end = cur_idx - horizon + 1
    if pool_end <= WARMUP + 30:
        return None

    X_pool = feat_mat[WARMUP:pool_end]
    y_ret = fwd_ret[WARMUP:pool_end]
    y_dd = fwd_dd[WARMUP:pool_end]
    valid = np.isfinite(y_ret) & np.all(np.isfinite(X_pool), axis=1)
    X_pool, y_ret, y_dd = X_pool[valid], y_ret[valid], y_dd[valid]
    n_pool = len(y_ret)
    if n_pool < 40:
        return None

    mu = X_pool.mean(axis=0)
    sd = X_pool.std(axis=0)
    sd = np.where(sd < 1e-6, 1.0, sd)
    Z_pool = (X_pool - mu) / sd
    z_cur = (feat_mat[cur_idx] - mu) / sd

    dists = np.linalg.norm(Z_pool - z_cur, axis=1)
    k = min(int(np.clip(round(n_pool * 0.22), 50, 120)), n_pool)
    idx = np.argsort(dists, kind="stable")[:k]

    nb_ret = y_ret[idx]
    nb_dd = y_dd[idx]

    strong_thr = 0.03 if horizon <= 5 else 0.05
    base_up = float((y_ret > 0).mean())
    base_strong = float((y_ret >= strong_thr).mean())
    base_med = float(np.median(y_ret))

    m = PRIOR_WEIGHT
    p_up = float(((nb_ret > 0).sum() + m * base_up) / (k + m))
    p_strong = float(((nb_ret >= strong_thr).sum() + m * base_strong) / (k + m))
    exp_ret = float((k * np.median(nb_ret) + m * base_med) / (k + m))

    # Quantile rentang harga P15–P85 (target cakupan ~65–70%)
    w_nb = k / (k + m)
    q20 = w_nb * float(np.quantile(nb_ret, 0.15)) + (1 - w_nb) * float(np.quantile(y_ret, 0.15))
    q50 = exp_ret
    q80 = w_nb * float(np.quantile(nb_ret, 0.85)) + (1 - w_nb) * float(np.quantile(y_ret, 0.85))
    med_dd = w_nb * float(np.median(nb_dd)) + (1 - w_nb) * float(np.median(y_dd))

    return {
        "p_up": p_up,
        "p_strong": p_strong,
        "base_up": base_up,
        "exp_ret": exp_ret,
        "q20": q20,
        "q50": q50,
        "q80": q80,
        "med_dd": med_dd,
        "n_pool": n_pool,
        "k": k,
        "strong_thr": strong_thr,
    }


def compute_monthly_seasonality(d: pd.DataFrame) -> Dict[str, Any]:
    """Hitung pola musiman bulanan historis (win rate & median return per bulan kalender)."""
    if d.empty or "date" not in d.columns or len(d) < 120:
        return {"available": False, "months": []}

    s = d.set_index("date")["close"].resample("ME").last().dropna()
    mret = s.pct_change().dropna() * 100.0
    if len(mret) < 12:
        return {"available": False, "months": []}

    cur_month = int(pd.Timestamp(d["date"].iloc[-1]).month)
    next_month = 1 if cur_month == 12 else cur_month + 1

    months = []
    cur_info = {}
    next_info = {}
    for m in range(1, 13):
        vals = mret[mret.index.month == m]
        if len(vals) == 0:
            continue
        item = {
            "month": m,
            "name": BULAN_ID[m],
            "n_years": int(len(vals)),
            "win_rate": round(float((vals > 0).mean()) * 100.0, 1),
            "median_ret": round(float(np.median(vals)), 2),
        }
        months.append(item)
        if m == cur_month:
            cur_info = item
        if m == next_month:
            next_info = item

    return {
        "available": True,
        "current_month": cur_info,
        "next_month": next_info,
        "months": months,
    }


def detect_follow_through_day(d: pd.DataFrame, lookback_days: int = 5) -> Dict[str, Any]:
    """Deteksi William O'Neil Follow-Through Day (FTD) pada indeks dalam 5 sesi terakhir.
    Kriteria: setelah mencetak swing low 20 hari, di hari ke-4 s/d ke-10 terjadi lonjakan >= +1.2%
    dengan volume lebih besar dari hari sebelumnya.
    """
    if len(d) < 30:
        return {"detected": False, "detail": "Data belum cukup."}
    c = d["close"].values
    l = d["low"].values
    v = d["volume"].values
    dates = d["date"].values

    recent_start = max(25, len(d) - lookback_days)
    for idx in range(len(d) - 1, recent_start - 1, -1):
        pct_chg = (c[idx] / c[idx - 1] - 1.0) * 100.0 if c[idx - 1] > 0 else 0.0
        vol_higher = (v[idx] > v[idx - 1]) if (v[idx] > 0 and v[idx - 1] > 0) else True
        if pct_chg >= 1.2 and vol_higher:
            # Cek apakah ada 20-day low 4 s/d 12 hari sebelumnya
            win_low = l[max(0, idx - 25) : idx - 2]
            if len(win_low) >= 5:
                low_rel = int(np.argmin(win_low))
                low_idx = max(0, idx - 25) + low_rel
                days_since_low = idx - low_idx
                if 3 <= days_since_low <= 12 and l[idx] > l[low_idx]:
                    return {
                        "detected": True,
                        "date": str(pd.Timestamp(dates[idx]).date()),
                        "gain_pct": round(pct_chg, 2),
                        "detail": f"FTD terdeteksi {str(pd.Timestamp(dates[idx]).date())} (+{pct_chg:.2f}% dengan volume naik, hari ke-{days_since_low} pasca-low).",
                    }
    return {"detected": False, "detail": "Belum muncul Follow-Through Day (lonjakan konfirmasi ≥ +1,2% dengan volume naik)."}


def compute_bottoming_checklist(
    d: pd.DataFrame,
    f: pd.DataFrame,
    is_index: bool,
    macro: Optional[Dict[str, Any]] = None,
    sector: str = "",
    fundamental_grade: str = "C",
) -> Dict[str, Any]:
    """Evaluasi 5 syarat kesiapan pembalikan arah / bottoming saat pasar merah."""
    last_f = f.iloc[-1]
    prev_f = f.iloc[-2] if len(f) > 1 else last_f
    c_now = float(d["close"].iloc[-1])
    h_now = float(d["high"].iloc[-1])
    l_now = float(d["low"].iloc[-1])
    pos = (c_now - l_now) / (h_now - l_now) if (h_now - l_now) > 0 else 0.5

    rsi_now = float(last_f["rsi14"])
    rsi_prev = float(prev_f["rsi14"])
    rsi_slow = float(last_f["rsi_slow"])
    macd_now = float(last_f["macd_hist"])
    macd_prev = float(prev_f["macd_hist"])
    cmf_now = float(last_f["cmf20"])
    ma20_now = float(last_f["ma20"]) if pd.notna(last_f["ma20"]) else c_now

    # Bullish divergence 15 hari (harga turun, OBV naik)
    rec_c = d["close"].tail(15)
    rec_obv = f["obv"].tail(15)
    p_chg15 = (rec_c.iloc[-1] / rec_c.iloc[0] - 1.0) if len(rec_c) >= 10 and rec_c.iloc[0] > 0 else 0.0
    obv_up15 = (rec_obv.iloc[-1] > rec_obv.iloc[0]) if len(rec_obv) >= 10 else False
    bull_div = bool(p_chg15 < -0.015 and obv_up15)

    items = []
    if is_index:
        ftd = detect_follow_through_day(d)
        reclaimed_ma20 = c_now >= ma20_now
        items.append({
            "name": "Konfirmasi Belanja Institusi (FTD / Reclaim MA20)",
            "passed": bool(ftd["detected"] or reclaimed_ma20),
            "detail": ftd["detail"] if ftd["detected"] else ("IHSG kembali di atas MA20." if reclaimed_ma20 else ftd["detail"]),
        })
        oversold_turn = (rsi_now < 42 and rsi_now >= rsi_prev) or (rsi_slow < 45)
        items.append({
            "name": "Zona Jenuh Jual & Mulai Berbalik (RSI)",
            "passed": bool(oversold_turn),
            "detail": f"RSI harian {rsi_now:.1f} (sebelumnya {rsi_prev:.1f}), RSI lambat {rsi_slow:.1f}.",
        })
        mom_turn = (macd_now > macd_prev) or bull_div
        items.append({
            "name": "Tekanan Jual Mereda (MACD Membaik / Divergensi)",
            "passed": bool(mom_turn),
            "detail": "Histogram MACD mulai membaik ke atas." if macd_now > macd_prev else "Histogram MACD masih menekan ke bawah.",
        })
        macro_ok = bool(macro and macro.get("available") and macro.get("stress_score", 50) < 55)
        items.append({
            "name": "Tekanan Makro Global Mereda (USD/IDR & VIX)",
            "passed": macro_ok,
            "detail": f"Skor stres global {macro.get('stress_score', '-')}/100 ({macro.get('regime_title', '-')})." if (macro and macro.get("available")) else "Data makro global tidak tersedia.",
        })
        low20 = float(d["low"].tail(20).min())
        hold_floor = (c_now > low20 * 1.005) and (pos >= 0.55)
        items.append({
            "name": "Mampu Bertahan di Atas Lantai 20 Hari",
            "passed": bool(hold_floor),
            "detail": f"Penutupan {((c_now/low20)-1)*100:+.1f}% di atas low 20H, posisi candle {pos*100:.0f}%.",
        })
    else:
        oversold_zone = (rsi_now <= 42) or (float(last_f["z_ma20"]) <= -1.0)
        items.append({
            "name": "Masuk Zona Diskon / Jenuh Jual (RSI / Z-MA20)",
            "passed": bool(oversold_zone),
            "detail": f"RSI {rsi_now:.1f}, jarak ke MA20 = {float(last_f['z_ma20']):+.1f} ATR.",
        })
        mom_turn = (macd_now > macd_prev) or (rsi_now > rsi_prev and rsi_now < 55)
        items.append({
            "name": "Momentum Mulai Berbalik (MACD / RSI Naik)",
            "passed": bool(mom_turn),
            "detail": f"MACD {'menguat' if macd_now > macd_prev else 'melemah'}, RSI {rsi_prev:.1f} → {rsi_now:.1f}.",
        })
        sm_ok = (cmf_now >= 0.0) or bull_div
        items.append({
            "name": "Arus Smart Money Menampung (CMF ≥ 0 / OBV Divergensi)",
            "passed": bool(sm_ok),
            "detail": "🔥 Bullish Divergence: harga turun tapi OBV naik!" if bull_div else f"CMF 20H = {cmf_now:+.3f} ({'inflow' if cmf_now >= 0 else 'outflow'}).",
        })
        fund_ok = fundamental_grade in ("A", "B")
        items.append({
            "name": "Fundamental Kuat untuk Rebound (Grade A / B)",
            "passed": bool(fund_ok),
            "detail": f"Rating saat ini: Grade {fundamental_grade} ({'layak hold 1 minggu–1 bulan' if fund_ok else 'spekulatif, wajib disiplin SL'}).",
        })
        from analysis.global_macro import get_sector_macro_impact
        sec_imp = get_sector_macro_impact(sector, macro or {})
        items.append({
            "name": "Dukungan Makro Global Sektor",
            "passed": sec_imp["status"] != "HEADWIND",
            "detail": f"{sec_imp['emoji']} {sec_imp['label']} — {sec_imp['reason']}",
        })

    passed_cnt = sum(1 for it in items if it["passed"])
    if passed_cnt >= 4:
        stage, color = "🟢 SIAP REBOUND / BOTTOMING TERKONFIRMASI", "#22c55e"
        advice = "Mayoritas syarat pembalikan arah sudah terpenuhi. Boleh mulai cicil bertahap dengan SL di bawah lantai terakhir."
    elif passed_cnt >= 2:
        stage, color = "🟡 FASE PEMBENTUKAN LANTAI (WAIT & WATCH)", "#eab308"
        advice = "Mulai muncul tanda stabilisasi, tapi belum terkonfirmasi penuh. Tunggu konfirmasi volume/momentum sebelum masuk penuh."
    else:
        stage, color = "🔴 MASIH FASE TURUN (JANGAN TANGKAP PISAU JATUH)", "#ef4444"
        advice = "Tekanan jual masih dominan. Tahan dulu pembelian agresif sampai minimal 3–4 syarat di bawah terpenuhi."

    return {
        "score": passed_cnt,
        "max_score": len(items),
        "stage": stage,
        "color": color,
        "advice": advice,
        "items": items,
    }


def calculate_multi_horizon_forecast(
    ticker: str,
    is_index: bool = False,
    macro: Optional[Dict[str, Any]] = None,
    sector: str = "",
    fundamental_grade: str = "C",
    df_override: Optional[pd.DataFrame] = None,
) -> Dict[str, Any]:
    """Hitung proyeksi terkalibrasi 1 Minggu (T+5) & 1 Bulan (T+20) + Bottoming Radar + Seasonality."""
    d = clean_price_df(df_override) if (df_override is not None and not df_override.empty) else fetch_long_history(ticker, is_index=is_index)
    if d.empty or len(d) < 120:
        return {"available": False, "reason": f"Butuh minimal 120 hari bursa untuk proyeksi 1 minggu & 1 bulan (tersedia {len(d)})."}

    f = compute_horizon_features(d)
    feat_mat = f[FEATURE_COLS].values
    cur_idx = len(d) - 1
    curr_p = float(d["close"].iloc[-1])
    as_of = str(pd.Timestamp(d["date"].iloc[-1]).date())

    horizons_out = {}
    for key, h_days, label in [("1w", 5, "1 Minggu (5 Hari Bursa)"), ("1m", 20, "1 Bulan (20 Hari Bursa)")]:
        fwd_ret, fwd_dd = _forward_arrays(d, h_days)
        pred = _predict_at_index(feat_mat, fwd_ret, fwd_dd, cur_idx, h_days)
        if not pred:
            horizons_out[key] = {"available": False, "label": label}
            continue

        p_up = int(round(pred["p_up"] * 100))
        base_up = int(round(pred["base_up"] * 100))
        edge = p_up - base_up
        p_strong = int(round(pred["p_strong"] * 100))
        exp_ret = round(pred["exp_ret"] * 100.0, 2)
        med_dd = round(pred["med_dd"] * 100.0, 2)

        p_low = round_to_tick(curr_p * (1.0 + pred["q20"]), "down", is_index=is_index)
        p_mid = round_to_tick(curr_p * (1.0 + pred["q50"]), "nearest", is_index=is_index)
        p_high = round_to_tick(curr_p * (1.0 + pred["q80"]), "up", is_index=is_index)

        if edge >= 5 and p_up >= 52:
            bias, bcol = "📈 PELUANG REBOUND / NAIK", "#22c55e"
        elif edge <= -5 and p_up <= 48:
            bias, bcol = "📉 RISIKO LANJUT TERTEKAN", "#ef4444"
        else:
            bias, bcol = "⚖️ NETRAL / SIDEWAYS", "#eab308"

        horizons_out[key] = {
            "available": True,
            "horizon_days": h_days,
            "label": label,
            "prob_up": p_up,
            "prob_down": 100 - p_up,
            "base_up": base_up,
            "edge_up": edge,
            "prob_strong_up": p_strong,
            "strong_thr_pct": int(round(pred["strong_thr"] * 100)),
            "expected_ret_pct": exp_ret,
            "median_max_dd_pct": med_dd,
            "price_low": p_low,
            "price_mid": p_mid,
            "price_high": p_high,
            "low_pct": round((p_low / curr_p - 1.0) * 100.0, 1),
            "high_pct": round((p_high / curr_p - 1.0) * 100.0, 1),
            "bias": bias,
            "bias_color": bcol,
            "n_similar": pred["k"],
            "n_pool": pred["n_pool"],
        }

    bottoming = compute_bottoming_checklist(
        d, f, is_index=is_index, macro=macro, sector=sector, fundamental_grade=fundamental_grade
    )
    seasonality = compute_monthly_seasonality(d)

    return {
        "available": True,
        "ticker": "^JKSE" if is_index else ticker.upper(),
        "current_price": curr_p,
        "as_of_date": as_of,
        "history_bars": len(d),
        "history_start": str(pd.Timestamp(d["date"].iloc[0]).date()),
        "horizons": horizons_out,
        "bottoming": bottoming,
        "seasonality": seasonality,
    }


def evaluate_horizon_accuracy(
    ticker: str,
    horizon: int = 20,
    is_index: bool = False,
    df_override: Optional[pd.DataFrame] = None,
) -> Dict[str, Any]:
    """Walk-forward backtest jujur (tanpa look-ahead bias) untuk horizon 1 Minggu (5H) atau 1 Bulan (20H)."""
    d = clean_price_df(df_override) if (df_override is not None and not df_override.empty) else fetch_long_history(ticker, is_index=is_index)
    if d.empty or len(d) < 250:
        return {"available": False, "reason": f"Butuh minimal 250 hari bursa untuk uji walk-forward (tersedia {len(d)})."}

    f = compute_horizon_features(d)
    feat_mat = f[FEATURE_COLS].values
    fwd_ret, fwd_dd = _forward_arrays(d, horizon)
    step = 5 if horizon <= 5 else 10
    start_idx = max(200, len(d) - 600)
    end_idx = len(d) - horizon

    rows = []
    for i in range(start_idx, end_idx, step):
        pred = _predict_at_index(feat_mat, fwd_ret, fwd_dd, i, horizon)
        if not pred or not np.isfinite(fwd_ret[i]):
            continue
        actual = float(fwd_ret[i])
        rows.append({
            "pu": pred["p_up"],
            "bu": pred["base_up"],
            "edge": (pred["p_up"] - pred["base_up"]) * 100.0,
            "actual_up": 1.0 if actual > 0 else 0.0,
            "ret": actual,
            "in_range": pred["q20"] <= actual <= pred["q80"],
        })

    if len(rows) < 15:
        return {"available": False, "reason": "Titik uji walk-forward terlalu sedikit."}

    r = pd.DataFrame(rows)
    brier_m = float(((r["pu"] - r["actual_up"]) ** 2).mean())
    brier_b = float(((r["bu"] - r["actual_up"]) ** 2).mean())
    bss = (1.0 - brier_m / brier_b) * 100.0 if brier_b > 0 else 0.0

    bull = r[(r["edge"] >= 4.0) & (r["pu"] >= 0.50)]
    bear = r[(r["edge"] <= -4.0) & (r["pu"] <= 0.50)]

    if bss > 1.0:
        verdict = "✅ Teruji lebih baik dari tebakan base rate — layak dijadikan acuan timing."
    elif bss >= -1.0:
        verdict = "🟡 Setara base rate — gunakan sebagai referensi rentang harga & drawdown, padukan dengan Bottoming Checklist."
    else:
        verdict = "🔴 Belum mengalahkan base rate di saham ini — utamakan Bottoming Checklist & fundamental."

    return {
        "available": True,
        "horizon": horizon,
        "n_tests": int(len(r)),
        "base_up": round(float(r["actual_up"].mean()) * 100.0, 1),
        "brier_model": round(brier_m, 4),
        "brier_base": round(brier_b, 4),
        "brier_skill": round(bss, 1),
        "bull_calls": int(len(bull)),
        "bull_hit": round(float(bull["actual_up"].mean()) * 100.0, 1) if len(bull) else None,
        "bull_avg_ret": round(float(bull["ret"].mean()) * 100.0, 2) if len(bull) else None,
        "bear_calls": int(len(bear)),
        "bear_avg_ret": round(float(bear["ret"].mean()) * 100.0, 2) if len(bear) else None,
        "range_coverage": round(float(r["in_range"].mean()) * 100.0, 1),
        "verdict": verdict,
    }
