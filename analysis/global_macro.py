"""analysis/global_macro.py — Global Macro & Geopolitical Shock Radar (100% Data Gratis)

Memantau sensor pasar global secara real-time (via yfinance) sebelum dan selama jam bursa BEI:
- Kurs USD/IDR (IDR=X) & US Dollar Index (DX-Y.NYB) -> Tekanan arus dana asing
- Fear Index (^VIX) & S&P 500 (^GSPC) -> Kepanikan / Risk-On pasar global
- Obligasi AS 10 Tahun (^TNX) -> Tekanan suku bunga global
- Minyak Mentah Brent (BZ=F) & Emas (GC=F) -> Sensor konflik geopolitik (mis. Timur Tengah / Hormuz)

Secara otomatis memetakan rotasi sektor BEI (Tailwind vs Headwind) untuk setiap emiten.
"""

import time
from typing import Dict, Any, List
import pandas as pd
import yfinance as yf

GLOBAL_SYMBOLS = {
    "IDR=X":    {"label": "USD / IDR", "unit": "Rp", "group": "currency"},
    "DX-Y.NYB": {"label": "US Dollar Index (DXY)", "unit": "", "group": "currency"},
    "^VIX":     {"label": "VIX (Fear Index)", "unit": "", "group": "fear"},
    "^TNX":     {"label": "US 10Y Yield", "unit": "%", "group": "rates"},
    "^GSPC":    {"label": "S&P 500 (Wall St)", "unit": "", "group": "equity"},
    "BZ=F":     {"label": "Minyak Brent", "unit": "$", "group": "commodity"},
    "GC=F":     {"label": "Emas (Safe Haven)", "unit": "$", "group": "commodity"},
}

_MACRO_CACHE: Dict[str, Any] = {"ts": 0.0, "data": None}
_MACRO_TTL = 900  # 15 menit


def _pct(series: pd.Series, n: int) -> float:
    if len(series) <= n:
        return 0.0
    p0 = float(series.iloc[-1 - n])
    p1 = float(series.iloc[-1])
    return round(((p1 / p0) - 1.0) * 100.0, 2) if p0 > 0 else 0.0


