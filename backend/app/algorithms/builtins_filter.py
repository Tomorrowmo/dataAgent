"""Filtering & smoothing algorithms."""

from __future__ import annotations

from typing import List, Optional

import numpy as np
import pandas as pd

from .registry import AlgorithmSpec, register_builtin


def _pick_numeric_columns(df: pd.DataFrame, columns: Optional[List[str]]) -> List[str]:
    if columns:
        for c in columns:
            if c not in df.columns:
                raise ValueError(f"column not found: {c}")
        return columns
    return [c for c in df.columns if pd.api.types.is_numeric_dtype(df[c])]


# ---------------------------------------------------------------- moving average
def _moving_average(
    df: pd.DataFrame,
    *,
    columns: Optional[List[str]] = None,
    window: int = 5,
    center: bool = True,
) -> pd.DataFrame:
    cols = _pick_numeric_columns(df, columns)
    out = df.copy()
    for c in cols:
        out[f"{c}_ma{window}"] = df[c].rolling(window=window, center=center, min_periods=1).mean()
    return out


register_builtin(
    AlgorithmSpec(
        slug="moving_average",
        name="Moving average",
        category="filter",
        description="Use to smooth out short-term fluctuations and see the overall trend — the simplest smoother (rolling mean of width N), but it blunts peaks.",
        params_schema={
            "columns": {"type": "array", "items": "string", "required": False},
            "window": {"type": "integer", "default": 5, "minimum": 2},
            "center": {"type": "boolean", "default": True},
        },
        returns="dataframe",
        tags=["filter", "smoothing"],
    ),
    _moving_average,
)


# ---------------------------------------------------------------- median filter
def _median_filter(
    df: pd.DataFrame,
    *,
    columns: Optional[List[str]] = None,
    window: int = 5,
) -> pd.DataFrame:
    cols = _pick_numeric_columns(df, columns)
    out = df.copy()
    for c in cols:
        out[f"{c}_med{window}"] = df[c].rolling(window=window, center=True, min_periods=1).median()
    return out


register_builtin(
    AlgorithmSpec(
        slug="median_filter",
        name="Median filter",
        category="filter",
        description="Use to remove occasional spikes / glitches from a signal without disturbing the rest — a rolling median, robust to outlier spikes that would skew a mean.",
        params_schema={
            "columns": {"type": "array", "items": "string", "required": False},
            "window": {"type": "integer", "default": 5, "minimum": 2},
        },
        returns="dataframe",
        tags=["filter", "robust"],
    ),
    _median_filter,
)


# ---------------------------------------------------------------- gaussian filter
def _gaussian_filter(
    df: pd.DataFrame,
    *,
    columns: Optional[List[str]] = None,
    sigma: float = 2.0,
) -> pd.DataFrame:
    from scipy.ndimage import gaussian_filter1d

    cols = _pick_numeric_columns(df, columns)
    out = df.copy()
    for c in cols:
        arr = df[c].astype(float).to_numpy()
        out[f"{c}_gauss"] = gaussian_filter1d(arr, sigma=sigma, mode="nearest")
    return out


register_builtin(
    AlgorithmSpec(
        slug="gaussian_filter",
        name="Gaussian filter",
        category="filter",
        description="Use to smooth a signal and suppress high-frequency noise while keeping the slow trend — 1-D Gaussian smoothing controlled by σ.",
        params_schema={
            "columns": {"type": "array", "items": "string", "required": False},
            "sigma": {"type": "number", "default": 2.0, "minimum": 0.1},
        },
        returns="dataframe",
        tags=["filter", "smoothing"],
    ),
    _gaussian_filter,
)


# ---------------------------------------------------------------- savgol filter
def _savgol_filter(
    df: pd.DataFrame,
    *,
    columns: Optional[List[str]] = None,
    window_length: int = 11,
    polyorder: int = 3,
) -> pd.DataFrame:
    from scipy.signal import savgol_filter

    if window_length % 2 == 0:
        raise ValueError("window_length must be odd")
    if polyorder >= window_length:
        raise ValueError("polyorder must be < window_length")
    cols = _pick_numeric_columns(df, columns)
    out = df.copy()
    for c in cols:
        arr = df[c].astype(float).to_numpy()
        out[f"{c}_savgol"] = savgol_filter(arr, window_length=window_length, polyorder=polyorder, mode="interp")
    return out


