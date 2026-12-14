"""Detect work/recovery intervals from an activity's FIT record stream.

Pure functions over plain sample dicts so the logic is testable without a
FIT file or Garmin. activity_analysis.analyze_activity_intervals feeds it.

Method:
1. Pick an intensity signal: power for cycling when the file has it,
   otherwise speed.
2. Smooth it with a centred rolling mean (default 5 s) to drop GPS jitter.
3. Split moving samples into "work" and "recovery" with a two-class
   threshold (iterated midpoint of the two class means, as in Otsu/k-means
   with k=2). Timestamp gaps (timer stopped) become "pause"; standing
   still with the timer running is low intensity, so it reads as recovery.
4. Merge runs shorter than the minimum work / recovery durations into their
   neighbours, then summarise each segment and each work-to-recovery change.
"""
from __future__ import annotations

import statistics
from typing import Any, Dict, List, Optional

PAUSE_GAP_S = 5.0          # a hole in the timestamps longer than this is a pause
SMOOTH_WINDOW_S = 5.0
STABLE_BAND = {"speed": 0.05, "power": 0.10}  # settled = this close to the segment mean


def _rolling_mean(times: List[float], values: List[Optional[float]], window: float) -> List[Optional[float]]:
    out: List[Optional[float]] = []
    half = window / 2
    lo = 0
    n = len(times)
    hi = 0
    total = 0.0
    count = 0
    for i, t in enumerate(times):
        while hi < n and times[hi] <= t + half:
            if values[hi] is not None:
                total += values[hi]
                count += 1
            hi += 1
        while times[lo] < t - half:
            if values[lo] is not None:
                total -= values[lo]
                count -= 1
            lo += 1
        out.append(total / count if count else None)
    return out


def _two_class_threshold(values: List[float]) -> Optional[float]:
    if len(values) < 2:
        return None
    lo_v, hi_v = min(values), max(values)
    if hi_v - lo_v < 1e-9:
        return None
    threshold = (lo_v + hi_v) / 2
    for _ in range(50):
        low = [v for v in values if v < threshold]
        high = [v for v in values if v >= threshold]
        if not low or not high:
            return None
        new = (statistics.fmean(low) + statistics.fmean(high)) / 2
        if abs(new - threshold) < 1e-6:
            break
        threshold = new
    return threshold


MIN_LEVEL_GAP = 0.15       # two levels must differ by 15% to count as distinct


def _separated(values: List[float], threshold: float) -> bool:
    """True when the classes either side of threshold are genuinely different levels."""
    low = [v for v in values if v < threshold]
    high = [v for v in values if v >= threshold]
    if not low or not high:
        return False
    lo_m, hi_m = statistics.fmean(low), statistics.fmean(high)
    return hi_m > 0 and (hi_m - lo_m) / hi_m >= MIN_LEVEL_GAP


def _runs(labels: List[str]) -> List[List[int]]:
    """[[label_index_start, end_exclusive], ...] for consecutive equal labels."""
    runs: List[List[int]] = []
    for i, label in enumerate(labels):
        if runs and labels[runs[-1][0]] == label:
            runs[-1][1] = i + 1
        else:
            runs.append([i, i + 1])
    return runs


def _merge_short(labels: List[str], times: List[float], min_work: float, min_recovery: float) -> List[str]:
    """Relabel too-short work/recovery runs as their longer neighbour, shortest first."""
    labels = list(labels)
    for _ in range(len(labels)):
        runs = _runs(labels)
        if len(runs) < 2:
            break
        candidates = []
        for idx, (start, end) in enumerate(runs):
            label = labels[start]
            if label == "pause":
                continue
            duration = times[end - 1] - times[start] + 1
            limit = min_work if label == "work" else min_recovery
            if duration < limit:
                candidates.append((duration, idx))
        if not candidates:
            break
        _, idx = min(candidates)
        start, end = runs[idx]
        neighbours = [runs[j] for j in (idx - 1, idx + 1)
                      if 0 <= j < len(runs) and labels[runs[j][0]] != "pause"]
        if not neighbours:
            # Only pauses around it: keep it rather than loop forever.
            break
        target = max(neighbours, key=lambda r: times[r[1] - 1] - times[r[0]])
        new_label = labels[target[0]]
        for i in range(start, end):
            labels[i] = new_label
    return labels