def fetch_global_macro_snapshot(force_refresh: bool = False) -> Dict[str, Any]:
    """Ambil snapshot indikator makro & geopolitik global serta peta dampak sektor BEI."""
    now = time.time()
    if not force_refresh and _MACRO_CACHE["data"] and (now - _MACRO_CACHE["ts"] < _MACRO_TTL):
        return _MACRO_CACHE["data"]

    tickers = list(GLOBAL_SYMBOLS.keys())
    assets: Dict[str, Dict[str, Any]] = {}

    try:
        raw = yf.download(
            tickers,
            period="3mo",
            interval="1d",
            group_by="ticker",
            progress=False,
            auto_adjust=True,
        )
        if not raw.empty:
            for sym, meta in GLOBAL_SYMBOLS.items():
                try:
                    sub = raw[sym] if sym in raw.columns else None
                    if sub is None or sub.empty:
                        continue
                    close_col = "Close" if "Close" in sub.columns else ("close" if "close" in sub.columns else None)
                    if not close_col:
                        continue
                    s = sub[close_col].dropna()
                    if len(s) < 5:
                        continue
                    price = float(s.iloc[-1])
                    ma20 = float(s.tail(20).mean())
                    assets[sym] = {
                        "symbol": sym,
                        "label": meta["label"],
                        "unit": meta["unit"],
                        "group": meta["group"],
                        "price": round(price, 2),
                        "chg_1d": _pct(s, 1),
                        "chg_5d": _pct(s, 5),
                        "chg_20d": _pct(s, min(20, len(s) - 1)),
                        "above_ma20": price > ma20,
                        "last_date": str(s.index[-1])[:10],
                    }
                except Exception:
                    continue
    except Exception as e:
        print(f"[GlobalMacro] Error downloading macro batch: {e}")

    if not assets:
        return {
            "available": False,
            "assets": {},
            "stress_score": 50,
            "regime_light": "🟡",
            "regime_title": "Data Makro Global Tidak Tersedia",
            "regime_color": "#eab308",
            "summary": "Feed makro global sedang tidak terjangkau.",
            "drivers": [],
            "sector_rotation": [],
        }

    # ── Evaluasi Tekanan Makro & Geopolitik (0 = Kondusif, 100 = Panik) ──
    stress = 30
    drivers: List[str] = []

    vix = assets.get("^VIX", {})
    idr = assets.get("IDR=X", {})
    dxy = assets.get("DX-Y.NYB", {})
    tnx = assets.get("^TNX", {})
    spx = assets.get("^GSPC", {})
    oil = assets.get("BZ=F", {})
    gold = assets.get("GC=F", {})

    if vix:
        vp = vix["price"]
        if vp >= 25:
            stress += 25
            drivers.append(f"🔴 VIX tinggi ({vp:.1f}): kepanikan pasar global meningkat.")
        elif vp >= 20:
            stress += 12
            drivers.append(f"🟡 VIX waspada ({vp:.1f}): volatilitas global di atas normal.")
        elif vp < 16:
            stress -= 10
            drivers.append(f"🟢 VIX tenang ({vp:.1f}): selera risiko global kondusif.")
        if vix["chg_5d"] >= 12:
            stress += 8

    if idr:
        if idr["chg_5d"] >= 0.8 or idr["chg_1d"] >= 0.5:
            stress += 18
            drivers.append(f"🔴 Rupiah tertekan (USD/IDR Rp {idr['price']:,.0f}, {idr['chg_5d']:+.2f}% 5H): rawan outflow asing dari big caps.")
        elif idr["chg_5d"] <= -0.5:
            stress -= 10
            drivers.append(f"🟢 Rupiah menguat (USD/IDR Rp {idr['price']:,.0f}, {idr['chg_5d']:+.2f}% 5H): mendukung arus masuk asing.")

    if spx:
        if spx["chg_5d"] <= -2.0:
            stress += 15
            drivers.append(f"🔴 Wall Street terkoreksi (S&P 500 {spx['chg_5d']:+.2f}% 5H): sentimen ekuitas global melemah.")
        elif spx["chg_5d"] >= 1.5:
            stress -= 10
            drivers.append(f"🟢 Wall Street menguat (S&P 500 {spx['chg_5d']:+.2f}% 5H): sentimen risiko global positif.")

    if oil:
        if oil["chg_5d"] >= 5.0 or oil["chg_20d"] >= 10.0 or oil["price"] >= 88.0:
            stress += 10
            drivers.append(f"⚡ Minyak Brent tinggi (${oil['price']:.1f}, {oil['chg_5d']:+.1f}% 5H): sinyal ketegangan geopolitik/inflasi — sektor Energi diuntungkan, saham sensitif inflasi tertekan.")
        elif oil["chg_5d"] <= -4.0:
            stress -= 4
            drivers.append(f"🟢 Minyak Brent turun (${oil['price']:.1f}, {oil['chg_5d']:+.1f}% 5H): meredakan kekhawatiran inflasi.")

    if gold and (gold["chg_5d"] >= 2.5 or gold["chg_20d"] >= 6.0):
        drivers.append(f"🪙 Emas reli (${gold['price']:,.0f}, {gold['chg_5d']:+.1f}% 5H): aliran dana ke aset safe haven — katalis positif emiten tambang emas.")

    if tnx and (tnx["chg_5d"] >= 3.0 or tnx["price"] >= 4.5):
        stress += 10
        drivers.append(f"⚠️ US 10Y Yield tinggi ({tnx['price']:.2f}%, {tnx['chg_5d']:+.1f}% 5H): tekanan valuasi & arus modal asing di pasar berkembang.")

    stress = int(max(0, min(100, stress)))
    if stress >= 60:
        light, title, color = "🔴", "TEKANAN MAKRO / GEOPOLITIK TINGGI (RISK-OFF)", "#ef4444"
        summary = "Kondisi global sedang menekan pasar saham negara berkembang. Utamakan defensif, jaga cash, atau fokus hanya pada sektor komoditas yang diuntungkan."
    elif stress >= 35:
        light, title, color = "🟡", "WASPADA MAKRO GLOBAL (SELECTIVE)", "#eab308"
        summary = "Sentimen global campuran. Pemulihan IHSG butuh konfirmasi stabilnya Rupiah dan meredanya VIX."
    else:
        light, title, color = "🟢", "MAKRO GLOBAL KONDUSIF (RISK-ON)", "#22c55e"
        summary = "Tekanan global rendah. Jika IHSG/emiten sedang oversold, lingkungan global mendukung peluang rebound."

    # ── Peta Rotasi Sektor BEI ────────────────────────────────
    idr_weak = idr.get("chg_5d", 0) >= 0.6 or idr.get("chg_20d", 0) >= 1.5
    idr_strong = idr.get("chg_5d", 0) <= -0.4
    oil_up = oil.get("chg_5d", 0) >= 2.5 or oil.get("chg_20d", 0) >= 6.0
    oil_dn = oil.get("chg_5d", 0) <= -3.0
    gold_up = gold.get("chg_5d", 0) >= 1.5 or gold.get("chg_20d", 0) >= 4.0
    vix_high = vix.get("price", 15) >= 22
    tnx_up = tnx.get("chg_5d", 0) >= 3.0

    sector_rotation = [
        {
            "sector": "Energi, Migas & Batubara",
            "status": "TAILWIND" if oil_up else ("HEADWIND" if oil_dn else "NEUTRAL"),
            "reason": "Lonjakan minyak Brent mendukung margin & sentimen energi." if oil_up else ("Pelemahan harga minyak menekan sentimen energi." if oil_dn else "Harga minyak stabil."),
        },
        {
            "sector": "Tambang Emas & Logam",
            "status": "TAILWIND" if gold_up else "NEUTRAL",
            "reason": "Reli harga emas (safe haven) menjadi katalis langsung emiten tambang." if gold_up else "Harga emas bergerak moderat.",
        },
        {
            "sector": "Perbankan & Keuangan (Big Caps)",
            "status": "HEADWIND" if (idr_weak or vix_high) else ("TAILWIND" if (idr_strong and not vix_high) else "NEUTRAL"),
            "reason": "Pelemahan Rupiah / VIX tinggi memicu keluarnya dana asing di perbankan." if (idr_weak or vix_high) else ("Penguatan Rupiah & VIX rendah mendukung arus masuk asing." if (idr_strong and not vix_high) else "Tekanan kurs & asing relatif seimbang."),
        },
        {
            "sector": "Properti & Konstruksi",
            "status": "HEADWIND" if (tnx_up or idr_weak) else ("TAILWIND" if (idr_strong and not tnx_up) else "NEUTRAL"),
            "reason": "Kenaikan yield obligasi / tekanan kurs membatasi ruang penurunan suku bunga." if (tnx_up or idr_weak) else ("Yield & kurs stabil memberi napas bagi sektor properti." if (idr_strong and not tnx_up) else "Sentimen suku bunga netral."),
        },
        {
            "sector": "Konsumer, Ritel & Industri",
            "status": "HEADWIND" if (idr_weak and oil_up) else ("TAILWIND" if (idr_strong and not oil_up) else "NEUTRAL"),
            "reason": "Kombinasi Rupiah melemah & minyak naik berisiko mengerek biaya impor/inflasi." if (idr_weak and oil_up) else ("Rupiah kuat & energi terkendali mendukung daya beli." if (idr_strong and not oil_up) else "Biaya input global terkendali."),
        },
        {
            "sector": "Teknologi & Telekomunikasi",
            "status": "HEADWIND" if (tnx_up or spx.get("chg_5d", 0) <= -2.0) else ("TAILWIND" if (spx.get("chg_5d", 0) >= 1.5 and not tnx_up) else "NEUTRAL"),
            "reason": "Kenaikan yield / koreksi Wall Street menekan saham growth." if (tnx_up or spx.get("chg_5d", 0) <= -2.0) else ("Penguatan Wall Street mendukung sentimen saham teknologi/telco." if (spx.get("chg_5d", 0) >= 1.5 and not tnx_up) else "Sentimen global netral."),
        },
    ]

    result = {
        "available": True,
        "assets": assets,
        "stress_score": stress,
        "regime_light": light,
        "regime_title": title,
        "regime_color": color,
        "summary": summary,
        "drivers": drivers,
        "sector_rotation": sector_rotation,
    }
    _MACRO_CACHE.update(ts=now, data=result)
    return result


