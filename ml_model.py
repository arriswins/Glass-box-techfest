"""Leakage-aware, advisory supervised market-risk model. Local trusted artifacts only."""
from __future__ import annotations
import json
import math
from pathlib import Path
from functools import lru_cache
import numpy as np
import pandas as pd
import sklearn
import joblib

ROOT = Path(__file__).resolve().parent
ARTIFACTS = ROOT / "ml_artifacts"
FEATURES = ["ret_1_pct","ret_3_pct","ret_12_pct","range_pct","body_pct",
            "vol_3_pct","vol_12_pct","vol_20_pct","vol_48_pct",
            "range_mean_3_pct","range_mean_12_pct","range_mean_48_pct",
            "past_excursion_3_pct","volume_ratio_12","volume_ratio_48",
            "ema_gap_pct","rsi_14","hour_sin","hour_cos"]
TARGET = "future_excursion_pct"
HORIZON = 3
LOOKBACK = 48
TIMEFRAMES = {"1m":60,"3m":180,"5m":300,"15m":900,"30m":1800,"1h":3600,"2h":7200,"4h":14400,"1d":86400}

def normalize(data):
    """Normalize processed candle CSV or API rows, without interpolating gaps."""
    d = pd.DataFrame(data).copy()
    d.columns = [str(col).strip().lower() for col in d.columns]
    if "time" not in d and "timestamp" in d:
        d = d.rename(columns={"timestamp":"time"})
    required = ["time","open","high","low","close","volume"]
    if not set(required).issubset(d.columns):
        raise ValueError("CSV requires time (or timestamp), open, high, low, close, volume. Aggregate raw trades first.")
    d = d[required].copy()
    numeric = pd.to_numeric(d.time, errors="coerce")
    if numeric.notna().all():
        magnitude = float(numeric.abs().median())
        d["time"] = (numeric / (1e9 if magnitude>1e17 else 1e6 if magnitude>1e14 else 1e3 if magnitude>1e11 else 1)).astype("int64")
    else:
        times = pd.to_datetime(d.time, utc=True, errors="raise")
        d["time"] = times.astype("int64") // (1_000_000_000 if times.dtype.unit=="ns" else 1_000_000 if times.dtype.unit=="us" else 1000 if times.dtype.unit=="ms" else 1)
    for c in required[1:]:
        d[c] = pd.to_numeric(d[c], errors="raise")
    if not np.isfinite(d[required].to_numpy(dtype=float)).all():
        raise ValueError("Non-finite candle values")
    if ((d[["open","high","low","close"]] <= 0).any(axis=1) | (d.volume < 0) |
        (d.high < d[["open","low","close"]].max(axis=1)) |
        (d.low > d[["open","high","close"]].min(axis=1))).any():
        raise ValueError("Invalid OHLCV rows")
    d = d.drop_duplicates().sort_values("time")
    if d.time.duplicated().any():
        raise ValueError("Conflicting duplicate candle timestamps")
    return d.reset_index(drop=True)

def make_features(data, step, labeled=False):
    d = normalize(data)
    c = d.close
    ret = np.log(c).diff()*100
    rng = (d.high-d.low)/c*100
    out = pd.DataFrame({"time":d.time,"close":c,
        "ret_1_pct":ret,"ret_3_pct":np.log(c/c.shift(3))*100,"ret_12_pct":np.log(c/c.shift(12))*100,
        "range_pct":rng,"body_pct":(c-d.open)/d.open*100})
    for w in (3,12,20,48):
        out[f"vol_{w}_pct"] = ret.rolling(w).std(ddof=0)
    for w in (3,12,48):
        out[f"range_mean_{w}_pct"] = rng.rolling(w).mean()
    anchor = c.shift(3)
    out["past_excursion_3_pct"] = np.maximum(d.high.rolling(3).max()-anchor,anchor-d.low.rolling(3).min()).clip(lower=0)/anchor*100
    for w in (12,48):
        out[f"volume_ratio_{w}"] = d.volume/(d.volume.rolling(w).mean()+1e-12)
    # Finite-window EMA and RSI: live and training use identical trailing history.
    weights=np.power(1-2/21,np.arange(47,-1,-1));weights/=weights.sum()
    ema=c.rolling(48).apply(lambda a: np.dot(a,weights),raw=True)
    out["ema_gap_pct"] = (c/ema-1)*100
    diff=c.diff()
    up=diff.clip(lower=0).rolling(14).mean()
    down=(-diff.clip(upper=0)).rolling(14).mean()
    out["rsi_14"] = (100*up/(up+down)).where((up+down)>0,50)
    hour = (d.time % 86400)/86400*2*np.pi
    out["hour_sin"],out["hour_cos"] = np.sin(hour),np.cos(hour)
    # Reject rows spanning a missing candle; do not silently bridge gaps.
    contiguous=d.time.diff().eq(step).rolling(LOOKBACK).sum().eq(LOOKBACK)
    if labeled:
        high=pd.concat([d.high.shift(-i) for i in range(1,HORIZON+1)],axis=1).max(axis=1,skipna=False)
        low=pd.concat([d.low.shift(-i) for i in range(1,HORIZON+1)],axis=1).min(axis=1,skipna=False)
        out[TARGET]=np.maximum(high-c,c-low).clip(lower=0)/c*100
        out["target_end_time"]=d.time.shift(-HORIZON)
        contiguous &= (out.target_end_time-d.time).eq(step*HORIZON)
        for i in range(1,HORIZON+1):
            contiguous &= (d.time.shift(-i)-d.time).eq(step*i)
    return out.loc[contiguous].replace([np.inf,-np.inf],np.nan).dropna().reset_index(drop=True)

