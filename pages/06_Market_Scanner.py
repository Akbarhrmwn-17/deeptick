"""pages/05_Market_Scanner.py — Quant Market Scanner & Trending Saham BEI

Fitur Kuantitatif:
1. Memindai 80+ saham likuid & aktif di Bursa Efek Indonesia (BEI) dalam 3-5 detik via batch processing.
2. 5 Tab Terstruktur & Terpisah agar tidak membingungkan:
   - 📜 Histori & Validasi Kemarin: Audit bukti akurasi sinyal kemarin terhadap pasar hari ini (Win/Loss/Cuan)
   - ⚡ Top Scalping Hari Ini: Setup fast momentum & execution plan intraday
   - 🔥 Trending & Volume Surge: Saham dengan lonjakan likuiditas & akumulasi
   - 🌊 Top Swing Trading: Setup Stage 2 Uptrend & Pullback MA20 (RR min 1:2)
   - 🔮 Proyeksi Esok Hari (T+1): Model probabilitas arah harga sesi besok
3. Filter berdasarkan Kategori Emiten (Semua, LQ45/IDX30, Scalping Friendly, dsb.)
4. 1-Click Action: Tambahkan ke Watchlist
"""

import time
import pandas as pd
import streamlit as st
import plotly.graph_objects as go
import importlib

import data.idx_universe
import data.scanner
import data.fundamental
import analysis.scalping
import analysis.forecast
import analysis.technical
try:
    importlib.reload(data.idx_universe)
    importlib.reload(data.scanner)
    importlib.reload(data.fundamental)
    importlib.reload(analysis.scalping)
    importlib.reload(analysis.forecast)
    importlib.reload(analysis.technical)
except Exception:
    pass

from data.idx_universe import IDX_UNIVERSE, get_all_universe_tickers, get_universe_by_category
from data.scanner import fetch_universe_ohlcv_batch, run_full_market_scan, run_historical_validation
from analysis.ihsg import analyze_ihsg_regime, get_ihsg_history
from analysis.calculator import calculate_trade_position
from database.models import get_watchlist, add_to_watchlist

st.set_page_config(page_title="Market Scanner — Saham BEI", page_icon="🔎", layout="wide")


st.markdown("""
<style>
.badge-bull {
    background-color: rgba(34, 197, 94, 0.15);
    color: #22c55e;
    padding: 3px 8px;
    border-radius: 6px;
    font-weight: 600;
    font-size: 0.85rem;
    border: 1px solid rgba(34, 197, 94, 0.3);
}
.badge-loss {
    background-color: rgba(239, 68, 68, 0.15);
    color: #ef4444;
    padding: 3px 8px;
    border-radius: 6px;
    font-weight: 600;
    font-size: 0.85rem;
    border: 1px solid rgba(239, 68, 68, 0.3);
}
.badge-neutral {
    background-color: rgba(148, 163, 184, 0.15);
    color: #94a3b8;
    padding: 3px 8px;
    border-radius: 6px;
    font-weight: 600;
    font-size: 0.85rem;
    border: 1px solid rgba(148, 163, 184, 0.3);
}
.badge-info {
    background-color: rgba(59, 130, 246, 0.15);
    color: #3b82f6;
    padding: 3px 8px;
    border-radius: 6px;
    font-weight: 600;
    font-size: 0.85rem;
    border: 1px solid rgba(59, 130, 246, 0.3);
}
.badge-warn {
    background-color: rgba(234, 179, 8, 0.15);
    color: #eab308;
    padding: 3px 8px;
    border-radius: 6px;
    font-weight: 600;
    font-size: 0.85rem;
    border: 1px solid rgba(234, 179, 8, 0.3);
}
.badge-chase {
    background-color: rgba(168, 85, 247, 0.15);
    color: #a855f7;
    padding: 3px 8px;
    border-radius: 6px;
    font-weight: 600;
    font-size: 0.85rem;
    border: 1px solid rgba(168, 85, 247, 0.3);
}
</style>
""", unsafe_allow_html=True)

st.title("🔎 Market Scanner & Analisis Saham BEI")
st.caption("Terminal Kuantitatif Otomatis Bursa Efek Indonesia — Pisahkan dengan jelas antara Rekam Jejak Kemarin, Setup Hari Ini, dan Peluang Esok Hari.")


# ── CACHED DATA FETCHING ───────────────────────────────────────
@st.cache_data(ttl=600, show_spinner=False)
def get_cached_scanner_data():
    tickers = get_all_universe_tickers()
    ihsg_df = get_ihsg_history()
    dfs = fetch_universe_ohlcv_batch(tickers, period="1y")
    results = run_full_market_scan(dfs, ihsg_df=ihsg_df)
    validation = run_historical_validation(dfs, ihsg_df=ihsg_df)
    return dfs, results, validation, time.time()


def fmt_adtv(val: float) -> str:
    if not val or val <= 0:
        return "—"
    if val >= 1e12:
        return f"Rp {val/1e12:.2f} T/hari"
    if val >= 1e9:
        return f"Rp {val/1e9:.1f} M/hari"
    return f"Rp {val/1e6:.0f} Jt/hari"


def rs_badge_html(rs: int) -> str:
    if rs >= 80:
        return f"<span class='badge-bull'>🏆 RS {rs}/99</span>"
    if rs >= 60:
        return f"<span class='badge-info'>💪 RS {rs}/99</span>"
    return f"<span class='badge-neutral'>RS {rs}/99</span>"