def get_sector_macro_impact(sector_name: str, macro: Dict[str, Any]) -> Dict[str, str]:
    """Cocokkan sektor emiten BEI dengan peta rotasi sektor makro global."""
    if not macro or not macro.get("available"):
        return {
            "status": "NEUTRAL",
            "emoji": "⚪",
            "color": "#94a3b8",
            "label": "Data Makro Global Belum Tersedia",
            "reason": "Menggunakan analisis teknikal & fundamental lokal.",
        }

    sec = (sector_name or "").lower()
    rot = {r["sector"]: r for r in macro.get("sector_rotation", [])}

    if any(k in sec for k in ["energi", "energy", "migas", "minyak", "oil", "batubara", "coal"]):
        match = rot.get("Energi, Migas & Batubara")
    elif any(k in sec for k in ["tambang", "mining", "logam", "metal", "emas", "gold", "basic", "material", "mineral"]):
        match = rot.get("Tambang Emas & Logam")
    elif any(k in sec for k in ["bank", "keuangan", "financ", "asuransi"]):
        match = rot.get("Perbankan & Keuangan (Big Caps)")
    elif any(k in sec for k in ["properti", "property", "konstruksi", "infrastruktur", "real estate"]):
        match = rot.get("Properti & Konstruksi")
    elif any(k in sec for k in ["teknologi", "tech", "telekom", "telco", "media"]):
        match = rot.get("Teknologi & Telekomunikasi")
    else:
        match = rot.get("Konsumer, Ritel & Industri")

    status = match["status"] if match else "NEUTRAL"
    reason = match["reason"] if match else "Pengaruh makro global relatif netral."

    if status == "TAILWIND":
        return {"status": "TAILWIND", "emoji": "🟢", "color": "#22c55e", "label": "TAILWIND GLOBAL (Diuntungkan)", "reason": reason}
    if status == "HEADWIND":
        return {"status": "HEADWIND", "emoji": "🔴", "color": "#ef4444", "label": "HEADWIND GLOBAL (Tertekan)", "reason": reason}
    return {"status": "NEUTRAL", "emoji": "🟡", "color": "#eab308", "label": "NETRAL GLOBAL", "reason": reason}