register_builtin(
    AlgorithmSpec(
        slug="savgol_filter",
        name="Savitzky-Golay filter",
        category="filter",
        description="Use to smooth a noisy signal while preserving peak shape and inflection points (better than a moving average) — Savitzky-Golay polynomial least-squares smoothing.",
        params_schema={
            "columns": {"type": "array", "items": "string", "required": False},
            "window_length": {"type": "integer", "default": 11, "minimum": 3, "description": "Must be odd"},
            "polyorder": {"type": "integer", "default": 3, "minimum": 1, "description": "Must be < window_length"},
        },
        returns="dataframe",
        tags=["filter", "smoothing", "savgol"],
    ),
    _savgol_filter,
)


# ---------------------------------------------------------------- butterworth filter
def _butter_filter(
    df: pd.DataFrame,
    *,
    columns: Optional[List[str]] = None,
    cutoff_hz: float = 1.0,
    fs_hz: float = 100.0,
    order: int = 4,
    kind: str = "lowpass",
    bands: Optional[List[List[float]]] = None,
) -> pd.DataFrame:
    """Zero-phase Butterworth. lowpass / highpass use `cutoff_hz`; bandstop /
    bandpass use `bands` = [[lo, hi], ...] in Hz — bandstop removes every band
    (e.g. mains hum: [[45, 55], [145, 155]]), bandpass keeps the first one."""
    from scipy.signal import butter, filtfilt

    if kind not in ("lowpass", "highpass", "bandstop", "bandpass"):
        raise ValueError("kind must be 'lowpass', 'highpass', 'bandstop' or 'bandpass'")
    nyq = 0.5 * fs_hz
    if kind in ("lowpass", "highpass"):
        wn = cutoff_hz / nyq
        if not 0 < wn < 1:
            raise ValueError(f"cutoff/Nyquist ratio out of (0,1) — got {wn}")
        filters = [butter(order, wn, btype=kind)]
    else:
        if not bands:
            raise ValueError("bandstop / bandpass need bands=[[low_hz, high_hz], ...]")
        if isinstance(bands[0], (int, float)):
            bands = [bands]                     # a single [lo, hi]
        use = bands if kind == "bandstop" else bands[:1]
        filters = []
        for lo, hi in use:
            lo, hi = float(lo), float(hi)
            if not 0 < lo < hi < nyq:
                raise ValueError(f"band [{lo}, {hi}] Hz must satisfy 0 < low < high < Nyquist ({nyq} Hz)")
            # band filters double the order; keep the default response comparable
            filters.append(butter(max(1, order // 2), [lo / nyq, hi / nyq], btype=kind))
    cols = _pick_numeric_columns(df, columns)
    out = df.copy()
    for c in cols:
        arr = df[c].astype(float).to_numpy()
        y = arr
        for b, a in filters:
            if len(y) > 3 * max(len(b), len(a)):
                y = filtfilt(b, a, y)
        out[f"{c}_butter"] = y   # too short to filter → passes through unchanged
    return out


register_builtin(
    AlgorithmSpec(
        slug="butterworth_filter",
        name="Butterworth filter",
        category="filter",
        description=(
            "Use to remove noise by frequency when you know the sampling rate — zero-phase Butterworth. "
            "kind=lowpass (kills high-freq noise) / highpass (removes baseline drift) with cutoff_hz; "
            "kind=bandstop with bands=[[45,55],[145,155]] removes narrow bands such as 50 Hz mains hum and its "
            "harmonics (工频干扰); kind=bandpass keeps one band."
        ),
        params_schema={
            "columns": {"type": "array", "items": "string", "required": False},
            "cutoff_hz": {"type": "number", "default": 1.0, "minimum": 0.0001},
            "fs_hz": {"type": "number", "default": 100.0, "minimum": 0.001},
            "order": {"type": "integer", "default": 4, "minimum": 1, "maximum": 10},
            "kind": {"type": "string", "enum": ["lowpass", "highpass", "bandstop", "bandpass"], "default": "lowpass"},
            "bands": {"type": "array", "items": "array", "required": False},
        },
        returns="dataframe",
        tags=["filter", "signal", "butterworth", "notch"],
    ),
    _butter_filter,
)


# ---------------------------------------------------------------- FFT spectrum
def _fft_frequency_analysis(
    df: pd.DataFrame,
    *,
    columns: Optional[List[str]] = None,
    fs_hz: float = 1.0,
    window: str = "hann",
    detrend: bool = True,
) -> pd.DataFrame:
    """Single-sided amplitude spectrum via FFT. Returns frequency_hz + one
    <col>_amplitude column per input signal — used to find dominant
    frequencies / periodic components. `fs_hz` is the sampling rate."""
    cols = _pick_numeric_columns(df, columns)
    if not cols:
        raise ValueError("没有可做 FFT 的数值列")
    if fs_hz <= 0:
        raise ValueError("fs_hz(采样频率)必须 > 0")
    n = len(df)
    if n < 2:
        raise ValueError("做 FFT 至少需要 2 行数据")

    wname = (window or "none").lower()
    win = {
        "none": np.ones(n), "hann": np.hanning(n),
        "hamming": np.hamming(n), "blackman": np.blackman(n),
    }.get(wname)
    if win is None:
        raise ValueError("window 必须是 none / hann / hamming / blackman 之一")
    coherent_gain = float(win.mean()) or 1.0

    freqs = np.fft.rfftfreq(n, d=1.0 / fs_hz)
    out = {"frequency_hz": freqs}
    for c in cols:
        arr = df[c].astype(float).to_numpy()
        mean = np.nanmean(arr)
        arr = np.nan_to_num(arr, nan=(mean if np.isfinite(mean) else 0.0))
        if detrend:
            arr = arr - arr.mean()
        amp = (2.0 / n) * np.abs(np.fft.rfft(arr * win)) / coherent_gain
        if len(amp):
            amp[0] /= 2.0                      # DC bin is one-sided
            if n % 2 == 0:
                amp[-1] /= 2.0                 # Nyquist bin is one-sided
        out[f"{c}_amplitude"] = amp
    return pd.DataFrame(out)


register_builtin(
    AlgorithmSpec(
        slug="fft_frequency_analysis",
        name="FFT 频谱分析",
        category="filter",
        description="Use to find the dominant frequency / periodic components hidden in a time-domain signal — FFT to a single-sided amplitude spectrum (frequency_hz vs <col>_amplitude). Needs sampling rate fs_hz.",
        params_schema={
            "columns": {"type": "array", "items": "string", "required": False,
                        "description": "要做 FFT 的数值列;留空=全部数值列"},
            "fs_hz": {"type": "number", "default": 1.0, "minimum": 1e-9,
                      "description": "采样频率(Hz)。例如每 0.01s 一个点 → 100"},
            "window": {"type": "string", "enum": ["none", "hann", "hamming", "blackman"],
                       "default": "hann", "description": "窗函数,抑制频谱泄漏"},
            "detrend": {"type": "boolean", "default": True, "description": "先去均值(去掉直流分量)"},
        },
        returns="dataframe",
        tags=["filter", "signal", "fft", "frequency", "fourier", "傅里叶"],
    ),
    _fft_frequency_analysis,
)


# ---------------------------------------------------------------- peak detection
def _find_peaks(
    df: pd.DataFrame,
    *,
    column: str,
    prominence: Optional[float] = None,
    distance: Optional[int] = None,
    height: Optional[float] = None,
) -> pd.DataFrame:
    """Locate local maxima (peaks) in a 1-D signal. One row per peak: its index,
    value, and prominence."""
    from scipy.signal import find_peaks

    if column not in df.columns:
        raise ValueError(f"column not found: {column}. available: {list(df.columns)}")
    y = df[column].astype(float).to_numpy()
    kw = {}
    if prominence is not None:
        kw["prominence"] = prominence
    if distance is not None:
        kw["distance"] = max(1, int(distance))
    if height is not None:
        kw["height"] = height
    idx, props = find_peaks(y, **kw)
    out = pd.DataFrame({
        "peak_index": idx.astype(int),
        f"{column}_value": y[idx] if len(idx) else np.array([], dtype=float),
        "prominence": props.get("prominences", np.full(len(idx), np.nan)),
    })
    # The rest of each peak's row — the x of the peak (alpha_deg → stall angle,
    # frequency_hz → spectral peak) without a second lookup step. Without it the
    # agent spent steps re-filtering rows by index and ran out of steps.
    rows = df.iloc[idx].reset_index(drop=True)
    for c in df.columns:
        if c != column and c not in out.columns:
            out[c] = rows[c].to_numpy() if len(idx) else rows[c]
    return out


register_builtin(
    AlgorithmSpec(
        slug="find_peaks",
        name="Peak detection",
        category="filter",
        description="Use to locate the peaks / local maxima in a signal — count them, find their positions and heights (e.g. cycle counting, picking spectral peaks, stall angle = the CL peak). Returns one row per peak with the peak's value, prominence and the other columns of that row (e.g. its alpha_deg or frequency_hz).",
        params_schema={
            "column": {"type": "string", "required": True},
            "prominence": {"type": "number", "required": False, "description": "Min peak prominence — raise it to ignore small bumps"},
            "distance": {"type": "integer", "required": False, "description": "Min samples between adjacent peaks"},
            "height": {"type": "number", "required": False, "description": "Min peak height"},
        },
        returns="dataframe",
        tags=["filter", "signal", "peaks"],
        aliases=["peak_detector", "peak_detection", "peaks", "find_peak"],
    ),
    _find_peaks,
)


# ---------------------------------------------------------------- mark peaks (极值图)
def _mark_peaks(
    df: pd.DataFrame,
    *,
    column: str,
    prominence: Optional[float] = None,
    distance: Optional[int] = None,
    height: Optional[float] = None,
    troughs: bool = False,
) -> pd.DataFrame:
    """Annotate the signal IN PLACE for an 极值图: keep every original row/column
    and ADD `<column>_peak` = the signal value at each detected peak, NaN
    elsewhere. Unlike `find_peaks` (which returns a peaks-only table and discards
    the signal), this preserves the curve so it can be overlaid with its extrema
    on one chart. With `troughs=True`, also add `<column>_trough` for the minima."""
    from scipy.signal import find_peaks

    if column not in df.columns:
        raise ValueError(f"column not found: {column}. available: {list(df.columns)}")
    y = df[column].astype(float).to_numpy()
    kw = {}
    if prominence is not None:
        kw["prominence"] = prominence
    if distance is not None:
        kw["distance"] = max(1, int(distance))
    if height is not None:
        kw["height"] = height

    out = df.copy()
    peak_idx, _ = find_peaks(y, **kw)
    peak_col = np.full(len(y), np.nan)
    if len(peak_idx):
        peak_col[peak_idx] = y[peak_idx]
    out[f"{column}_peak"] = peak_col
    if troughs:
        trough_idx, _ = find_peaks(-y, **kw)
        trough_col = np.full(len(y), np.nan)
        if len(trough_idx):
            trough_col[trough_idx] = y[trough_idx]
        out[f"{column}_trough"] = trough_col
    return out


register_builtin(
    AlgorithmSpec(
        slug="mark_peaks",
        name="Mark peaks (极值标注)",
        category="filter",
        description="Use to draw an 极值图 / mark the extrema ON the signal curve: keeps the original signal and adds a `<col>_peak` column (value at each peak, blank elsewhere) so you can plot the curve and its peaks together. Set troughs=true to also mark the minima. (To just COUNT peaks or get a peaks-only table, use find_peaks instead.)",
        params_schema={
            "column": {"type": "string", "required": True},
            "prominence": {"type": "number", "required": False, "description": "Min peak prominence — raise it to ignore small bumps"},
            "distance": {"type": "integer", "required": False, "description": "Min samples between adjacent peaks"},
            "height": {"type": "number", "required": False, "description": "Min peak height"},
            "troughs": {"type": "boolean", "default": False, "description": "Also mark the local minima (谷值)"},
        },
        returns="dataframe",
        tags=["filter", "signal", "peaks", "极值", "极值图"],
        aliases=["mark_extrema", "annotate_peaks", "peak_overlay", "极值图", "极值标注"],
    ),
    _mark_peaks,
)