# ── SIDEBAR CONTROLS ──────────────────────────────────────────
with st.sidebar:
    st.header("⚙️ Pengaturan Scanner")
    
    cat_filter = st.selectbox(
        "Kategori Universe BEI:",
        options=["ALL (Semua ~80 Saham)", "LQ45 / IDX30 (Blue Chip Likuid)", "SCALP_FRIENDLY (Volatilitas Tinggi)", "SWING (Uptrend Mantap)"],
        index=0,
    )
    cat_key = "ALL"
    if "LQ45" in cat_filter:
        cat_key = "LQ45"
    elif "SCALP_FRIENDLY" in cat_filter:
        cat_key = "SCALP_FRIENDLY"
    elif "SWING" in cat_filter:
        cat_key = "SWING"

    all_sectors = sorted(list(set(s["sector"] for s in IDX_UNIVERSE)))
    selected_sector = st.selectbox("Filter Sektor:", options=["Semua Sektor"] + all_sectors)

    adtv_choice = st.selectbox(
        "Min. Likuiditas Harian (ADTV 20H):",
        options=["Semua (Tanpa Filter)", "≥ Rp 2 Miliar/hari (Anti Saham Tidur)", "≥ Rp 5 Miliar/hari (Standar Aktif)", "≥ Rp 15 Miliar/hari (Likuid Institusional)"],
        index=1,
    )
    min_adtv_idr = 0.0
    if "2 Miliar" in adtv_choice:
        min_adtv_idr = 2e9
    elif "5 Miliar" in adtv_choice:
        min_adtv_idr = 5e9
    elif "15 Miliar" in adtv_choice:
        min_adtv_idr = 15e9

    min_rs = st.slider(
        "Min. Relative Strength (RS vs IHSG):",
        min_value=0, max_value=90, value=0, step=5,
        help="Standar O'Neil/Minervini: RS ≥ 70–80 menandakan saham pemimpin pasar yang mengungguli IHSG.",
    )

    st.markdown("---")
    if st.button("🔄 Scan Ulang Pasar Sekarang", type="primary", width="stretch"):
        st.cache_data.clear()
        st.success("Cache dibersihkan! Memindai ulang pasar...")
        st.rerun()

    st.info("💡 **Tips Institusional**: Scanner kini memakai data 1 tahun (250 hari bursa) untuk kalibrasi T+1, MA50/150/200 Minervini, VCP, dan ranking RS vs IHSG.")


# ── RUN SCREENING ──────────────────────────────────────────────
with st.spinner("📡 Memindai puluhan saham BEI (data 1 tahun + RS vs IHSG + kalibrasi T+1)..."):
    dfs, scan_results, validation_results, timestamp = get_cached_scanner_data()

curr_watchlist = get_watchlist()
wl_tickers = {item["ticker"] for item in curr_watchlist}


def filter_items(items: list, apply_rs: bool = True) -> list:
    filtered = []
    category_tickers = {s["ticker"] for s in get_universe_by_category(cat_key)} if cat_key != "ALL" else None
    for it in items:
        t = it["ticker"]
        if category_tickers is not None and t not in category_tickers:
            continue
        if selected_sector != "Semua Sektor" and it.get("sector") != selected_sector:
            continue
        if min_adtv_idr > 0 and it.get("adtv_idr", 0.0) < min_adtv_idr:
            continue
        if apply_rs and min_rs > 0 and it.get("rs_rating", 50) < min_rs:
            continue
        filtered.append(it)
    return filtered


def render_position_sizing_calculator(ticker: str, entry: float, tp: float, sl: float, key_prefix: str):
    """
    Kalkulator Lot & Money Management Interaktif Anti-Boncos.
    Menghitung ukuran lot optimal berdasarkan batasan risiko modal (Fixed Fractional).
    """
    with st.expander(f"🧮 Hitung Lot & Alokasi Modal Anti-Boncos ({ticker})", expanded=False):
        c_calc1, c_calc2 = st.columns([1, 1])
        with c_calc1:
            user_cap = st.number_input(
                "Total Modal Trading (Rp):",
                min_value=100000,
                value=int(st.session_state.get("trader_capital", 10000000)),
                step=500000,
                key=f"cap_{key_prefix}_{ticker}"
            )
            st.session_state["trader_capital"] = user_cap
        with c_calc2:
            user_risk = st.slider(
                "Maksimal Toleransi Rugi (% dari modal):",
                min_value=0.5,
                max_value=5.0,
                value=float(st.session_state.get("trader_risk", 1.5)),
                step=0.5,
                key=f"risk_{key_prefix}_{ticker}",
                help="Standar hedge fund: Batasi risiko 1% - 2% modal per transaksi!"
            )
            st.session_state["trader_risk"] = user_risk

        pos_data = calculate_trade_position(
            capital=user_cap,
            risk_pct=user_risk,
            entry_price=entry,
            stop_loss=sl,
            target_profit=tp,
        )
        if pos_data:
            q1, q2, q3, q4 = st.columns(4)
            q1.metric("🎯 Rekomendasi Beli", f"{pos_data['recommended_lot']:,} LOT", f"Modal: Rp {pos_data['net_buy_cost']:,.0f}")
            q2.metric("🚀 Potensi Cuan (TP)", f"+Rp {pos_data['net_profit_idr']:,.0f}", f"+{pos_data['net_profit_pct']:.2f}%")
            q3.metric("🛑 Batas Risiko (SL)", f"-Rp {pos_data['net_loss_idr']:,.0f}", f"-{pos_data['net_loss_pct']:.2f}%", delta_color="inverse")
            q4.metric("⚖️ R:R Bersih & BEP", f"1 : {pos_data['net_rr_ratio']:.2f}", f"BEP: Rp {pos_data['bep_tick']}")
            if pos_data.get("is_capital_capped"):
                st.caption("ℹ️ *Ukuran lot dibatasi oleh 100% daya beli modal kas agar tidak melebihi modal.*")


