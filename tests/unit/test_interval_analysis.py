"""Unit tests for FIT-sample interval detection."""
import random

from garmin_mcp.interval_analysis import analyze_intervals


def _session(blocks, start=0.0, noise=0.15, seed=1, key="speed", hr=(140, 170)):
    """blocks: [(seconds, value), ...] at 1 Hz with a little jitter."""
    rnd = random.Random(seed)
    samples, t, dist = [], start, 0.0
    for seconds, value in blocks:
        for _ in range(seconds):
            v = max(0.0, value + rnd.uniform(-noise, noise))
            speed = v if key == "speed" else 8.0
            dist += speed
            samples.append({
                "t": t, key: v, "speed": speed, "distance": dist,
                "heart_rate": hr[1] if value > 3.5 or (key == "power" and value > 200) else hr[0],
                "cadence": 85,
            })
            t += 1
    return samples


def test_detects_track_reps_with_standing_recovery():
    blocks = [(600, 2.8)] + [(90, 5.0), (60, 0.0)] * 6 + [(300, 2.8)]
    out = analyze_intervals(_session(blocks), "running")
    assert out["status"] == "success"
    assert out["signal"] == "speed"
    summary = out["coach_summary"]
    assert summary["work_reps"] == 6
    assert 80 <= summary["avg_work_duration_s"] <= 100
    work = [s for s in out["detected_segments"] if s["type"] == "work"]
    assert all(s["avg_pace_min_km"].startswith("3:") for s in work)  # 5 m/s = 3:20/km
    assert [s["rep"] for s in work] == [1, 2, 3, 4, 5, 6]


def test_short_blips_are_merged_not_counted():
    # 3s surges inside a steady run must not become reps.
    blocks = [(120, 3.0), (3, 5.0), (120, 3.0), (3, 5.0), (120, 3.0),
              (60, 5.0), (60, 3.0), (60, 5.0), (60, 3.0)]
    out = analyze_intervals(_session(blocks), "running", min_work_seconds=15)
    assert out["coach_summary"]["work_reps"] == 2


def test_timer_gap_is_a_pause():
    first = _session([(200, 3.0), (60, 5.0), (60, 3.0)])
    second = _session([(60, 5.0), (200, 3.0)], start=first[-1]["t"] + 120, seed=2)
    for s in second:
        s["distance"] += first[-1]["distance"]
    out = analyze_intervals(first + second, "running")
    types = [s["type"] for s in out["detected_segments"]]
    assert "pause" in types
    assert any(f["flag"] == "pauses" for f in out["quality_flags"])
    assert out["coach_summary"]["work_reps"] == 2


def test_steady_run_has_no_intervals():
    out = analyze_intervals(_session([(1200, 3.0)], noise=0.3), "running")
    assert out["status"] == "no_intervals"


def test_cycling_uses_power_and_reports_consistency():
    blocks = [(600, 150)] + [(240, 300), (180, 120)] * 5 + [(300, 150)]
    out = analyze_intervals(_session(blocks, key="power", noise=10), "cycling")
    assert out["signal"] == "power"
    assert out["threshold_unit"] == "W"
    summary = out["coach_summary"]
    assert summary["work_reps"] == 5
    assert summary["rep_consistency_cv_pct"] < 5
    work = [s for s in out["detected_segments"] if s["type"] == "work"]
    assert all(280 <= s["avg_power_w"] <= 320 for s in work)
    assert "avg_speed_kmh" in work[0]


def test_smart_recording_flag_and_too_few_samples():
    sparse = _session([(300, 3.0), (60, 5.0), (300, 3.0)])[::4]
    out = analyze_intervals(sparse, "running")
    assert any(f["flag"] == "smart_recording" for f in out["quality_flags"])
    assert analyze_intervals(sparse[:10], "running")["status"] == "insufficient_data"
