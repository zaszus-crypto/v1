#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Signal Bot: XAUUSD, NAS100, BTCUSD, ETHUSD | SCALPING & SWING
Konfluensi: Struktur (BOS/ChoCh) + MTF + Momentum + Volume proxy + Z-Score + ATR regime.
Semua harga UTC. Tanpa angka fiktif: data gagal => NO_SIGNAL / DATA_UNAVAILABLE.

v3: Tanpa yfinance sama sekali. Sumber data publik tanpa API key, ramah runner
    GitHub Actions (AS):
      - Kraken   : kripto + emas PAXG (interval 5m/1h/4h/1d lengkap).
      - Coinbase : kripto + emas PAX (4h diagregasi dari 1h).
      - Stooq    : NAS100 daily (^NDX) dan cadangan harian emas (xauusd).
    Batasan jujur: tidak ada sumber intraday indeks gratis tanpa kunci, jadi
    NAS100 hanya SWING (daily); NAS100 SCALPING => INSUFFICIENT_DATA.
"""

import os, sys, json, time, math, sqlite3, logging, traceback
from datetime import datetime, timedelta, timezone

import numpy as np
import pandas as pd
import requests
import matplotlib
matplotlib.use("Agg")
import matplotlib.pyplot as plt

# ============================================================================
# KONFIGURASI TERPUSAT
# ============================================================================
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID = os.environ.get("TELEGRAM_CHAT_ID", "")
DISCORD_WEBHOOK_URL = os.environ.get("DISCORD_WEBHOOK_URL", "")
DB_PATH = os.environ.get("DB_PATH", "trading_signals.db")
PLOT_PATH = os.environ.get("PLOT_PATH", "backtest_performance.png")

ACCOUNT_BALANCE = float(os.environ.get("ACCOUNT_BALANCE", "1000.0"))
RISK_PER_TRADE = float(os.environ.get("RISK_PER_TRADE", "0.01"))  # 1% per transaksi

# Parameter per mode: interval eksekusi, TF konfirmasi, ambang skor, ADX minimum
MODE_PARAMS = {
    "SCALPING": {"interval": "5m",  "confirm_interval": "1h",  "period_bars": 400,
                 "score_threshold": 65, "adx_min": 18, "sl_atr": 1.2,
                 "tp1_atr": 0.9, "tp2_atr": 1.6, "tp3_atr": 2.6,
                 "cooldown_minutes": 75, "flipflop_minutes": 30, "entry_zone_atr": 0.35},
    "SWING":    {"interval": "4h",  "confirm_interval": "1d",  "period_bars": 300,
                 "score_threshold": 60, "adx_min": 20, "sl_atr": 2.0,
                 "tp1_atr": 1.5, "tp2_atr": 3.0, "tp3_atr": 5.0,
                 "cooldown_minutes": 720, "flipflop_minutes": 360, "entry_zone_atr": 0.50},
}

# offset: menambahkan ke harga feed agar cocok dengan kuotasi broker
# multiplier: skala feed -> kuotasi broker
# sources: daftar (kind, symbol) yang dicoba berurutan; kind: kraken|coinbase|stooq
# interval_overrides: interval yang tidak didukung sumber dipetakan (mis. NAS100 daily only)
INSTRUMENTS = {
    "XAUUSD": {"ticker": "XAUUSD=X",
               "sources": [("kraken", "PAXGUSD"), ("coinbase", "PAX-USD"), ("stooq", "xauusd")],
               "interval_overrides": {},
               "offset": 0.0, "multiplier": 1.0, "contract_size": 100.0,
               "pip": 0.1, "min_lot": 0.01, "lot_step": 0.01},
    # NAS100 dilepas dari bot aktif (10-12-2026): tidak ada sumber gratis tanpa kunci
    # yang dapat diakses dari runner GitHub Actions (CBOE 403, Stooq anti-bot).
    # Aktifkan kembali begitu ada API key free-tier (Twelve Data / FMP):
    # "NAS100": {"ticker": "^NDX",
    #            "sources": [("twelvedata", "NDX")],   # butuh API key di secret
    #            "interval_overrides": {},
    #            "offset": 0.0, "multiplier": 1.0, "contract_size": 1.0,
    #            "pip": 1.0, "min_lot": 0.01, "lot_step": 0.01},
    "BTCUSD": {"ticker": "BTCUSD",
               "sources": [("kraken", "XXBTZUSD"), ("coinbase", "BTC-USD")],
               "interval_overrides": {},
               "offset": 0.0, "multiplier": 1.0, "contract_size": 1.0,
               "pip": 1.0, "min_lot": 0.01, "lot_step": 0.01},
    "ETHUSD": {"ticker": "ETHUSD",
               "sources": [("kraken", "XETHZUSD"), ("coinbase", "ETH-USD")],
               "interval_overrides": {},
               "offset": 0.0, "multiplier": 1.0, "contract_size": 1.0,
               "pip": 0.01, "min_lot": 0.01, "lot_step": 0.01},
    # Contoh tambahan simbol sintetis: cukup tambahkan entri di sini.
}

GRID_SEARCH_PARAMS = {"score_thresholds": [55, 60, 65, 70],
                      "sl_multipliers": [1.0, 1.2, 1.5, 2.0],
                      "tp2_multipliers": [1.4, 1.6, 2.0, 3.0]}
SPREAD_ATR_FRACTION = 0.06   # spread simulasi = 6% ATR
SLIPPAGE_ATR_FRACTION = 0.03 # slippage simulasi = 3% ATR

EPS = 1e-8
MAX_STALE_BARS = 3
SPIKE_RANGE_MULT = 12.0
HTTP_TIMEOUT = 20

logging.basicConfig(level=logging.INFO, stream=sys.stdout,
                    format="%(asctime)s | %(levelname)s | %(message)s")
log = logging.getLogger("signal_bot")

def utcnow():
    return datetime.now(timezone.utc)

# ============================================================================
# INDIKATOR DASAR
# ============================================================================
def ema(series: pd.Series, period: int) -> pd.Series:
    return series.ewm(span=period, adjust=False).mean()

def rsi(close: pd.Series, period: int = 14) -> pd.Series:
    delta = close.diff()
    gain = delta.clip(lower=0.0).ewm(alpha=1.0 / period, adjust=False).mean()
    loss = (-delta.clip(upper=0.0)).ewm(alpha=1.0 / period, adjust=False).mean()
    rs = gain / (loss + EPS)
    return 100.0 - 100.0 / (1.0 + rs)

def adx(df: pd.DataFrame, period: int = 14) -> pd.Series:
    up = df["high"].diff()
    down = -df["low"].diff()
    plus_dm = np.where((up > down) & (up > 0), up, 0.0)
    minus_dm = np.where((down > up) & (down > 0), down, 0.0)
    tr = pd.concat([df["high"] - df["low"],
                    (df["high"] - df["close"].shift()).abs(),
                    (df["low"] - df["close"].shift()).abs()], axis=1).max(axis=1)
    atr_s = tr.ewm(alpha=1.0 / period, adjust=False).mean() + EPS
    plus_di = 100.0 * pd.Series(plus_dm, index=df.index).ewm(alpha=1.0 / period, adjust=False).mean() / atr_s
    minus_di = 100.0 * pd.Series(minus_dm, index=df.index).ewm(alpha=1.0 / period, adjust=False).mean() / atr_s
    dx = 100.0 * (plus_di - minus_di).abs() / (plus_di + minus_di + EPS)
    return dx.ewm(alpha=1.0 / period, adjust=False).mean()

def atr(df: pd.DataFrame, period: int = 14) -> pd.Series:
    tr = pd.concat([df["high"] - df["low"],
                    (df["high"] - df["close"].shift()).abs(),
                    (df["low"] - df["close"].shift()).abs()], axis=1).max(axis=1)
    return tr.ewm(alpha=1.0 / period, adjust=False).mean()

def rolling_zscore(close: pd.Series, period: int = 20) -> pd.Series:
    mean = close.rolling(period).mean()
    std = close.rolling(period).std()
    return (close - mean) / (std + EPS)

def swing_pivots(df: pd.DataFrame, k: int = 3):
    """Return (list_swing_high_idx, list_swing_low_idx) menggunakan pivot window k."""
    highs, lows = [], []
    h, l = df["high"].values, df["low"].values
    for i in range(k, len(df) - k):
        if h[i] == max(h[i - k:i + k + 1]):
            highs.append(i)
        if l[i] == min(l[i - k:i + k + 1]):
            lows.append(i)
    return highs, lows

def structure_state(df: pd.DataFrame, k: int = 3) -> dict:
    """Deteksi BOS / ChoCh dari pivot swing terakhir."""
    highs, lows = swing_pivots(df, k)
    if len(highs) < 2 or len(lows) < 2:
        return {"dir": None, "event": None}
    last_sh, prev_sh = df["high"].iloc[highs[-1]], df["high"].iloc[highs[-2]]
    last_sl, prev_sl = df["low"].iloc[lows[-1]], df["low"].iloc[lows[-2]]
    hh = last_sh > prev_sh
    hl = last_sl > prev_sl
    lh = last_sh < prev_sh
    ll = last_sl < prev_sl
    close = df["close"].iloc[-1]
    recent_high = df["high"].iloc[highs[-2]:highs[-1] + 1].max() if len(highs) >= 2 else last_sh
    recent_low = df["low"].iloc[lows[-2]:lows[-1] + 1].min() if len(lows) >= 2 else last_sl
    if hh and hl:
        direction, event = 1, "BOS_UP" if close > last_sh else "TREND_UP_CONT"
    elif lh and ll:
        direction, event = -1, "BOS_DOWN" if close < last_sl else "TREND_DOWN_CONT"
    elif hh and ll:
        direction, event = 0, "RANGE"
    else:
        direction, event = 0, "MIXED"
    # ChoCh: pembalikan vs tren pivot sebelumnya
    if direction != 0 and len(highs) >= 3 and len(lows) >= 3:
        older_up = df["low"].iloc[lows[-2]] > df["low"].iloc[lows[-3]]
        if direction == 1 and not older_up:
            event = "ChoCh_UP"
        elif direction == -1 and older_up:
            event = "ChoCh_DOWN"
    return {"dir": direction, "event": event,
            "recent_high": float(recent_high), "recent_low": float(recent_low)}

# ============================================================================
# SUMBER DATA PUBLIK (tanpa API key, tanpa yfinance)
# ============================================================================
def interval_to_minutes(interval: str) -> int:
    unit = interval[-1]
    val = int(interval[:-1])
    return val * {"m": 1, "h": 60, "d": 1440}[unit]

def _finalize(raw: pd.DataFrame, interval: str) -> pd.DataFrame:
    """Bersihkan + validasi frame mentah (index UTC datetime)."""
    if raw is None or len(raw) < 60:
        return pd.DataFrame()
    df = raw.copy()
    df = df.replace([np.inf, -np.inf], np.nan)
    if df.index.tz is None:
        df.index = df.index.tz_localize("UTC")
    else:
        df.index = df.index.tz_convert("UTC")
    df = df[~df.index.duplicated(keep="last")].sort_index()
    df = df.ffill(limit=2).dropna()
    # filter spike ekstrem (tick error)
    atr_med = float(atr(df).median()) + EPS
    rng = df["high"] - df["low"]
    df = df[rng <= SPIKE_RANGE_MULT * atr_med]
    # cek stale
    step = interval_to_minutes(interval) * 60
    if len(df) == 0 or (utcnow() - df.index[-1].to_pydatetime()).total_seconds() > MAX_STALE_BARS * step * 2.5:
        return pd.DataFrame()
    return df

def _resample_ohlcv(df: pd.DataFrame, rule: str) -> pd.DataFrame:
    agg = {"open": "first", "high": "max", "low": "min", "close": "last", "volume": "sum"}
    return df.resample(rule).agg(agg).dropna()

# ---- Kraken: OHLC publik, interval menit {1,5,15,30,60,240,1440,10080,21600} ----
KRAKEN_INTERVAL_MIN = {"5m": 5, "15m": 15, "1h": 60, "4h": 240, "1d": 1440}

def fetch_kraken(pair: str, interval: str) -> pd.DataFrame:
    if interval not in KRAKEN_INTERVAL_MIN:
        return pd.DataFrame()
    url = "https://api.kraken.com/0/public/OHLC"
    try:
        r = requests.get(url, params={"pair": pair, "interval": KRAKEN_INTERVAL_MIN[interval]},
                         timeout=HTTP_TIMEOUT,
                         headers={"User-Agent": "signal-bot/3.0"})
        r.raise_for_status()
        data = r.json()
        if data.get("error"):
            log.warning(f"Kraken {pair} error: {data['error']}")
            return pd.DataFrame()
        result = data.get("result", {})
        rows = None
        for k, v in result.items():
            if k != "last":
                rows = v
                break
        if not rows or len(rows) < 60:
            return pd.DataFrame()
        df = pd.DataFrame(rows, columns=["t", "open", "high", "low", "close", "vwap", "volume", "count"])
        df = df[["t", "open", "high", "low", "close", "volume"]].astype(float)
        df["t"] = pd.to_datetime(df["t"], unit="s", utc=True)
        df = df.set_index("t")
        return _finalize(df, interval)
    except Exception as e:
        log.warning(f"Kraken gagal {pair} {interval}: {e}")
        return pd.DataFrame()

# ---- Coinbase Exchange: candles publik; granularity {60,300,900,3600,21600,86400} ----
COINBASE_GRANULARITY = {"1m": 60, "5m": 300, "15m": 900, "1h": 3600, "6h": 21600, "1d": 86400}

def _fetch_coinbase_candles(product: str, granularity: int, want_bars: int) -> pd.DataFrame:
    """Paginasi mundur (Coinbase max 300 candle per request)."""
    url = f"https://api.exchange.coinbase.com/products/{product}/candles"
    all_rows = []
    end = utcnow()
    for _ in range(4):
        try:
            r = requests.get(url, params={"granularity": granularity, "end": end.isoformat()},
                             timeout=HTTP_TIMEOUT,
                             headers={"User-Agent": "signal-bot/3.0", "Accept": "application/json"})
            if r.status_code == 429:
                time.sleep(2)
                continue
            r.raise_for_status()
            rows = r.json()
            if not rows:
                break
            all_rows.extend(rows)
            if len(all_rows) >= want_bars:
                break
            oldest = min(row[0] for row in rows)
            end = datetime.fromtimestamp(oldest, tz=timezone.utc) - timedelta(seconds=granularity)
        except Exception as e:
            log.warning(f"Coinbase gagal {product} g={granularity}: {e}")
            break
    if not all_rows:
        return pd.DataFrame()
    df = pd.DataFrame(all_rows, columns=["t", "low", "high", "open", "close", "volume"]).astype(float)
    df["t"] = pd.to_datetime(df["t"], unit="s", utc=True)
    df = df.set_index("t")
    return df.sort_index()

def fetch_coinbase(product: str, interval: str) -> pd.DataFrame:
    need_bars = {"5m": 400, "15m": 400, "1h": 400, "4h": 300, "1d": 300}.get(interval, 300)
    if interval in COINBASE_GRANULARITY:
        raw = _fetch_coinbase_candles(product, COINBASE_GRANULARITY[interval], need_bars)
        return _finalize(raw, interval)
    if interval == "4h":
        # agregasi 1h -> 4h (6x lebih banyak bar mentah dibutuhkan)
        raw = _fetch_coinbase_candles(product, 3600, need_bars * 6)
        if raw is None or len(raw) < 60:
            return pd.DataFrame()
        return _finalize(_resample_ohlcv(raw, "4h"), interval)
    return pd.DataFrame()

# ---- CBOE CDN: delayed quotes historikal harian publik (mis. _NDX) ----
def fetch_cboe(symbol: str, interval: str) -> pd.DataFrame:
    if interval != "1d":
        return pd.DataFrame()  # kanal historikal CBOE ini hanya daily
    url = f"https://cdn.cboe.com/api/global/delayed_quotes/charts/historical/{symbol}.json"
    try:
        r = requests.get(url, timeout=HTTP_TIMEOUT,
                         headers={"User-Agent": "Mozilla/5.0 (signal-bot/3.0)",
                                  "Accept": "application/json"})
        r.raise_for_status()
        data = r.json()
        rows = (data.get("data") or {}).get("chart") or []
        if len(rows) < 60:
            log.warning(f"CBOE {symbol}: hanya {len(rows)} bar chart (<60)")
            return pd.DataFrame()
        df = pd.DataFrame(rows)
        needed = {"dateTime", "open", "high", "low", "close"}
        if not needed.issubset(df.columns):
            log.warning(f"CBOE {symbol}: kolom tak lengkap ({list(df.columns)})")
            return pd.DataFrame()
        df = df.rename(columns={"dateTime": "t"})
        df["t"] = pd.to_datetime(df["t"]).dt.tz_localize("UTC")
        df = df.set_index("t")
        keep = ["open", "high", "low", "close"] + (["volume"] if "volume" in df.columns else [])
        df = df[keep].apply(pd.to_numeric, errors="coerce")
        if "volume" not in df.columns:
            df["volume"] = 1.0
        log.info(f"CBOE {symbol}: {len(df)} bar daily OK")
        return _finalize(df, interval)
    except Exception as e:
        log.warning(f"CBOE gagal {symbol}: {e}")
        return pd.DataFrame()

# ---- Stooq: CSV harian publik (indeks ^ndx, xauusd, dsb.) ----
STOOQ_SYMBOL_CANDIDATES = {"^ndx": ["^ndx", "^ndq"], "xauusd": ["xauusd"]}

def fetch_stooq(symbol: str, interval: str) -> pd.DataFrame:
    if interval != "1d":
        return pd.DataFrame()  # stooq hanya menyediakan daily di endpoint CSV publik
    from io import StringIO
    for cand in STOOQ_SYMBOL_CANDIDATES.get(symbol, [symbol]):
        url = "https://stooq.com/q/d/l/"
        try:
            r = requests.get(url, params={"s": cand, "i": "d"},
                             timeout=HTTP_TIMEOUT,
                             headers={"User-Agent": "Mozilla/5.0 (signal-bot/3.0)"})
            r.raise_for_status()
            body = r.text or ""
            head = body.strip()[:120]
            if not body or head.lower().startswith("no data") or body.lstrip().startswith("<"):
                log.warning(f"Stooq {cand}: respons tidak usable (head={head!r})")
                continue
            df = pd.read_csv(StringIO(body))
            if "Date" not in df.columns:
                log.warning(f"Stooq {cand}: kolom Date tidak ada (kolom={list(df.columns)})")
                continue
            if len(df) < 60:
                log.warning(f"Stooq {cand}: hanya {len(df)} bar (<60)")
                continue
            df = df.rename(columns={"Date": "t", "Open": "open", "High": "high",
                                    "Low": "low", "Close": "close", "Volume": "volume"})
            df["t"] = pd.to_datetime(df["t"], utc=True)
            df = df.set_index("t")
            keep = ["open", "high", "low", "close"] + (["volume"] if "volume" in df.columns else [])
            df = df[keep].apply(pd.to_numeric, errors="coerce")
            if "volume" not in df.columns:
                df["volume"] = 1.0
            log.info(f"Stooq {cand}: {len(df)} bar daily OK")
            return _finalize(df, interval)
        except Exception as e:
            log.warning(f"Stooq gagal {cand}: {e}")
    return pd.DataFrame()

FETCHERS = {"kraken": fetch_kraken, "coinbase": fetch_coinbase, "stooq": fetch_stooq,
            "cboe": fetch_cboe}

def fetch_ohlcv(inst_name: str, interval: str) -> pd.DataFrame:
    """Rantai failover multi-sumber + pemetaan interval per instrumen."""
    cfg = INSTRUMENTS[inst_name]
    if cfg.get("daily_only") and interval != "1d":
        log.info(f"[{inst_name}] interval {interval} tidak tersedia dari sumber gratis; skip.")
        return pd.DataFrame()
    eff_interval = cfg.get("interval_overrides", {}).get(interval, interval)
    for kind, symbol in cfg["sources"]:
        df = FETCHERS[kind](symbol, eff_interval)
        if len(df) >= 60:
            log.info(f"[{inst_name}] data dari sumber {kind}:{symbol} ({eff_interval})")
            return df
    return pd.DataFrame()

def apply_calibration(df: pd.DataFrame, inst_name: str) -> pd.DataFrame:
    cfg = INSTRUMENTS[inst_name]
    if df is None or df.empty or not {"open", "high", "low", "close"}.issubset(df.columns):
        return pd.DataFrame()
    out = df.copy()
    for col in ["open", "high", "low", "close"]:
        out[col] = out[col] * cfg["multiplier"] + cfg["offset"]
    return out

# ============================================================================
# ANALISIS & SINYAL
# ============================================================================
def evaluate_signal(inst_name: str, mode: str, df_exec: pd.DataFrame, df_conf: pd.DataFrame) -> dict:
    """Return dict sinyal lengkap, atau {'action': 'NO_SIGNAL', 'reason': ...}."""
    p = MODE_PARAMS[mode]
    if len(df_exec) < 80 or len(df_conf) < 60:
        return {"action": "NO_SIGNAL", "reason": "INSUFFICIENT_DATA"}

    ex, cf = df_exec, df_conf
    ex_atr = float(atr(ex).iloc[-1] + EPS)
    ex_atr_pct = ex_atr / (float(ex["close"].iloc[-1]) + EPS)
    atr_med_pct = float((atr(ex) / (ex["close"] + EPS)).rolling(50).median().iloc[-1] + EPS)
    z = float(rolling_zscore(ex["close"], 20).iloc[-1])
    r = float(rsi(ex["close"]).iloc[-1])
    a = float(adx(ex).iloc[-1])
    a_conf = float(adx(cf).iloc[-1])
    vol_last = float(ex["volume"].iloc[-1])
    vol_sma = float(ex["volume"].rolling(20).mean().iloc[-1] + EPS)
    vol_ok = vol_last >= 1.15 * vol_sma

    struct = structure_state(ex)
    struct_conf = structure_state(cf)
    ema_fast_ex = float(ema(ex["close"], 20).iloc[-1])
    ema_slow_ex = float(ema(ex["close"], 50).iloc[-1])
    ema_fast_cf = float(ema(cf["close"], 20).iloc[-1])
    ema_slow_cf = float(ema(cf["close"], 50).iloc[-1])

    # ---- Blok 1: Struktur (bobot 30) ----
    s1 = 30 if struct["dir"] in (1, -1) else 0
    # ---- Blok 2: MTF (bobot 20) ----
    ex_bull = ema_fast_ex > ema_slow_ex
    cf_bull = ema_fast_cf > ema_slow_cf
    s2 = 20 if (ex_bull == cf_bull and struct_conf["dir"] in (struct["dir"], 0) and struct["dir"] != 0) else 0
    direction = None
    if s1 > 0 and s2 > 0:
        direction = "BUY" if struct["dir"] == 1 else "SELL"
    if direction is None:
        return {"action": "NO_SIGNAL", "reason": f"STRUKTUR/MTF_GAGAL ({struct['event']}/{struct_conf['event']})"}

    bull = direction == "BUY"
    # ---- Blok 3: Momentum (15) ----
    s3 = 0
    if bull and 50.0 <= r <= 72.0: s3 = 15
    if (not bull) and 28.0 <= r <= 50.0: s3 = 15
    last_c = ex.iloc[-1]
    body = abs(last_c["close"] - last_c["open"])
    rng = (last_c["high"] - last_c["low"]) + EPS
    body_ok = (body / rng) >= 0.45 and ((last_c["close"] > last_c["open"]) == bull)
    if s3 > 0 and body_ok:
        s3 = 15
    elif s3 > 0:
        s3 = 8  # momentum ada tapi candle lemah
    # ---- Blok 4: Volume proxy (10) ----
    s4 = 10 if vol_ok else 4
    # ---- Blok 5: Z-Score (15) ----
    s5 = 0
    if bull and 0.2 <= z <= 2.2: s5 = 15
    if (not bull) and -2.2 <= z <= -0.2: s5 = 15
    # ---- Blok 6: ATR regime (10) ----
    s6 = 0
    regime = "TREND"
    if a_conf < (18 if mode == "SCALPING" else 20):
        regime = "RANGE"
    elif ex_atr_pct > 2.2 * atr_med_pct:
        regime = "VOLATILE"
    if 0.7 * atr_med_pct <= ex_atr_pct <= 2.2 * atr_med_pct and regime != "RANGE":
        s6 = 10

    score = s1 + s2 + s3 + s4 + s5 + s6
    # Bonus wick/fakeout (liquidity sweep) non-menghambat: +5 di luar 100
    sweep_bonus = 0
    prev_c = ex.iloc[-2]
    rh, rl = struct.get("recent_high", 0.0), struct.get("recent_low", 0.0)
    if bull and prev_c["low"] < rl <= prev_c["close"] and last_c["close"] > rl:
        sweep_bonus = 5
    if (not bull) and prev_c["high"] > rh >= prev_c["close"] and last_c["close"] < rh:
        sweep_bonus = 5

    if score < p["score_threshold"]:
        return {"action": "NO_SIGNAL", "reason": f"SKOR {score} < {p['score_threshold']}"}
    if regime == "RANGE" or regime == "VOLATILE":
        return {"action": "NO_SIGNAL", "reason": f"REGIME {regime} DITOLAK"}
    if not body_ok:
        return {"action": "NO_SIGNAL", "reason": "CANDLE_INDECISIVE"}

    # ---- Level harga (urutan tervalidasi) ----
    entry = float(ex["close"].iloc[-1])
    sl_dist = p["sl_atr"] * ex_atr
    if bull:
        sl = entry - sl_dist
        tp1, tp2, tp3 = entry + p["tp1_atr"] * ex_atr, entry + p["tp2_atr"] * ex_atr, entry + p["tp3_atr"] * ex_atr
    else:
        sl = entry + sl_dist
        tp1, tp2, tp3 = entry - p["tp1_atr"] * ex_atr, entry - p["tp2_atr"] * ex_atr, entry - p["tp3_atr"] * ex_atr
    ok = (sl < entry < tp1 < tp2 < tp3) if bull else (sl > entry > tp1 > tp2 > tp3)
    if not ok:
        return {"action": "NO_SIGNAL", "reason": "URUTAN_LEVEL_INVALID"}

    pip = INSTRUMENTS[inst_name]["pip"]
    fmt = lambda x: f"{x:.2f}" if pip >= 0.1 else f"{x:.4f}"
    return {"action": direction, "score": score, "sweep_bonus": sweep_bonus,
            "entry": entry, "sl": sl, "tp1": tp1, "tp2": tp2, "tp3": tp3,
            "regime": "TREND", "adx": a_conf, "atr": ex_atr,
            "reason": "OK",
            "fmt": fmt}

# ============================================================================
# LOT SIZING
# ============================================================================
def calc_lot(inst_name: str, entry: float, sl: float) -> float:
    cfg = INSTRUMENTS[inst_name]
    risk_amount = ACCOUNT_BALANCE * RISK_PER_TRADE
    sl_distance = abs(entry - sl) + EPS
    value_per_lot_per_price = cfg["contract_size"]
    risk_per_lot = sl_distance * value_per_lot_per_price + EPS
    raw = risk_amount / risk_per_lot
    step = cfg["lot_step"]
    lot = max(cfg["min_lot"], round(math.floor(raw / step) * step, 2))
    return lot

# ============================================================================
# SQLITE: STATE, COOLDOWN, ANTI-FLIP-FLOP, TELEGRAM update_id
# ============================================================================
def db_init() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.execute("""CREATE TABLE IF NOT EXISTS signals (
        id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, instrument TEXT, mode TEXT,
        action TEXT, entry REAL, sl REAL, tp1 REAL, tp2 REAL, tp3 REAL, lot REAL,
        score INTEGER, regime TEXT, closed INTEGER DEFAULT 0, result TEXT)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS cooldowns (
        instrument TEXT, mode TEXT, last_signal_ts TEXT, last_action TEXT,
        last_entry REAL, PRIMARY KEY (instrument, mode))""")
    conn.execute("""CREATE TABLE IF NOT EXISTS tg_state (
        key TEXT PRIMARY KEY, value TEXT)""")
    conn.execute("""CREATE TABLE IF NOT EXISTS backtest_meta (
        id INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, instrument TEXT, mode TEXT,
        params TEXT, net_return REAL, max_dd REAL, trades INTEGER, oos_net_return REAL)""")
    return conn

def cooldown_check(conn: sqlite3.Connection, inst: str, mode: str, action: str,
                   entry: float, atr_val: float):
    p = MODE_PARAMS[mode]
    row = conn.execute("SELECT last_signal_ts, last_action, last_entry FROM cooldowns WHERE instrument=? AND mode=?",
                       (inst, mode)).fetchone()
    if not row:
        return True, "OK"
    last_ts, last_action, last_entry = row
    last_dt = datetime.fromisoformat(last_ts)
    mins = (utcnow() - last_dt).total_seconds() / 60.0
    if mins < p["cooldown_minutes"]:
        return False, f"COOLDOWN ({p['cooldown_minutes'] - mins:.0f}m tersisa)"
    if action != last_action and mins < p["flipflop_minutes"]:
        if entry is not None and last_entry and abs(entry - last_entry) / (atr_val + EPS) < 1.0:
            return False, "FLIPFLOP_BLOCK"
    if last_entry and abs(entry - last_entry) > p["entry_zone_atr"] * (atr_val + EPS) and mins < 2 * p["cooldown_minutes"]:
        return False, "ENTRY_ZONA_TERLANJUR"
    return True, "OK"

def cooldown_update(conn: sqlite3.Connection, inst: str, mode: str, action: str, entry: float):
    conn.execute("""INSERT INTO cooldowns (instrument, mode, last_signal_ts, last_action, last_entry)
                    VALUES (?,?,?,?,?)
                    ON CONFLICT(instrument, mode) DO UPDATE SET last_signal_ts=?, last_action=?, last_entry=?""",
                 (inst, mode, utcnow().isoformat(), action, entry,
                  utcnow().isoformat(), action, entry))
    conn.commit()

def tg_get_last_update_id(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT value FROM tg_state WHERE key='last_update_id'").fetchone()
    return int(row[0]) if row else 0

def tg_set_last_update_id(conn: sqlite3.Connection, uid: int):
    conn.execute("""INSERT INTO tg_state (key, value) VALUES ('last_update_id', ?)
                    ON CONFLICT(key) DO UPDATE SET value=?""", (str(uid), str(uid)))
    conn.commit()

# ============================================================================
# TELEGRAM + DISCORD
# ============================================================================
def send_message(text: str, max_retries: int = 4) -> bool:
    ok_any = False
    if TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID:
        url = f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/sendMessage"
        for attempt in range(max_retries):
            try:
                r = requests.post(url, json={"chat_id": TELEGRAM_CHAT_ID, "text": text,
                                             "parse_mode": "HTML", "disable_web_page_preview": True},
                                  timeout=15)
                if r.status_code == 200:
                    ok_any = True
                    break
                log.warning(f"Telegram HTTP {r.status_code}, retry {attempt + 1}")
            except Exception as e:
                log.warning(f"Telegram error: {e}, retry {attempt + 1}")
            time.sleep(2 ** attempt)
    if DISCORD_WEBHOOK_URL:
        for attempt in range(max_retries):
            try:
                r = requests.post(DISCORD_WEBHOOK_URL, json={"content": text}, timeout=15)
                if r.status_code in (200, 204):
                    ok_any = True
                    break
            except Exception as e:
                log.warning(f"Discord error: {e}")
            time.sleep(2 ** attempt)
    return ok_any

def report_error_to_telegram(context: str, err: Exception):
    tb = traceback.format_exc(limit=4)
    send_message(f"⚠️ <b>BOT ERROR</b> ({context})\n<code>{type(err).__name__}: {err}\n{tb[-600:]}</code>")

# ============================================================================
# BACKTEST + GRID SEARCH + PLOT
# ============================================================================
def run_backtest(inst_name: str, mode: str, df: pd.DataFrame, score_thr: int,
                 sl_mult: float, tp2_mult: float) -> dict:
    """Simulasi bar-per-bar: entry saat skor konfirmasi, exit di SL/TP,
    dengan spread + slippage simulasi. SL diprioritaskan saat dual-touch."""
    p = MODE_PARAMS[mode]
    if len(df) < 150:
        return {"error": "INSUFFICIENT_DATA"}
    spreads = SPREAD_ATR_FRACTION * (atr(df) + EPS).values
    slip = SLIPPAGE_ATR_FRACTION * (atr(df) + EPS).values
    trades, equity, peak, max_dd = [], 0.0, 0.0, 0.0
    cooldown_until = -1
    bar_step = max(1, interval_to_minutes(MODE_PARAMS[mode]["interval"]) // 15)
    for i in range(80, len(df) - 5):
        if i < cooldown_until:
            continue
        sub = df.iloc[:i + 1]
        sig = evaluate_signal(inst_name, mode, sub, df.iloc[max(0, i - 400):i + 1])
        if sig.get("action") not in ("BUY", "SELL") or sig["score"] < score_thr:
            continue
        direction = sig["action"]
        a = sig["atr"]
        entry = sig["entry"] + (slip[i] if direction == "BUY" else -slip[i])
        sl_dist = sl_mult * a
        if direction == "BUY":
            sl, tp1 = entry - sl_dist, entry + p["tp1_atr"] * a
            tp2, tp3 = entry + tp2_mult * a, entry + p["tp3_atr"] * a
        else:
            sl, tp1 = entry + sl_dist, entry - p["tp1_atr"] * a
            tp2, tp3 = entry - tp2_mult * a, entry - p["tp3_atr"] * a
        lot = calc_lot(inst_name, entry, sl)
        result, r_mult = None, 0.0
        for j in range(i + 1, min(i + 120, len(df))):
            hi, lo = df["high"].iloc[j], df["low"].iloc[j]
            hit_sl = lo <= sl if direction == "BUY" else hi >= sl
            hit_tp1 = hi >= tp1 if direction == "BUY" else lo <= tp1
            hit_tp2 = hi >= tp2 if direction == "BUY" else lo <= tp2
            hit_tp3 = hi >= tp3 if direction == "BUY" else lo <= tp3
            if hit_sl:
                result, r_mult = "SL", -1.0
                break
            if hit_tp3: result, r_mult = "TP3", 2.5
            elif hit_tp2: result, r_mult = "TP2", 1.33
            elif hit_tp1: result, r_mult = "TP1", 0.75
            if result:
                break
        if result is None:
            exit_price = df["close"].iloc[min(i + 119, len(df) - 1)]
            pnl_price = (exit_price - entry) if direction == "BUY" else (entry - exit_price)
            result, r_mult = "TIME", pnl_price / (sl_dist + EPS)
        cost = spreads[i]
        pnl = r_mult * (sl_dist * INSTRUMENTS[inst_name]["contract_size"]) * lot - cost * lot
        equity += pnl
        peak = max(peak, equity)
        max_dd = min(max_dd, equity - peak)
        trades.append({"pnl": pnl, "result": result, "r": r_mult})
        cooldown_until = i + max(3, 15 // max(1, bar_step))
    if not trades:
        return {"error": "NO_TRADES", "trades": 0}
    wins = [t for t in trades if t["pnl"] > 0]
    rs = np.array([t["r"] for t in trades])
    pnls = np.array([t["pnl"] for t in trades])
    return {"trades": len(trades),
            "net_return_pct": 100.0 * equity / (ACCOUNT_BALANCE + EPS),
            "winrate_pct": 100.0 * len(wins) / len(trades),
            "profit_factor": float(pnls[pnls > 0].sum() / (abs(pnls[pnls < 0].sum()) + EPS)),
            "max_dd_pct": 100.0 * abs(max_dd) / (ACCOUNT_BALANCE + EPS),
            "avg_r": float(rs.mean()), "equity_curve": np.cumsum(pnls).tolist()}

def grid_search(inst_name: str, mode: str, df: pd.DataFrame) -> dict:
    """Grid berpenalti drawdown + konsistensi, dengan split in-sample/out-of-sample 70/30."""
    n = len(df)
    split = int(n * 0.7)
    df_is, df_oos = df.iloc[:split], df.iloc[split - 80:]
    best = None
    for thr in GRID_SEARCH_PARAMS["score_thresholds"]:
        for slm in GRID_SEARCH_PARAMS["sl_multipliers"]:
            for t2m in GRID_SEARCH_PARAMS["tp2_multipliers"]:
                r_is = run_backtest(inst_name, mode, df_is, thr, slm, t2m)
                if "error" in r_is or r_is["trades"] < 8:
                    continue
                penalty = 0.5 * r_is["max_dd_pct"] + 0.2 * (100.0 - r_is["winrate_pct"]) / 10.0
                score = r_is["net_return_pct"] - penalty
                if best is None or score > best["score"]:
                    best = {"score": score, "thr": thr, "sl": slm, "tp2": t2m, "is": r_is}
    if best is None:
        return {"error": "NO_FEASIBLE_PARAMS", "fallback": "DEFAULT_CONFIG"}
    r_oos = run_backtest(inst_name, mode, df_oos, best["thr"], best["sl"], best["tp2"])
    best["oos"] = r_oos if "error" not in r_oos else {"error": r_oos["error"]}
    oos_ok = (isinstance(best.get("oos"), dict) and
              best["oos"].get("net_return_pct", -1e9) > 0)
    best["adopted"] = bool(oos_ok)
    conn = db_init()
    conn.execute("""INSERT INTO backtest_meta (ts, instrument, mode, params, net_return, max_dd, trades, oos_net_return)
                    VALUES (?,?,?,?,?,?,?,?)""",
                 (utcnow().isoformat(), inst_name, mode,
                  json.dumps({k: best[k] for k in ("thr", "sl", "tp2")}),
                  best["is"]["net_return_pct"], best["is"]["max_dd_pct"],
                  best["is"]["trades"],
                  best["oos"].get("net_return_pct") if isinstance(best.get("oos"), dict) else None))
    conn.commit(); conn.close()
    return best

def plot_performance(results: dict):
    plt.figure(figsize=(10, 5))
    plotted = False
    for key, res in results.items():
        if isinstance(res, dict) and "is" in res and "equity_curve" in res["is"]:
            plt.plot(res["is"]["equity_curve"], label=key)
            plotted = True
    if not plotted:
        plt.plot([0, 1], [0, 0], label="NO_BACKTEST_DATA")
    plt.title("Backtest Equity (dengan spread & slippage simulasi)")
    plt.xlabel("Trade #"); plt.ylabel("Equity (unit mata uang akun)")
    plt.legend(); plt.grid(True, alpha=0.3)
    plt.tight_layout(); plt.savefig(PLOT_PATH, dpi=110); plt.close()

def forensic_audit_log(conn: sqlite3.Connection):
    log.info("=== FORENSIC AUDIT LOG ===")
    for row in conn.execute("""SELECT ts, instrument, mode, action, entry, sl, score, result
                               FROM signals ORDER BY id DESC LIMIT 20"""):
        log.info(f"SIGNAL {row}")

# ============================================================================
# TELEGRAM /CHECK
# ============================================================================
def handle_telegram_commands(conn: sqlite3.Connection, status_summary: str):
    if not (TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID):
        return
    last_id = tg_get_last_update_id(conn)
    try:
        r = requests.get(f"https://api.telegram.org/bot{TELEGRAM_BOT_TOKEN}/getUpdates",
                         params={"offset": last_id + 1, "timeout": 0}, timeout=15)
        data = r.json()
    except Exception as e:
        log.warning(f"getUpdates gagal: {e}")
        return
    for upd in data.get("result", []):
        uid = upd["update_id"]
        msg = upd.get("message") or {}
        chat_id = str(msg.get("chat", {}).get("id", ""))
        text = (msg.get("text") or "").strip()
        if chat_id == str(TELEGRAM_CHAT_ID) and text.startswith("/check"):
            send_message(f"📊 <b>STATUS BOT</b>\n🕒 {utcnow().strftime('%H:%M UTC')}\n\n{status_summary}")
        tg_set_last_update_id(conn, uid)

# ============================================================================
# MAIN
# ============================================================================
def run_signal_for(inst_name: str, mode: str, conn: sqlite3.Connection) -> str:
    cfg, p = INSTRUMENTS[inst_name], MODE_PARAMS[mode]
    df_exec = apply_calibration(fetch_ohlcv(inst_name, p["interval"]), inst_name)
    df_conf = apply_calibration(fetch_ohlcv(inst_name, p["confirm_interval"]), inst_name)
    if len(df_exec) < 80:
        log.info(f"[{inst_name}/{mode}] INSUFFICIENT_DATA")
        return "DATA_UNAVAILABLE"
    # Sesi untuk NAS100
    if "session_utc" in cfg:
        h = utcnow().hour
        s0, s1 = cfg["session_utc"]
        if not (s0 - 1 <= h < s1):
            return "NO_SIGNAL_OUTSIDE_SESSION"
    sig = evaluate_signal(inst_name, mode, df_exec, df_conf)
    if sig["action"] == "NO_SIGNAL":
        log.info(f"[{inst_name}/{mode}] NO_SIGNAL: {sig['reason']}")
        return f"NO_SIGNAL ({sig['reason']})"
    allowed, why = cooldown_check(conn, inst_name, mode, sig["action"], sig["entry"], sig["atr"])
    if not allowed:
        log.info(f"[{inst_name}/{mode}] diblokir: {why}")
        return f"BLOCKED ({why})"
    lot = calc_lot(inst_name, sig["entry"], sig["sl"])
    f = sig["fmt"]
    now_s = utcnow().strftime("%H:%M UTC")
    msg = (f"⚡ <b>{inst_name} | {'SCALP' if mode == 'SCALPING' else 'SWING'} | {sig['action']}</b>\n"
           f"🎯 Entry: <code>{f(sig['entry'])}</code> | 🛑 SL: <code>{f(sig['sl'])}</code>\n"
           f"✅ TP1: <code>{f(sig['tp1'])}</code> | TP2: <code>{f(sig['tp2'])}</code> | TP3: <code>{f(sig['tp3'])}</code>\n"
           f"📐 Lot: <code>{lot:.2f}</code> | Skor: <code>{sig['score']}/100</code> | Regime: <code>TREND</code>\n"
           f"🔄 Trail: Aktif @ TP1 (BE) | 🕒 <code>{now_s}</code>\n"
           f"ADX MTF: <code>{sig['adx']:.1f}</code>")
    if sig["sweep_bonus"]:
        msg += "\n💧 LiqSweep: OK"
    sent = send_message(msg)
    conn.execute("""INSERT INTO signals (ts, instrument, mode, action, entry, sl, tp1, tp2, tp3,
                    lot, score, regime) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                 (utcnow().isoformat(), inst_name, mode, sig["action"], sig["entry"], sig["sl"],
                  sig["tp1"], sig["tp2"], sig["tp3"], lot, sig["score"], "TREND"))
    cooldown_update(conn, inst_name, mode, sig["action"], sig["entry"])
    conn.commit()
    log.info(f"[{inst_name}/{mode}] sinyal {sig['action']} dikirim={sent}")
    return f"{sig['action']} skor {sig['score']}"