@st.cache_data(ttl=1800, show_spinner=False)
def get_quick_tri_factor_badge(ticker: str, cmf_val: float = 0.0) -> dict:
    try:
        from data.fundamental import fetch_quarterly_financials, classify_tri_factor_grade
        q = fetch_quarterly_financials(ticker)
        gr = classify_tri_factor_grade(ticker, q, cmf_value=cmf_val)
        return {
            "badge": gr.get("badge", "GRADE N/A"),
            "grade": gr.get("grade", "C"),
            "color": gr.get("color", "#888"),
            "f_score": q.get("f_score", 0),
            "f_score_max": q.get("f_score_max") or 9,
            "quality": q.get("quality_status", "UNKNOWN"),
            "warning": gr.get("grade") == "D",
        }
    except Exception:
        return {
            "badge": "GRADE C (SPEKULATIF)",
            "grade": "C",
            "color": "#f59e0b",
            "f_score": 0,
            "f_score_max": 9,
            "quality": "UNKNOWN",
            "warning": False,
        }


# ── IHSG MACRO REGIME BANNER ──────────────────────────────────

@st.cache_data(ttl=300, show_spinner=False)
def get_ihsg_banner_info():
    try:
        return analyze_ihsg_regime()
    except Exception:
        return None

ihsg_reg = get_ihsg_banner_info()
if ihsg_reg and ihsg_reg.get("status") != "UNKNOWN":
    ihsg_light = ihsg_reg["traffic_light"]
    ihsg_col = ihsg_reg["color"]
    ihsg_title = ihsg_reg["regime_title"]
    ihsg_advice = ihsg_reg["action_advice"]
    ihsg_lot = int(ihsg_reg["lot_multiplier"] * 100)
    
    st.markdown(f'''
    <div style="background-color: rgba(22, 27, 34, 0.85); border-left: 6px solid {ihsg_col}; border-radius: 8px; padding: 12px 18px; margin-bottom: 16px;">
        <div style="display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap;">
            <div>
                <span style="font-size: 1.1rem; font-weight: 700; color: {ihsg_col};">{ihsg_light} KONDISI MAKRO IHSG: {ihsg_title}</span>
                <span style="color: #8b949e; margin-left: 10px;">(^JKSE: {ihsg_reg['price']:,.2f} | {ihsg_reg['change_pct']:+.2f}%)</span>
                <p style="margin: 4px 0 0 0; color: #c9d1d9; font-size: 0.92rem;">💡 <b>Panduan Trader:</b> {ihsg_advice}</p>
            </div>
            <div style="text-align: right;">
                <span style="font-size: 0.85rem; color: #8b949e;">Batas Lot Disarankan:</span>
                <span style="font-size: 1.25rem; font-weight: 800; color: {ihsg_col}; margin-left: 6px;">{ihsg_lot}%</span>
            </div>
        </div>
    </div>
    ''', unsafe_allow_html=True)

# ── TOP SUMMARY METRICS ────────────────────────────────────────
trending_data = filter_items(scan_results.get("trending", []))
scalp_data = filter_items(scan_results.get("scalping", []))
smart_data = filter_items(scan_results.get("smart_money", []))
swing_data = filter_items(scan_results.get("swing", []))
forecast_data = filter_items(scan_results.get("forecast", []))
hist_records = filter_items(validation_results.get("records", []), apply_rs=False)

c1, c2, c3, c4, c5 = st.columns(5)
c1.metric("📜 Validasi Kemarin", f"{validation_results.get('win_rate', 0)}% Win", delta=f"Avg Close Net: {validation_results.get('avg_close_net', 0):+.2f}%")
c2.metric("⚡ Top Scalping", f"{len(scalp_data)} Emiten", delta="Fast In-Out")
c3.metric("🌊 Smart Money", f"{len(smart_data)} Emiten", delta="Aliran Dana")
c4.metric("🔥 Trending & RS", f"{len(trending_data)} Emiten", delta="Surge + Leader")
c5.metric("🔮 Proyeksi Besok", f"{len(forecast_data)} Emiten", delta="Edge ≥ +2% (Terkalibrasi)")

st.markdown("<hr style='margin:10px 0;'>", unsafe_allow_html=True)


# ── TABS INTERFACE (DIPISAH SESUAI TIMELINE AGAR JELAS) ────────
tab_history, tab_scalping, tab_smart_money, tab_trending, tab_swing, tab_forecast = st.tabs([
    "📜 1. Histori & Validasi Kemarin",
    "⚡ 2. Top Scalping Hari Ini",
    "🌊 3. Top Akumulasi Smart Money",
    "🔥 4. Saham Trending Hari Ini",
    "📈 5. Top Swing Trading",
    "🔮 6. Proyeksi Esok Hari (T+1)",
])



