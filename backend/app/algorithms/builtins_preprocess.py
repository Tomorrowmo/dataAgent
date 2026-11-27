"""Preprocessing / transform algorithms."""

from __future__ import annotations

from typing import Any, Dict, List, Optional

import numpy as np
import pandas as pd

from .registry import AlgorithmSpec, register_builtin


def _numeric_cols(df: pd.DataFrame, columns: Optional[List[str]]) -> List[str]:
    if columns:
        return columns
    return [c for c in df.columns if pd.api.types.is_numeric_dtype(df[c])]


# ---------------------------------------------------------------- normalize
def _normalize(
    df: pd.DataFrame,
    *,
    columns: Optional[List[str]] = None,
    method: str = "minmax",
) -> pd.DataFrame:
    """method: minmax | zscore | maxabs"""
    cols = _numeric_cols(df, columns)
    out = df.copy()
    for c in cols:
        s = df[c].astype(float)
        if method == "minmax":
            lo, hi = s.min(), s.max()
            rng = hi - lo
            out[c] = (s - lo) / rng if rng else 0.0
        elif method == "zscore":
            mu, sd = s.mean(), s.std(ddof=0)
            out[c] = (s - mu) / sd if sd else 0.0
        elif method == "maxabs":
            mx = s.abs().max()
            out[c] = s / mx if mx else 0.0
        else:
            raise ValueError(f"unknown method '{method}'")
    return out


register_builtin(
    AlgorithmSpec(
        slug="normalize",
        name="Normalize / scale",
        category="preprocess",
        description="Use when columns have different units/ranges and you need them on the same scale (to compare them, or feed a model) — Min-Max, Z-score, or Max-Abs scaling.",
        params_schema={
            "columns": {"type": "array", "items": "string", "required": False},
            "method": {"type": "string", "enum": ["minmax", "zscore", "maxabs"], "default": "minmax"},
        },
        returns="dataframe",
        tags=["preprocess", "scale"],
    ),
    _normalize,
)


# ---------------------------------------------------------------- fill missing
def _fill_missing(
    df: pd.DataFrame,
    *,
    columns: Optional[List[str]] = None,
    method: str = "linear",
    value: Optional[float] = None,
) -> pd.DataFrame:
    """method: linear | ffill | bfill | mean | median | value"""
    cols = _numeric_cols(df, columns)
    out = df.copy()
    for c in cols:
        s = out[c]
        if method == "linear":
            out[c] = s.interpolate(method="linear", limit_direction="both")
        elif method == "ffill":
            out[c] = s.ffill()
        elif method == "bfill":
            out[c] = s.bfill()
        elif method == "mean":
            out[c] = s.fillna(s.mean())
        elif method == "median":
            out[c] = s.fillna(s.median())
        elif method == "value":
            if value is None:
                raise ValueError("method=value requires the 'value' parameter")
            out[c] = s.fillna(value)
        else:
            raise ValueError(f"unknown method '{method}'")
    return out


register_builtin(
    AlgorithmSpec(
        slug="fill_missing",
        name="Fill missing values",
        category="preprocess",
        description="Use when the data has missing / blank values (gaps, dropped readings) you need to fill in sensibly — linear / ffill / bfill / mean / median / constant imputation.",
        params_schema={
            "columns": {"type": "array", "items": "string", "required": False},
            "method": {
                "type": "string",
                "enum": ["linear", "ffill", "bfill", "mean", "median", "value"],
                "default": "linear",
            },
            "value": {"type": "number", "required": False},
        },
        returns="dataframe",
        tags=["preprocess", "missing", "imputation"],
    ),
    _fill_missing,
)