def _mean(values) -> Optional[float]:
    vals = [v for v in values if v is not None]
    return statistics.fmean(vals) if vals else None


def _pace_min_per_km(speed_ms: Optional[float]) -> Optional[str]:
    if not speed_ms or speed_ms <= 0:
        return None
    secs = 1000 / speed_ms
    return f"{int(secs // 60)}:{int(round(secs % 60)):02d}"


def _round(value: Optional[float], digits: int = 1) -> Optional[float]:
    return None if value is None else round(value, digits)


def analyze_intervals(
    samples: List[Dict[str, Any]],
    sport: str = "running",
    min_work_seconds: int = 15,
    min_recovery_seconds: int = 10,
) -> Dict[str, Any]:
    """Segment samples into work / recovery / pause and summarise them.

    samples: time-ordered dicts with "t" (seconds from start) and any of
    "speed" (m/s), "distance" (m), "heart_rate", "power", "cadence".
    """
    samples = [s for s in samples if s.get("t") is not None]
    if len(samples) < 30:
        return {"status": "insufficient_data",
                "message": f"Only {len(samples)} record samples; need at least 30."}

    times = [float(s["t"]) for s in samples]
    has_power = sum(1 for s in samples if s.get("power")) > len(samples) * 0.5
    use_power = sport == "cycling" and has_power
    signal_name = "power" if use_power else "speed"
    raw = [s.get(signal_name) for s in samples]
    if sum(1 for v in raw if v is not None) < len(samples) * 0.5:
        return {"status": "insufficient_data",
                "message": f"The file has too few {signal_name} samples to detect intervals."}
    smooth = _rolling_mean(times, raw, SMOOTH_WINDOW_S)

    # Pauses are gaps in the timestamps (timer stopped or auto-pause). Standing
    # still with the timer running is a recovery (e.g. standing rest on a track),
    # so it stays in the low-intensity class rather than being dropped.
    paused = [False] * len(samples)
    for i in range(1, len(samples)):
        if times[i] - times[i - 1] > PAUSE_GAP_S:
            paused[i] = True

    moving = [v for v, p in zip(smooth, paused) if v is not None and not p]
    threshold = _two_class_threshold(moving)
    if threshold is None or not _separated(moving, threshold):
        return {"status": "no_intervals",
                "message": "Intensity was steady throughout: no work/recovery split found.",
                "signal": signal_name}
    # Three levels (e.g. standing rest, warm-up jog, reps): the first split puts
    # the jog in with the reps. If the upper class itself splits cleanly into
    # two levels, the upper one is the work.
    upper = [v for v in moving if v >= threshold]
    refined = _two_class_threshold(upper)
    if refined is not None and _separated(upper, refined) and \
            sum(1 for v in upper if v >= refined) >= 0.1 * len(moving):
        threshold = refined

    labels = []
    for v, p in zip(smooth, paused):
        if p or v is None:
            labels.append("pause")
        else:
            labels.append("work" if v >= threshold else "recovery")
    labels = _merge_short(labels, times, min_work_seconds, min_recovery_seconds)

    segments: List[Dict[str, Any]] = []
    work_index = 0
    for start, end in _runs(labels):
        label = labels[start]
        chunk = samples[start:end]
        duration = times[end - 1] - times[start] + 1
        dists = [s.get("distance") for s in chunk if s.get("distance") is not None]
        distance = (dists[-1] - dists[0]) if len(dists) >= 2 else None
        avg_speed = _mean(s.get("speed") for s in chunk)
        if distance and duration > 0:
            avg_speed = distance / duration
        seg: Dict[str, Any] = {
            "type": label,
            "start_s": round(times[start]),
            "duration_s": round(duration),
            "distance_m": _round(distance, 0),
            "avg_hr_bpm": _round(_mean(s.get("heart_rate") for s in chunk), 0),
            "max_hr_bpm": max((s["heart_rate"] for s in chunk if s.get("heart_rate")), default=None),
            "avg_cadence": _round(_mean(s.get("cadence") for s in chunk), 0),
        }
        if sport == "cycling":
            seg["avg_speed_kmh"] = _round(avg_speed * 3.6 if avg_speed else None)
        else:
            seg["avg_pace_min_km"] = _pace_min_per_km(avg_speed)
        if has_power:
            seg["avg_power_w"] = _round(_mean(s.get("power") for s in chunk), 0)
        if label == "work":
            work_index += 1
            seg["rep"] = work_index
        seg["_signal_mean"] = _mean(smooth[start:end])
        seg["_range"] = (start, end)
        segments.append({k: v for k, v in seg.items() if v is not None})

    # Transitions: how long after a change the signal settles near the new segment's mean.
    transitions = []
    for prev, cur in zip(segments, segments[1:]):
        if "pause" in (prev["type"], cur["type"]):
            continue
        target = cur.get("_signal_mean")
        start, end = cur["_range"]
        if not target:
            continue
        settle = None
        for i in range(start, end):
            v = smooth[i]
            if v is not None and abs(v - target) <= STABLE_BAND[signal_name] * target:
                settle = times[i] - times[start]
                break
        transitions.append({
            "at_s": round(times[start]),
            "from": prev["type"], "to": cur["type"],
            "settle_s": None if settle is None else round(settle),
        })

    for seg in segments:
        seg.pop("_signal_mean", None)
        seg.pop("_range", None)

    # Data quality.
    gaps = [b - a for a, b in zip(times, times[1:])]
    median_gap = statistics.median(gaps) if gaps else 0
    flags = []
    if median_gap > 1.5:
        flags.append({"flag": "smart_recording",
                      "detail": f"Median {median_gap:.1f}s between samples; short changes may be missed. "
                                "Set the watch to 1s recording for interval sessions."})
    pauses = sum(1 for s in segments if s["type"] == "pause")
    if pauses:
        flags.append({"flag": "pauses", "detail": f"{pauses} pause(s) or stops excluded from analysis."})
    if signal_name == "speed" and min_work_seconds < 20:
        flags.append({"flag": "gps_lag",
                      "detail": "Speed comes from GPS or the wrist and lags a few seconds; "
                                "reps under ~20s are approximate."})

    work = [s for s in segments if s["type"] == "work"]
    recovery = [s for s in segments if s["type"] == "recovery"]
    summary: Dict[str, Any] = {"work_reps": len(work)}
    if work:
        summary["avg_work_duration_s"] = round(statistics.fmean(s["duration_s"] for s in work))
        if recovery:
            summary["avg_recovery_duration_s"] = round(statistics.fmean(s["duration_s"] for s in recovery))
        key = "avg_power_w" if use_power else None
        rep_values = []
        for s in work:
            if key and s.get(key):
                rep_values.append(s[key])
            elif not key and s.get("distance_m") and s["duration_s"]:
                rep_values.append(s["distance_m"] / s["duration_s"])
        if len(rep_values) >= 2:
            cv = statistics.pstdev(rep_values) / statistics.fmean(rep_values) * 100
            summary["rep_consistency_cv_pct"] = round(cv, 1)
            summary["first_vs_last_rep_pct"] = round((rep_values[-1] / rep_values[0] - 1) * 100, 1)
        hrs = [s.get("avg_hr_bpm") for s in work if s.get("avg_hr_bpm")]
        if len(hrs) >= 2:
            summary["hr_drift_first_to_last_rep_bpm"] = round(hrs[-1] - hrs[0])
        settles = [t["settle_s"] for t in transitions if t["to"] == "work" and t["settle_s"] is not None]
        if settles:
            summary["avg_settle_into_work_s"] = round(statistics.fmean(settles))

    return {
        "status": "success",
        "sport": sport,
        "signal": signal_name,
        "threshold": round(threshold * 3.6, 2) if signal_name == "speed" else round(threshold),
        "threshold_unit": "km/h" if signal_name == "speed" else "W",
        "sample_count": len(samples),
        "median_sample_interval_s": round(median_gap, 2),
        "coach_summary": summary,
        "detected_segments": segments,
        "transitions": transitions,
        "quality_flags": flags,
    }