# ══════════════════════════════════════════════════════════════
# TAB 1: HISTORI & VALIDASI HASIL KEMARIN
# ══════════════════════════════════════════════════════════════
with tab_history:
    st.subheader("📜 Rekam Jejak & Validasi Jujur: Pembuktian Sinyal Kemarin")
    st.caption(
        f"Audit konservatif sinyal kemarin ({validation_results.get('date_signal', 'T-1')}) terhadap sesi hari ini ({validation_results.get('date_eval', 'T')}). "
        f"Sudah memperhitungkan fee beli+jual BEI (0,40%), mengecek Stop Loss secara adil, dan memisahkan hari ambigu (TP & SL tersentuh bersamaan)."
    )

    m_col1, m_col2, m_col3, m_col4, m_col5 = st.columns(5)
    m_col1.metric("Win Rate (Konservatif)", f"{validation_results.get('win_rate', 0)}%", delta=f"{validation_results.get('win_count', 0)} / {validation_results.get('total', 0)} sinyal")
    m_col2.metric("Rata-rata Close (Net Fee)", f"{validation_results.get('avg_close_net', 0):+.2f}%", delta="Setelah fee 0,40%")
    m_col3.metric("Kena Stop Loss / Rugi", f"{validation_results.get('loss_count', 0)} Saham", delta="Loss riil", delta_color="inverse")
    m_col4.metric("Volatil / Ambigu", f"{validation_results.get('ambiguous_count', 0)} Saham", delta="TP & SL kena bareng")
    m_col5.metric("Rata-rata High Puncak", f"+{validation_results.get('avg_max_gain', 0)}%", delta="Max Intraday (Gross)")

    st.markdown("---")

    if not hist_records:
        st.info("Tidak ada data histori validasi untuk filter yang dipilih.")
    else:
        for idx, row in enumerate(hist_records):
            t = row["ticker"]
            with st.container(border=True):
                col_id, col_plan, col_res, col_badge = st.columns([3, 3, 2, 2])

                p_sig = row['price_signal']
                p_high = row['today_high']
                p_low = row['today_low']
                p_close = row['today_close']
                p_tp = row.get('target_tp', p_sig * 1.025)
                gain_pts = p_high - p_sig

                with col_id:
                    st.markdown(f"### **{t}** — {row['name']}")
                    st.markdown(f"🏷️ `{row['sector']}` | Sinyal Kemarin: **{row['scalp_signal']}**")
                    st.markdown(f"🎯 Setup: `{row['setup_name']}`")
                    st.markdown(f"💰 **Harga Rekomendasi Awal:** `Rp {p_sig:,.0f}`")
                    st.caption(f"Target TP Awal: Rp {p_tp:,.0f} | Stop Loss: Rp {row.get('stop_loss', p_sig*0.98):,.0f}")

                with col_plan:
                    st.markdown("**📊 Lintasan Harga Riil Hari Ini:**")
                    st.markdown(f"- 🚀 **Dari:** `Rp {p_sig:,.0f}` ➡️ **Melesat Tembus:** `Rp {p_high:,.0f}` (**+{row['max_gain_pct']:.2f}%** / `+{gain_pts:,.0f} poin`)")
                    st.markdown(f"- 🔻 **Titik Terendah (Low):** `Rp {p_low:,.0f}` ({row['max_dd_pct']:+.2f}%)")
                    st.markdown(f"- 🏁 **Penutupan Sesi:** `Rp {p_close:,.0f}` ({row['close_gain_pct']:+.2f}%)")

                with col_res:
                    st.metric("Close Net Fee", f"{row.get('close_net_pct', row['close_gain_pct']):+.2f}%", f"High +{row['max_gain_pct']:.2f}%")
                    if row["hit_tp"] and row["hit_sl"]:
                        st.markdown("<span class='badge-warn'>⚠️ TP & SL KENA</span>", unsafe_allow_html=True)
                    elif row["hit_sl"]:
                        st.markdown("<span class='badge-loss'>🛑 KENA SL</span>", unsafe_allow_html=True)
                    elif row["hit_tp"]:
                        st.markdown(f"<span class='badge-bull'>🎯 TEMBUS TP Rp {p_tp:,.0f}</span>", unsafe_allow_html=True)
                    else:
                        st.markdown("<span class='badge-neutral'>🟡 DI RENTANG</span>", unsafe_allow_html=True)

                with col_badge:
                    st.write("")
                    if row["badge_type"] == "WIN":
                        st.markdown(f"<span class='badge-bull'>{row['outcome']}</span>", unsafe_allow_html=True)
                        st.caption("Cuan bersih di atas fee broker.")
                    elif row["badge_type"] == "LOSS":
                        st.markdown(f"<span class='badge-loss'>{row['outcome']}</span>", unsafe_allow_html=True)
                        st.caption("Jebol Stop Loss atau tutup rugi.")
                    elif row["badge_type"] == "AMBIGUOUS":
                        st.markdown(f"<span class='badge-warn'>{row['outcome']}</span>", unsafe_allow_html=True)
                        st.caption("TP & SL tersentuh di hari sama (tidak dihitung WIN).")
                    else:
                        st.markdown(f"<span class='badge-neutral'>{row['outcome']}</span>", unsafe_allow_html=True)
                        st.caption("Mendatar / impas biaya transaksi.")