# ---------------------------------------------------------------- outlier detection
def _outliers(
    df: pd.DataFrame,
    *,
    columns: Optional[List[str]] = None,
    method: str = "iqr",
    iqr_k: float = 1.5,
    z_threshold: float = 3.0,
) -> pd.DataFrame:
    """Add an `<col>_outlier` boolean column for each selected column.

    Methods:
      - iqr    : Tukey's fences (default, robust)
      - zscore : |z| > threshold
      - dixon  : Dixon's Q test for small samples (n in [3, 30])
    """
    cols = _numeric_cols(df, columns)
    out = df.copy()

    def _dixon(values: np.ndarray) -> np.ndarray:
        flags = np.zeros(len(values), dtype=bool)
        n = len(values)
        if n < 3 or n > 30:
            return flags
        # Conservative critical values for Q at 95% confidence, n=3..30
        Q95 = {3: 0.970, 4: 0.829, 5: 0.710, 6: 0.625, 7: 0.568, 8: 0.526, 9: 0.493,
               10: 0.466, 11: 0.444, 12: 0.426, 13: 0.410, 14: 0.396, 15: 0.384,
               16: 0.374, 17: 0.365, 18: 0.356, 19: 0.349, 20: 0.342, 21: 0.337,
               22: 0.331, 23: 0.326, 24: 0.321, 25: 0.317, 26: 0.312, 27: 0.308,
               28: 0.305, 29: 0.301, 30: 0.290}
        crit = Q95.get(n, 0.290)
        order = np.argsort(values)
        sorted_vals = values[order]
        rng = sorted_vals[-1] - sorted_vals[0]
        if rng == 0:
            return flags
        q_low = (sorted_vals[1] - sorted_vals[0]) / rng
        q_high = (sorted_vals[-1] - sorted_vals[-2]) / rng
        if q_low > crit:
            flags[order[0]] = True
        if q_high > crit:
            flags[order[-1]] = True
        return flags

    for c in cols:
        s = out[c].astype(float)
        arr = s.to_numpy()
        if method == "iqr":
            q1, q3 = np.nanpercentile(arr, 25), np.nanpercentile(arr, 75)
            iqr = q3 - q1
            lo, hi = q1 - iqr_k * iqr, q3 + iqr_k * iqr
            out[f"{c}_outlier"] = (arr < lo) | (arr > hi)
        elif method == "zscore":
            mu = np.nanmean(arr)
            sd = np.nanstd(arr)
            z = (arr - mu) / (sd if sd > 0 else 1.0)
            out[f"{c}_outlier"] = np.abs(z) > z_threshold
        elif method == "dixon":
            out[f"{c}_outlier"] = _dixon(arr[~np.isnan(arr)])
            if out[f"{c}_outlier"].dtype != bool:
                out[f"{c}_outlier"] = out[f"{c}_outlier"].astype(bool)
        else:
            raise ValueError(f"unknown method '{method}'")
    return out


register_builtin(
    AlgorithmSpec(
        slug="outlier_detect",
        name="Outlier detection",
        category="preprocess",
        description="Use to find abnormal / bad data points (sensor glitches, recording errors) before they corrupt downstream results — flags outliers per column via Tukey IQR, Z-score, or Dixon's Q-test.",
        params_schema={
            "columns": {"type": "array", "items": "string", "required": False},
            "method": {"type": "string", "enum": ["iqr", "zscore", "dixon"], "default": "iqr"},
            "iqr_k": {"type": "number", "default": 1.5},
            "z_threshold": {"type": "number", "default": 3.0},
        },
        returns="dataframe",
        tags=["preprocess", "outlier", "quality"],
    ),
    _outliers,
)


# ---------------------------------------------------------------- channel check
_TIME_NAMES = {"t", "time", "time_s", "times", "timestamp", "sec", "seconds", "index", "idx", "sample", "frame"}


def _is_axis_column(name: str, s: pd.Series) -> bool:
    """Time / index columns are the x-axis, not channels."""
    if name.strip().lower() in _TIME_NAMES or name.strip().lower().startswith(("time", "t_")):
        return True
    v = s.dropna().to_numpy(dtype=float)
    return len(v) > 2 and bool(np.all(np.diff(v) > 0)) and np.allclose(np.diff(v), np.diff(v).mean(), rtol=1e-3)