class PersistenceRegressor:
    """Naive market risk baseline: replay most recent three-bar excursion."""
    def fit(self,X,y): return self
    def predict(self,X): return np.asarray(X)[:,FEATURES.index("past_excursion_3_pct")]

def artifact_dir(symbol, timeframe):
    if not symbol or len(symbol)>80 or not all(c.isalnum() or c in "-_" for c in symbol) or timeframe not in TIMEFRAMES:
        raise ValueError("Invalid model scope")
    return ARTIFACTS/f"{symbol}_{timeframe}"

def metadata(symbol,timeframe):
    path=artifact_dir(symbol,timeframe)/"metadata.json"
    if not path.is_file():return None
    m=json.loads(path.read_text(encoding="utf-8"))
    if m.get("symbol")!=symbol or m.get("timeframe")!=timeframe or m.get("features")!=FEATURES or m.get("horizon_bars")!=HORIZON:
        raise ValueError("Artifact schema/scope mismatch")
    return m

@lru_cache(maxsize=8)
def _load(path,mtime,version):
    # Only load files generated locally by train_ml.py or supplied in this project.
    return joblib.load(path)

def predict_risk(bars,symbol,timeframe):
    """Live inference only; no refit and no authority to place or block an order."""
    try:
        m=metadata(symbol,timeframe)
        if not m:return {"state":"NOT_TRAINED","reason":"No supervised artifact for this exact symbol/timeframe."}
        if m["source"]!="delta_india_api" and m["source"]!="user_provided_csv":
            return {"state":"NOT_TRAINED","reason":"Only real-data artifacts may be used."}
        if m["sklearn_version"]!=sklearn.__version__:
            return {"state":"UNAVAILABLE","reason":"scikit-learn version differs from training. Retrain with current environment."}
        rows=make_features(bars,TIMEFRAMES[timeframe])
        if rows.empty or int(rows.iloc[-1].time)!=int(bars[-1]["time"]):
            return {"state":"UNAVAILABLE","reason":"Need 49 contiguous completed candles."}
        # Prevent replay of a trained model into a time before its final training/validation cutoff.
        if int(rows.iloc[-1].time)<=m["fit_label_end_time"]:
            return {"state":"UNAVAILABLE","reason":"Candle is within model fitting period."}
        path=artifact_dir(symbol,timeframe)/"model.joblib"
        model=_load(str(path),path.stat().st_mtime_ns,m["sklearn_version"])
        value=max(0,float(model.predict(rows[FEATURES].tail(1).to_numpy())[0]))
        if not math.isfinite(value):raise ValueError("Nonfinite prediction")
        close=float(rows.iloc[-1].close)
        return {"state":"ADVISORY","model":m["selected_model"],"predicted_excursion_pct":round(value,4),
                "estimated_price_excursion_usd":round(close*value/100,4),"reference_close":close,
                "horizon_minutes":TIMEFRAMES[timeframe]*HORIZON/60,
                "as_of_candle":int(rows.iloc[-1].time),"test_r2":m["selected_test"]["r2"],
                "test_mae_pct":m["selected_test"]["mae"],"trained_through":m["fit_label_end_utc"],
                "reason":"Estimated largest absolute price excursion over the next three candles, not a direction, confidence interval, or guaranteed loss limit. Advisory only."}
    except Exception as e:
        return {"state":"UNAVAILABLE","reason":"Supervised model unavailable ("+type(e).__name__+"). Existing deterministic and anomaly safeguards continue."}