# ══════════════════════════════════════════════════════════════
# TAB 2: TOP SCALPING SETUPS HARI INI
# ══════════════════════════════════════════════════════════════
with tab_scalping:
    st.subheader("⚡ Top Scalping Setups Hari Ini — Cepat Masuk, Cepat Amankan Profit")
    st.caption("Setup teknikal ultra-cepat aktif untuk sesi perdagangan hari ini berdasarkan Bollinger Squeeze, Fast Stochastic, dan Triple EMA pullback.")

    if not scalp_data:
        st.info("Tidak ada saham dengan sinyal scalping valid pada filter ini hari ini.")
    else:
        for idx, row in enumerate(scalp_data):
            t = row["ticker"]
            with st.container(border=True):
                col_info, col_plan, col_chart, col_act = st.columns([3, 3, 3, 1.5])
                
                with col_info:
                    st.markdown(f"### **{t}** — {row['name']}")
                    st.markdown(f"🏷️ `{row['sector']}` | **Harga Running:** `Rp {row['price']:,.0f}` ({row['change_pct']:+.2f}%)")
                    st.markdown(f"💧 **Likuiditas:** `{fmt_adtv(row.get('adtv_idr', 0))}` &nbsp;|&nbsp; {rs_badge_html(row.get('rs_rating', 50))}", unsafe_allow_html=True)
                    st.markdown(f"🎯 **Setup:** `{row['setup_name']}`")

                    # Institutional Tri-Factor Grade & F-Score
                    tf_meta = get_quick_tri_factor_badge(t, row.get("cmf_val", 0.0))
                    tf_col = tf_meta["color"]
                    st.markdown(
                        f"<div style='margin-bottom:6px;'>"
                        f"<span style='background:{tf_col}22; color:{tf_col}; border:1px solid {tf_col}; padding:2px 8px; border-radius:6px; font-size:0.8rem; font-weight:700;'>{tf_meta['badge']}</span> "
                        f"<span style='color:#8b949e; font-size:0.8rem; margin-left:4px;'>F-Score: {tf_meta['f_score']}/{tf_meta.get('f_score_max', 9)}</span>"
                        f"</div>",
                        unsafe_allow_html=True
                    )
                    if tf_meta["warning"]:
                        st.markdown("<span style='color:#ef4444; font-size:0.8rem; font-weight:bold;'>⚠️ Fundamental Rapuh: Cut loss disiplin.</span>", unsafe_allow_html=True)

                    # Live Buy Zone Status Indicator
                    b_badge = row.get("zone_badge", "NEUTRAL")
                    b_class = "badge-bull" if b_badge == "BUY" else ("badge-chase" if b_badge == "CHASE" else ("badge-loss" if b_badge == "LOSS" else ("badge-warn" if b_badge == "WARN" else "badge-neutral")))
                    st.markdown(f"<span class='{b_class}'>{row.get('zone_label', '🟡 RUNNING')}</span>", unsafe_allow_html=True)
                    st.caption(f"💡 *{row.get('zone_desc', '')}*")

                with col_plan:
                    st.markdown("**📌 Rencana Eksekusi PATEN (Order Book):**")
                    st.markdown(f"- 🟢 **Entry Paten:** `Rp {row['entry']:,.0f}` *(Jarak: {row.get('diff_entry_pct', 0):+.2f}%)*")
                    st.markdown(f"- 🎯 **Take Profit (+{row['reward_pct']}%):** `Rp {row['take_profit']:,.0f}`")
                    st.markdown(f"- 🛑 **Stop Loss Ketat (-{row['risk_pct']}%):** `Rp {row['stop_loss']:,.0f}`")
                    
                    # Indikator Aliran Dana & Buffer Area Bawah
                    acc_pct = row.get('flow_score', row.get('prob_accum', 50))
                    acc_color = "#22c55e" if acc_pct >= 65 else ("#eab308" if acc_pct >= 50 else "#ef4444")
                    st.markdown(f"**⚡ Skor Aliran Dana:** <span style='color:{acc_color}; font-weight:700;'>{acc_pct} / 100</span> *(CMF + CLV + Vol)*", unsafe_allow_html=True)
                    st.markdown(f"🛡️ **Buffer Jarak ke Stop Loss:** `+{row.get('buffer_sl_pct', 0):.1f}%` *(Fraksi harga BEI)*")

                with col_chart:
                    # Visualisasi Grafik Garis Pesanan (Take Profit, Entry, Stop Loss, Current Price)
                    p_curr = float(row['price'])
                    p_entry = float(row['entry'])
                    p_tp = float(row['take_profit'])
                    p_sl = float(row['stop_loss'])
                    
                    fig_order = go.Figure()
                    # Garis Area Trading Range (Background)
                    fig_order.add_trace(go.Scatter(
                        x=[0, 10], y=[p_entry, p_entry],
                        mode="lines", line=dict(color="#3b82f6", width=2, dash="dash"),
                        name="Entry Paten", hoverinfo="skip"
                    ))
                    fig_order.add_trace(go.Scatter(
                        x=[0, 10], y=[p_tp, p_tp],
                        mode="lines", line=dict(color="#22c55e", width=2.5),
                        name="Target TP", hoverinfo="skip"
                    ))
                    fig_order.add_trace(go.Scatter(
                        x=[0, 10], y=[p_sl, p_sl],
                        mode="lines", line=dict(color="#ef4444", width=2.5),
                        name="Stop Loss", hoverinfo="skip"
                    ))
                    # Titik Posisi Running Saat Ini
                    fig_order.add_trace(go.Scatter(
                        x=[5], y=[p_curr],
                        mode="markers+text",
                        marker=dict(size=12, color="#ffffff", line=dict(width=2, color="#eab308")),
                        text=[f"Live: {p_curr:,.0f}"], textposition="middle right",
                        name="Harga Saat Ini"
                    ))
                    fig_order.update_layout(
                        template="plotly_dark",
                        height=165,
                        margin=dict(l=5, r=10, t=10, b=10),
                        showlegend=False,
                        xaxis=dict(showgrid=False, showticklabels=False, zeroline=False),
                        yaxis=dict(
                            showgrid=True,
                            tickvals=[p_sl, p_entry, p_tp],
                            ticktext=[f"🛑 SL {p_sl:,.0f}", f"🟢 Entry {p_entry:,.0f}", f"🎯 TP {p_tp:,.0f}"],
                            zeroline=False,
                        ),
                    )
                    st.plotly_chart(fig_order, width="stretch", key=f"chart_ord_{t}_{idx}")

                with col_act:
                    st.write("")
                    st.metric("R:R Ratio", row["rr_ratio"])
                    if t in wl_tickers:
                        st.button("✅ Watchlist", key=f"wl_sc_{t}_{idx}", disabled=True, width="stretch")
                    else:
                        if st.button("➕ Watchlist", key=f"wl_sc_{t}_{idx}", width="stretch"):
                            add_to_watchlist(t, row["name"], row["sector"])
                            st.success(f"{t} ditambahkan!")
                            st.rerun()

                # ── Kalkulator Lot & Money Management Interaktif ──
                render_position_sizing_calculator(t, p_entry, p_tp, p_sl, f"sc_{idx}")