def _channel_check(
    df: pd.DataFrame,
    *,
    columns: Optional[List[str]] = None,
    threshold: float = 5.0,
) -> pd.DataFrame:
    """One row per channel: noise, drift, spikes, flat-line and missing data, then
    compare channels with each other — a channel whose noise or drift stands far
    out from the typical channel is flagged. Per-point outlier tests miss exactly
    these faults (a noisy or drifting channel has no single "outlier" sample)."""
    cols = [c for c in _numeric_cols(df, columns) if columns or not _is_axis_column(c, df[c])]
    if not cols:
        raise ValueError("no numeric channel columns to check")
    rows = []
    for c in cols:
        s = df[c].astype(float)
        v = s.dropna().to_numpy()
        n = len(v)
        if n < 3:
            rows.append({"channel": c, "points": n, "missing": int(s.isna().sum())})
            continue
        noise = float(np.std(np.diff(v)) / np.sqrt(2))          # sample-to-sample (high-frequency) noise
        x = np.arange(n, dtype=float)
        slope = float(np.polyfit(x, v, 1)[0])
        drift = slope * (n - 1)                                 # linear change over the record
        med = np.median(v)
        resid = v - pd.Series(v).rolling(7, center=True, min_periods=1).median().to_numpy()
        mad = np.median(np.abs(resid - np.median(resid))) or 1e-12
        span = float(np.percentile(v, 95) - np.percentile(v, 5)) or 1e-12
        # a spike stands out from its neighbours AND is large next to the channel's own range
        spikes = int(np.sum((np.abs(resid) > 8 * 1.4826 * mad) & (np.abs(resid) > 0.25 * span)))
        rows.append({"channel": c, "points": n, "missing": int(s.isna().sum()), "mean": float(np.mean(v)),
                     "std": float(np.std(v)), "noise": noise, "drift": drift, "spikes": spikes,
                     "flat": bool(np.ptp(v) == 0), "_med": med})
    out = pd.DataFrame(rows)

    def robust_z(vals: pd.Series, floor: float) -> pd.Series:
        m = vals.median()
        scale = max(1.4826 * (vals - m).abs().median(), floor, 1e-12)
        return (vals - m) / scale

    # Compare channels on a scale-free footing (each channel's own 5–95 % range),
    # so channels in different units can sit in one table. Cross-channel flags
    # need at least 4 channels — with fewer there is no "typical channel".
    span = []
    for c in out["channel"]:
        v = df[c].astype(float).dropna().to_numpy()
        span.append(float(np.percentile(v, 95) - np.percentile(v, 5)) if len(v) else 0.0)
    span_s = pd.Series(span).replace(0, np.nan)
    out["noise_rel"] = (out["noise"] / span_s).fillna(0.0)
    out["drift_rel"] = (out["drift"] / span_s).fillna(0.0)
    if len(out) >= 4:
        typical = float(out["noise_rel"].median())
        # Floors keep near-identical channels from being flagged over tiny
        # differences: noise must differ by a sizeable fraction of the typical
        # noise, drift by several noise levels.
        out["noise_z"] = robust_z(out["noise_rel"], 0.25 * typical).round(2)
        out["drift_z"] = robust_z(out["drift_rel"], 3.0 * typical).round(2)
    else:
        out["noise_z"] = 0.0
        out["drift_z"] = 0.0
    out = out.drop(columns=["noise_rel", "drift_rel"])
    reasons = []
    for _, r in out.iterrows():
        why = []
        if r.get("flat"):
            why.append("恒定值（可能掉线）")
        if r.get("missing", 0) > 0.05 * max(len(df), 1):
            why.append(f"缺失 {int(r['missing'])} 点")
        if r.get("noise_z", 0) > threshold:
            why.append("噪声明显偏大")
        if abs(r.get("drift_z", 0)) > threshold:
            why.append("存在漂移")
        if r.get("spikes", 0) > max(2, 0.01 * r.get("points", 0)):
            why.append(f"尖峰 {int(r['spikes'])} 个")
        reasons.append("、".join(why))
    out["status"] = ["异常" if w else "正常" for w in reasons]
    out["reason"] = reasons
    out = out.drop(columns=["_med"], errors="ignore")
    for c in ("mean", "std", "noise", "drift"):
        if c in out:
            out[c] = out[c].astype(float).round(6)
    return out


register_builtin(
    AlgorithmSpec(
        slug="channel_check",
        name="Channel check",
        category="preprocess",
        description=(
            "Use to check multi-channel / multi-sensor recordings (测点、通道、传感器) and list the bad channels — "
            "per channel computes noise, drift, spikes, flat-line and missing data, then compares channels with each "
            "other and flags the ones that stand out (噪声大 / 漂移 / 尖峰 / 掉线). Time/index columns are skipped. "
            "Prefer this over outlier_detect when the question is about which channel/sensor is abnormal."
        ),
        params_schema={
            "columns": {"type": "array", "items": "string", "required": False},
            "threshold": {"type": "number", "default": 5.0, "minimum": 1.0},
        },
        returns="dataframe",
        tags=["preprocess", "quality", "channel", "sensor"],
    ),
    _channel_check,
)


# ---------------------------------------------------------------- prep
def _prep(df: pd.DataFrame, *, drop_na: bool = True, drop_dup: bool = True) -> pd.DataFrame:
    out = df.copy()
    if drop_dup:
        out = out.drop_duplicates()
    if drop_na:
        out = out.dropna()
    return out.reset_index(drop=True)


register_builtin(
    AlgorithmSpec(
        slug="data_prep",
        name="Data preparation",
        category="preprocess",
        description="Use to tidy a messy table first — drops duplicate rows and/or rows with missing values, then resets the index.",
        params_schema={
            "drop_na": {"type": "boolean", "default": True},
            "drop_dup": {"type": "boolean", "default": True},
        },
        returns="dataframe",
        tags=["preprocess", "cleaning"],
    ),
    _prep,
)