def main():
    if not (TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID):
        log.warning("TELEGRAM_BOT_TOKEN/TELEGRAM_CHAT_ID tidak diset: notifikasi dinonaktifkan.")
    conn = db_init()
    status_lines = []
    backtest_results = {}
    for inst in INSTRUMENTS:
        for mode in ("SCALPING", "SWING"):
            try:
                status_lines.append(f"{inst} [{mode}]: {run_signal_for(inst, mode, conn)}")
            except Exception as e:
                log.error(f"{inst}/{mode} gagal: {e}")
                report_error_to_telegram(f"{inst}/{mode}", e)
                status_lines.append(f"{inst} [{mode}]: ERROR ({type(e).__name__})")
    try:
        # Backtest ringan hanya SWING untuk hemat runtime Actions (data 4h/1d cukup)
        for inst in INSTRUMENTS:
            if INSTRUMENTS[inst].get("daily_only"):
                continue  # backtest SWING NAS100 dijalankan di kanal 1d terpisah di bawah
            df = apply_calibration(fetch_ohlcv(inst, "4h"), inst)
            if len(df) >= 150:
                res = grid_search(inst, "SWING", df)
                backtest_results[f"{inst}/SWING"] = res
                if isinstance(res, dict) and "is" in res:
                    status_lines.append(f"{inst} SWING backtest: {res['is']['trades']} trades, "
                                        f"PF {res['is']['profit_factor']:.2f}, DD {res['is']['max_dd_pct']:.1f}% "
                                        f"(OOS {'OK' if res.get('adopted') else 'GAGAL->default'})")
        plot_performance(backtest_results)
    except Exception as e:
        log.error(f"backtest gagal: {e}")
        report_error_to_telegram("backtest", e)
    try:
        handle_telegram_commands(conn, "\n".join(status_lines))
    except Exception as e:
        log.error(f"/check handler gagal: {e}")
    try:
        forensic_audit_log(conn)
    finally:
        conn.close()

if __name__ == "__main__":
    main()