# ══════════════════════════════════════════════════════════════
# TAB 3: TOP AKUMULASI SMART MONEY
# ══════════════════════════════════════════════════════════════
with tab_smart_money:
    st.subheader("🌊 Saham Akumulasi Smart Money & Arus Dana Institusi")
    st.caption("Mendeteksi emiten yang sedang diakumulasi diam-diam oleh institusi/bandar berdasarkan Chaikin Money Flow (CMF > 0.05), lonjakan volume tersembunyi, dan Bullish Divergence (harga di bawah tapi akumulasi naik).")

    if not smart_data:
        st.info("Belum ada emiten yang memenuhi ambang batas akumulasi institusi pada filter saat ini.")
    else:
        for idx, row in enumerate(smart_data):
            t = row["ticker"]
            with st.container(border=True):
                col_info, col_acc, col_chart, col_act = st.columns([3, 3, 3, 1.5])
                
                with col_info:
                    st.markdown(f"### **{t}** — {row['name']}")
                    st.markdown(f"🏷️ `{row['sector']}` | **Harga:** `Rp {row['price']:,.0f}` ({row['change_pct']:+.2f}%)")
                    st.markdown(f"💧 **Likuiditas:** `{fmt_adtv(row.get('adtv_idr', 0))}` &nbsp;|&nbsp; {rs_badge_html(row.get('rs_rating', 50))}", unsafe_allow_html=True)
                    st.markdown(f"Status: **{row['tier']}**")

                    # Institutional Tri-Factor Grade & F-Score
                    tf_meta = get_quick_tri_factor_badge(t, row.get("cmf_val", 0.0))
                    tf_col = tf_meta["color"]
                    st.markdown(
                        f"<div style='margin-bottom:6px;'>"
                        f"<span style='background:{tf_col}22; color:{tf_col}; border:1px solid {tf_col}; padding:2px 8px; border-radius:6px; font-size:0.8rem; font-weight:700;'>{tf_meta['badge']}</span> "
                        f"<span style='color:#8b949e; font-size:0.8rem; margin-left:4px;'>F-Score: {tf_meta['f_score']}/{tf_meta.get('f_score_max', 9)}</span>"
                        f"</div>",
                        unsafe_allow_html=True
                    )

                    if row.get("is_bull_div"):
                        st.markdown("<span style='background:#1e3a5f; color:#60a5fa; padding:3px 8px; border-radius:6px; font-weight:700;'>🔥 BULLISH DIVERGENCE</span>", unsafe_allow_html=True)
                    st.caption(f"💡 *{row.get('div_note', '')}*")

                with col_acc:
                    st.markdown("**📊 Indikator Aliran Uang Institusi:**")
                    st.markdown(f"- ⚡ **Skor Aliran Dana:** <span style='color:#22c55e; font-weight:800; font-size:1.15rem;'>{row.get('flow_score', row['prob_accum'])} / 100</span>", unsafe_allow_html=True)
                    st.markdown(f"- 🌊 **Chaikin Money Flow (CMF):** `{row['cmf_val']:+.3f}` *(Positif = Inflow)*")
                    st.markdown(f"- 📈 **Lonjakan Volume:** `{row['vol_ratio']}x` lipat rata-rata")
                    st.caption("Skor gabungan CMF, CLV, lonjakan volume, dan divergensi OBV (bukan probabilitas arah).")

                with col_chart:
                    p_curr = float(row['price'])
                    p_entry = float(row['entry'])
                    p_tp = float(row['take_profit'])
                    p_sl = float(row['stop_loss'])
                    
                    fig_order = go.Figure()
                    fig_order.add_trace(go.Scatter(x=[0, 10], y=[p_entry, p_entry], mode="lines", line=dict(color="#3b82f6", width=2, dash="dash"), name="Entry"))
                    fig_order.add_trace(go.Scatter(x=[0, 10], y=[p_tp, p_tp], mode="lines", line=dict(color="#22c55e", width=2.5), name="TP"))
                    fig_order.add_trace(go.Scatter(x=[0, 10], y=[p_sl, p_sl], mode="lines", line=dict(color="#ef4444", width=2.5), name="SL"))
                    fig_order.add_trace(go.Scatter(x=[5], y=[p_curr], mode="markers+text", marker=dict(size=12, color="#ffffff", line=dict(width=2, color="#eab308")), text=[f"Live: {p_curr:,.0f}"], textposition="middle right"))
                    fig_order.update_layout(template="plotly_dark", height=165, margin=dict(l=5, r=10, t=10, b=10), showlegend=False, xaxis=dict(showgrid=False, showticklabels=False), yaxis=dict(showgrid=True, tickvals=[p_sl, p_entry, p_tp], ticktext=[f"🛑 SL {p_sl:,.0f}", f"🟢 {p_entry:,.0f}", f"🎯 TP {p_tp:,.0f}"]))
                    st.plotly_chart(fig_order, width="stretch", key=f"sm_chart_{t}_{idx}")

                with col_act:
                    st.write("")
                    st.metric("R:R Ratio", row["rr_ratio"])
                    if t in wl_tickers:
                        st.button("✅ Watchlist", key=f"wl_sm_{t}_{idx}", disabled=True, width="stretch")
                    else:
                        if st.button("➕ Watchlist", key=f"wl_sm_{t}_{idx}", width="stretch"):
                            add_to_watchlist(t, row["name"], row["sector"])
                            st.success(f"{t} ditambahkan!")
                            st.rerun()

                # ── Kalkulator Lot & Money Management Interaktif ──
                render_position_sizing_calculator(t, p_entry, p_tp, p_sl, f"sm_{idx}")


# ══════════════════════════════════════════════════════════════
# TAB 4: TRENDING & VOLUME SURGE
# ══════════════════════════════════════════════════════════════

with tab_trending:
    st.subheader("🔥 Saham Paling Trending & Lonjakan Volume Luar Biasa")
    st.caption("Saham yang mengalami akumulasi volume masif (>1.3x rata-rata 20 hari) dan/atau breakout dekat level harga tertinggi 20 hari.")

    if not trending_data:
        st.info("Belum ada saham yang memenuhi kriteria lonjakan volume & breakout pada filter yang dipilih saat ini.")
    else:
        for idx, row in enumerate(trending_data):
            t = row["ticker"]
            with st.container(border=True):
                col_info, col_vol, col_score, col_act = st.columns([3, 2, 2, 2])
                
                with col_info:
                    st.markdown(f"### **{t}** — {row['name']}")
                    st.markdown(f"🏷️ **Sektor:** `{row['sector']}` | **Harga:** `Rp {row['price']:,.0f}` ({row['change_pct']:+.2f}%)")
                    st.markdown(f"💧 **Likuiditas:** `{fmt_adtv(row.get('adtv_idr', 0))}` &nbsp;|&nbsp; {rs_badge_html(row.get('rs_rating', 50))} &nbsp;|&nbsp; **52W High:** `{row.get('dist_52w_pct', 0):+.1f}%`", unsafe_allow_html=True)
                    st.markdown(f"💡 **Analisis:** *{row['reason']}*")
                
                with col_vol:
                    st.metric("Volume vs MA20", f"{row['vol_ratio']:.1f}x", delta=f"{row['volume']:,} lembar")
                    if row.get("is_breakout"):
                        st.markdown("<span class='badge-bull'>🚀 BREAKOUT 20D HIGH</span>", unsafe_allow_html=True)
                    else:
                        st.markdown("<span class='badge-info'>📈 ACCUMULATION</span>", unsafe_allow_html=True)

                with col_score:
                    st.metric("Momentum Score", f"{row['trend_score']} / 100")
                    st.progress(min(row["trend_score"] / 100.0, 1.0))

                with col_act:
                    st.write("")
                    if t in wl_tickers:
                        st.button("✅ Ada di Watchlist", key=f"wl_tr_{t}_{idx}", disabled=True, width="stretch")
                    else:
                        if st.button("➕ Tambah Watchlist", key=f"wl_tr_{t}_{idx}", width="stretch"):
                            add_to_watchlist(t, row["name"], row["sector"])
                            st.success(f"{t} ditambahkan!")
                            st.rerun()


# ══════════════════════════════════════════════════════════════
# TAB 4: TOP SWING TRADING
# ══════════════════════════════════════════════════════════════
with tab_swing:
    st.subheader("🌊 Top Swing Trading — Minervini Stage 2 + VCP + RS Leader")
    st.caption("Standar institusional Mark Minervini & William O'Neil: struktur Stage 2 Uptrend (Close > MA50 ≥ MA150 ≥ MA200), keunggulan Relative Strength vs IHSG, dan penyempitan volatilitas (VCP Tightness) dengan SL berbasis ATR & fraksi BEI.")

    if not swing_data:
        st.info("Belum ada setup swing trading yang memenuhi kriteria Minervini/VCP pada filter saat ini.")
    else:
        for idx, row in enumerate(swing_data):
            t = row["ticker"]
            with st.container(border=True):
                col_info, col_plan, col_stat, col_act = st.columns([3, 3, 2, 2])
                
                with col_info:
                    st.markdown(f"### **{t}** — {row['name']}")
                    st.markdown(f"🏷️ **Sektor:** `{row['sector']}` | **Harga:** `Rp {row['price']:,.0f}` ({row['change_pct']:+.2f}%)")
                    badges_sw = [rs_badge_html(row.get("rs_rating", 50))]
                    if row.get("is_stage2"):
                        badges_sw.append("<span class='badge-bull'>📈 STAGE 2</span>")
                    if row.get("is_vcp"):
                        badges_sw.append(f"<span class='badge-info'>🎯 VCP {row.get('vcp_ratio', 0):.2f}x</span>")
                    st.markdown(f"💧 `{fmt_adtv(row.get('adtv_idr', 0))}` &nbsp; {' '.join(badges_sw)}", unsafe_allow_html=True)

                    # Institutional Tri-Factor Grade & F-Score (pakai CMF riil!)
                    tf_meta = get_quick_tri_factor_badge(t, row.get("cmf_val", 0.0))
                    tf_col = tf_meta["color"]
                    st.markdown(
                        f"<div style='margin:6px 0;'>"
                        f"<span style='background:{tf_col}22; color:{tf_col}; border:1px solid {tf_col}; padding:2px 8px; border-radius:6px; font-size:0.8rem; font-weight:700;'>{tf_meta['badge']}</span> "
                        f"<span style='color:#8b949e; font-size:0.8rem; margin-left:4px;'>F-Score: {tf_meta['f_score']}/{tf_meta.get('f_score_max', 9)}</span>"
                        f"</div>",
                        unsafe_allow_html=True
                    )
                    if tf_meta["warning"]:
                        st.markdown("<span style='color:#ef4444; font-size:0.8rem; font-weight:bold;'>⚠️ Fundamental Grade D — Dilarang Hold Swing!</span>", unsafe_allow_html=True)

                    st.markdown(f"📊 **Konfirmasi:** *{row['setup']}*")
                    st.markdown(f"📍 **Jarak MA20:** `{row['dist_ma20']:+.1f}%` &nbsp;|&nbsp; **52W High:** `{row.get('dist_52w_pct', 0):+.1f}%`")

                with col_plan:
                    st.markdown("**Rencana Trading (Swing 3-10 Hari, Fraksi BEI):**")
                    st.markdown(f"- 🟢 **Buy Area:** `Rp {row['entry']:,.0f}`")
                    st.markdown(f"- 🎯 **Target Profit (+{row['tp_pct']}%):** `Rp {row['take_profit']:,.0f}`")
                    st.markdown(f"- 🛑 **Stop Loss ATR (-{row['sl_pct']}%):** `Rp {row['stop_loss']:,.0f}`")

                with col_stat:
                    st.metric("Swing Score", f"{row['swing_score']} / 100")
                    st.metric("Risk-Reward Ratio", row["rr_ratio"])

                with col_act:
                    st.write("")
                    if t in wl_tickers:
                        st.button("✅ Ada di Watchlist", key=f"wl_sw_{t}_{idx}", disabled=True, width="stretch")
                    else:
                        if st.button("➕ Tambah Watchlist", key=f"wl_sw_{t}_{idx}", width="stretch"):
                            add_to_watchlist(t, row["name"], row["sector"])
                            st.success(f"{t} ditambahkan!")
                            st.rerun()

                # ── Kalkulator Lot & Money Management Interaktif ──
                render_position_sizing_calculator(t, float(row['entry']), float(row['take_profit']), float(row['stop_loss']), f"sw_{idx}")


# ══════════════════════════════════════════════════════════════
# TAB 6: PROYEKSI ESOK HARI (T+1)
# ══════════════════════════════════════════════════════════════
with tab_forecast:
    st.subheader("🔮 Saham dengan Keunggulan Probabilitas Naik Besok (Terkalibrasi 1 Tahun)")
    st.caption("Diurutkan berdasarkan keunggulan (Edge) probabilitas naik T+1 dibanding base rate normal saham tersebut, menggunakan kalibrasi empiris kNN + rezim IHSG + rentang P25–P75 fraksi BEI.")

    if not forecast_data:
        st.info("Belum ada saham dengan keunggulan probabilitas naik (Edge ≥ +2%) pada filter saat ini.")
    else:
        for idx, row in enumerate(forecast_data):
            t = row["ticker"]
            with st.container(border=True):
                col_info, col_prob, col_range, col_act = st.columns([3, 2.5, 3, 1.5])
                
                with col_info:
                    st.markdown(f"### **{t}** — {row['name']}")
                    st.markdown(f"🏷️ `{row['sector']}` | **Harga:** `Rp {row['price']:,.0f}` ({row['change_pct']:+.2f}%)")
                    st.markdown(f"💧 `{fmt_adtv(row.get('adtv_idr', 0))}` &nbsp;|&nbsp; {rs_badge_html(row.get('rs_rating', 50))} &nbsp;|&nbsp; **Beta:** `{row.get('beta', '-')}`", unsafe_allow_html=True)
                    st.markdown(f"💡 **Katalis:** *{row['reasons']}*")
                    if row.get("tactic"):
                        st.caption(f"📋 {row['tactic']}")

                with col_prob:
                    edge_u = row.get("edge_up", 0)
                    st.metric("Peluang Naik (T+1)", f"{row['prob_up']}%", f"{edge_u:+d}% vs normal ({row.get('base_up', row['prob_up'])}%)")
                    st.caption(f"🟢 {row['prob_up']}% | ⚪ {row.get('prob_flat', 0)}% | 🔴 {row['prob_down']}% • Keyakinan: **{row.get('confidence', '-')}**")
                    st.progress(row["prob_up"] / 100.0)

                with col_range:
                    st.markdown("**Estimasi Rentang P25–P75 (Fraksi BEI):**")
                    st.markdown(f"- 🔼 **Rentang Atas (P75):** `Rp {row['est_high']:,.0f}` (+{row.get('upside_pct', 0)}%)")
                    st.markdown(f"- 📍 **Pivot Penentu:** `Rp {row['pivot']:,.0f}`")
                    st.markdown(f"- 🔻 **Rentang Bawah (P25):** `Rp {row['est_low']:,.0f}` (-{row.get('downside_pct', 0)}%)")

                with col_act:
                    st.write("")
                    if t in wl_tickers:
                        st.button("✅ Watchlist", key=f"wl_fc_{t}_{idx}", disabled=True, width="stretch")
                    else:
                        if st.button("➕ Watchlist", key=f"wl_fc_{t}_{idx}", width="stretch"):
                            add_to_watchlist(t, row["name"], row["sector"])
                            st.success(f"{t} ditambahkan!")
                            st.rerun()
