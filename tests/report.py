#!/usr/bin/env python3
"""
Generate a scalability report from a concurrency_test.py run.

Reads the JSON dump written by concurrency_test.py (default: latest
``results/summary_*.json``) and emits:

  * A concise text summary to stdout with a scaling verdict.
  * A Markdown report at ``results/report_<ts>/report.md``.
  * PNG charts alongside (if ``matplotlib`` is installed):
      - latency_distribution.png   (box plot: latency per concurrency level)
      - latency_percentiles.png    (p50/p95/p99 vs concurrency, with baseline)
      - throughput.png             (actual rps vs ideal rps)
      - errors_success.png         (success rate + error counts per level)

Usage:

    python report.py                          # latest summary_*.json in ./results
    python report.py path/to/summary.json     # specific run
    python report.py --output-dir my_reports  # custom output directory
"""
from __future__ import annotations

import argparse
import csv
import glob
import json
import os
import re
import statistics
import sys
import time
from typing import Any, Dict, List, Optional

try:
    import matplotlib
    matplotlib.use("Agg")
    import matplotlib.pyplot as plt
    HAS_MPL = True
except ImportError:
    HAS_MPL = False

# Default results directory lives next to this script: tests/results/
_DEFAULT_RESULTS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "results")


# Thresholds for the scaling verdict (applied to p50 latency vs baseline N=1)
LATENCY_DEGRADATION_GOOD = 1.25     # <1.25x = scales well
LATENCY_DEGRADATION_MILD = 2.00     # 1.25-2.00x = mild degradation
# Throughput efficiency = actual_rps / ideal_rps where ideal = N / baseline_p50
THROUGHPUT_EFF_GOOD = 0.80
THROUGHPUT_EFF_MILD = 0.50


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------

def _find_latest_summary(results_dir: str) -> Optional[str]:
    """Return the newest summary_*.json or, if none, the newest summary_*.csv."""
    json_paths = sorted(glob.glob(os.path.join(results_dir, "summary_*.json")))
    if json_paths:
        return json_paths[-1]
    csv_paths = sorted(glob.glob(os.path.join(results_dir, "summary_*.csv")))
    return csv_paths[-1] if csv_paths else None


def _load_calls_csv(path: str) -> List[Dict[str, Any]]:
    out: List[Dict[str, Any]] = []
    if not os.path.isfile(path):
        return out
    # Lazy import so report.py works even if concurrency_test isn't importable
    try:
        from concurrency_test import classify_response_as_error  # type: ignore
    except Exception:
        classify_response_as_error = None  # type: ignore
    with open(path, "r", encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            try:
                preview = row.get("response_preview") or ""
                raw_success = bool(int(row.get("success") or 0))
                err_type = row.get("error_type") or ""
                # Reclassify: client.ask() catches exceptions and returns them as
                # "Error: ..." strings, so old runs may have success=1 for what
                # are really 429s / 500s / connection resets. Use the same
                # heuristic the test now uses.
                if classify_response_as_error is not None:
                    cls = classify_response_as_error(preview)
                    if cls is not None:
                        raw_success = False
                        if not err_type or err_type == "EmptyResponse":
                            err_type = cls
                out.append({
                    "level": int(row["level"]),
                    "worker_id": int(row.get("worker_id") or 0),
                    "client_id": int(row.get("client_id") or 0),
                    "mode": row.get("mode") or "",
                    "start_ts": float(row.get("start_ts") or 0.0),
                    "end_ts": float(row.get("end_ts") or 0.0),
                    "latency_s": float(row.get("latency_s") or 0.0),
                    "success": raw_success,
                    "error_type": err_type,
                    "error_msg": row.get("error_msg") or "",
                    "response_chars": int(row.get("response_chars") or 0),
                    "response_preview": preview,
                })
            except Exception:
                continue
    return out


def _load_summary_csv(path: str) -> List[Dict[str, Any]]:
    """Parse a summary_*.csv produced by concurrency_test.py back into dicts."""
    rows: List[Dict[str, Any]] = []
    with open(path, "r", encoding="utf-8", newline="") as f:
        for r in csv.DictReader(f):
            try:
                err = r.get("error_breakdown") or "{}"
                try:
                    err_dict = json.loads(err)
                except Exception:
                    err_dict = {}
                rows.append({
                    "level": int(r["level"]),
                    "mode": r.get("mode") or "",
                    "submitted": int(r["submitted"]),
                    "succeeded": int(r["succeeded"]),
                    "failed": int(r["failed"]),
                    "success_rate": float(r["success_rate"]),
                    "min_s": float(r["min_s"]),
                    "mean_s": float(r["mean_s"]),
                    "p50_s": float(r["p50_s"]),
                    "p95_s": float(r["p95_s"]),
                    "p99_s": float(r["p99_s"]),
                    "max_s": float(r["max_s"]),
                    "level_wall_s": float(r["level_wall_s"]),
                    "throughput_rps": float(r["throughput_rps"]),
                    "dispatch_window_s": float(r.get("dispatch_window_s") or 0.0),
                    "sum_latency_s": float(r.get("sum_latency_s") or 0.0),
                    "speedup": float(r.get("speedup") or 0.0),
                    "error_breakdown": err_dict,
                })
            except Exception:
                continue
    return rows


def load_run(path: str) -> Dict[str, Any]:
    """
    Load a concurrency_test run from either:
      * the JSON dump (preferred — contains per-call detail and run args), OR
      * the summary CSV (fallback when the run aborted before writing JSON;
        we'll also load the matching calls_*.csv if present).
    """
    if path.endswith(".json"):
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)

    # CSV fallback
    summaries = _load_summary_csv(path)
    base, _ = os.path.splitext(os.path.basename(path))
    m = re.match(r"summary_(.+)$", base)
    ts = m.group(1) if m else ""
    calls_path = os.path.join(os.path.dirname(path), f"calls_{ts}.csv")
    calls = _load_calls_csv(calls_path)
    mode = (summaries[0]["mode"] if summaries else "") or "unknown"
    return {
        "summaries": summaries,
        "calls": calls,
        "aborted": False,
        "abort_reason": "(reconstructed from CSV; no JSON dump available)",
        "args": {
            "prompt": "(unknown — reconstructed from CSV)",
            "mode": mode,
            "timeout": "?",
            "levels": ",".join(str(s["level"]) for s in summaries),
        },
    }


def _percentile(values: List[float], pct: float) -> float:
    if not values:
        return 0.0
    if len(values) == 1:
        return values[0]
    s = sorted(values)
    k = (len(s) - 1) * (pct / 100.0)
    f = int(k)
    c = min(f + 1, len(s) - 1)
    if f == c:
        return s[f]
    return s[f] + (s[c] - s[f]) * (k - f)


def _recompute_summaries_from_calls(
    summaries: List[Dict[str, Any]], calls: List[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    """Rebuild per-level aggregates from the (reclassified) calls list."""
    by_level: Dict[int, List[Dict[str, Any]]] = {}
    for c in calls:
        by_level.setdefault(c["level"], []).append(c)

    out: List[Dict[str, Any]] = []
    for s in summaries:
        rows = by_level.get(s["level"])
        if not rows:
            out.append(s)
            continue
        succeeded = sum(1 for r in rows if r["success"])
        failed = len(rows) - succeeded
        latencies = [r["latency_s"] for r in rows if r["success"]]
        all_latencies = [r["latency_s"] for r in rows]
        errors: Dict[str, int] = {}
        for r in rows:
            if not r["success"]:
                k = r.get("error_type") or "Unknown"
                errors[k] = errors.get(k, 0) + 1
        starts = [r["start_ts"] for r in rows if r["start_ts"]]
        ends = [r["end_ts"] for r in rows if r["end_ts"]]
        if starts and ends:
            wall = max(ends) - min(starts)
            disp = max(starts) - min(starts)
        else:
            wall = s.get("level_wall_s", 0.0)
            disp = s.get("dispatch_window_s", 0.0)
        new = dict(s)
        new.update({
            "submitted": len(rows),
            "succeeded": succeeded,
            "failed": failed,
            "success_rate": (succeeded / len(rows)) if rows else 0.0,
            "min_s": min(latencies) if latencies else 0.0,
            "mean_s": (sum(latencies) / len(latencies)) if latencies else 0.0,
            "p50_s": _percentile(latencies, 50),
            "p95_s": _percentile(latencies, 95),
            "p99_s": _percentile(latencies, 99),
            "max_s": max(latencies) if latencies else 0.0,
            "level_wall_s": wall,
            "throughput_rps": (succeeded / wall) if wall > 0 else 0.0,
            "dispatch_window_s": disp,
            "sum_latency_s": sum(all_latencies),
            "speedup": (sum(all_latencies) / wall) if wall > 0 else 0.0,
            "error_breakdown": errors,
        })
        out.append(new)
    return out


# ---------------------------------------------------------------------------
# Analysis
# ---------------------------------------------------------------------------

def analyze(run: Dict[str, Any]) -> Dict[str, Any]:
    summaries: List[Dict[str, Any]] = run.get("summaries", [])
    calls: List[Dict[str, Any]] = run.get("calls", [])
    if not summaries:
        raise ValueError("No levels found in run.")

    summaries = sorted(summaries, key=lambda s: s["level"])
    # If we have per-call data, recompute per-level aggregates from it. This
    # is critical because client.ask() catches exceptions and returns them as
    # "Error: ..." strings, so the original `success` column was inflated;
    # _load_calls_csv now reclassifies those, and we rebuild summaries here.
    if calls:
        summaries = _recompute_summaries_from_calls(summaries, calls)
    baseline = summaries[0]
    base_p50 = baseline["p50_s"] or 1e-9

    # Calls grouped by level for per-level latency arrays (successes only)
    per_level_latencies: Dict[int, List[float]] = {}
    per_level_errors: Dict[int, Dict[str, int]] = {}
    for c in calls:
        lvl = c["level"]
        if c["success"]:
            per_level_latencies.setdefault(lvl, []).append(c["latency_s"])
        else:
            per_level_errors.setdefault(lvl, {}).setdefault(c.get("error_type") or "Unknown", 0)
            per_level_errors[lvl][c.get("error_type") or "Unknown"] += 1

    rows = []
    for s in summaries:
        N = s["level"]
        p50 = s["p50_s"]
        ideal_rps = N / base_p50 if base_p50 else 0.0
        actual_rps = s["throughput_rps"]
        throughput_eff = (actual_rps / ideal_rps) if ideal_rps else 0.0
        latency_degradation = (p50 / base_p50) if base_p50 else 0.0

        if s["success_rate"] < 1.0 or latency_degradation > LATENCY_DEGRADATION_MILD \
                or throughput_eff < THROUGHPUT_EFF_MILD:
            verdict = "DEGRADED"
        elif latency_degradation > LATENCY_DEGRADATION_GOOD \
                or throughput_eff < THROUGHPUT_EFF_GOOD:
            verdict = "mild"
        else:
            verdict = "ok"

        rows.append({
            "level": N,
            "submitted": s["submitted"],
            "succeeded": s["succeeded"],
            "failed": s["failed"],
            "success_rate": s["success_rate"],
            "p50_s": p50,
            "p95_s": s["p95_s"],
            "p99_s": s["p99_s"],
            "max_s": s["max_s"],
            "mean_s": s["mean_s"],
            "level_wall_s": s["level_wall_s"],
            "throughput_rps": actual_rps,
            "ideal_rps": ideal_rps,
            "throughput_eff": throughput_eff,
            "latency_degradation": latency_degradation,
            "speedup": s.get("speedup", 0.0),
            "dispatch_window_s": s.get("dispatch_window_s", 0.0),
            "error_breakdown": s.get("error_breakdown", {}) or per_level_errors.get(N, {}),
            "verdict": verdict,
        })

    # Overall verdict
    n_degraded = sum(1 for r in rows if r["verdict"] == "DEGRADED")
    n_mild = sum(1 for r in rows if r["verdict"] == "mild")
    max_level_ok = max((r["level"] for r in rows if r["verdict"] == "ok"), default=0)
    first_degraded = next((r["level"] for r in rows if r["verdict"] == "DEGRADED"), None)
    first_mild = next((r["level"] for r in rows if r["verdict"] == "mild"), None)
    max_tested = max(r["level"] for r in rows)

    if n_degraded == 0 and n_mild == 0:
        overall = f"✅ Scales cleanly across all tested levels (up to N={max_tested})."
    elif n_degraded == 0:
        overall = (f"🟡 Mild degradation starting at N={first_mild}; "
                   f"no outright failures up to N={max_tested}.")
    else:
        overall = (f"🔴 Degrades at N={first_degraded} "
                   f"(last healthy level: N={max_level_ok}; max tested: N={max_tested}).")

    return {
        "rows": rows,
        "per_level_latencies": per_level_latencies,
        "per_level_errors": per_level_errors,
        "baseline_p50": base_p50,
        "overall_verdict": overall,
        "n_levels": len(rows),
        "total_calls": sum(r["submitted"] for r in rows),
        "total_failures": sum(r["failed"] for r in rows),
        "aborted": run.get("aborted", False),
        "abort_reason": run.get("abort_reason", ""),
        "args": run.get("args", {}),
    }


# ---------------------------------------------------------------------------
# Text rendering
# ---------------------------------------------------------------------------

def render_text(a: Dict[str, Any]) -> str:
    lines = []
    lines.append("=" * 92)
    lines.append("Fabric Data Agent — Scalability Report")
    lines.append("=" * 92)
    args = a["args"]
    lines.append(f"  prompt         : {args.get('prompt')!r}")
    lines.append(f"  mode           : {args.get('mode')}")
    lines.append(f"  levels tested  : {a['n_levels']}  (total calls: {a['total_calls']})")
    lines.append(f"  baseline p50   : {a['baseline_p50']:.2f}s  (N=1, used to compute degradation)")
    lines.append(f"  total failures : {a['total_failures']}")
    if a["aborted"]:
        lines.append(f"  aborted        : {a['abort_reason']}")
    lines.append("")
    lines.append(
        f"  {'N':>4}  {'ok':>5}  {'fail':>4}  "
        f"{'p50':>7}  {'p95':>7}  {'p99':>7}  {'max':>7}  "
        f"{'rps':>6}/{'ideal':>6}  {'eff':>5}  {'×base':>5}  verdict"
    )
    lines.append("  " + "-" * 88)
    for r in a["rows"]:
        lines.append(
            f"  {r['level']:>4d}  "
            f"{r['succeeded']:>5d}  {r['failed']:>4d}  "
            f"{r['p50_s']:>6.2f}s  {r['p95_s']:>6.2f}s  {r['p99_s']:>6.2f}s  {r['max_s']:>6.2f}s  "
            f"{r['throughput_rps']:>5.2f}/{r['ideal_rps']:>5.2f}  "
            f"{r['throughput_eff']*100:>4.0f}%  "
            f"{r['latency_degradation']:>4.2f}x  {r['verdict']}"
        )
    lines.append("")
    lines.append(f"  Overall: {a['overall_verdict']}")
    lines.append("")
    lines.append("  Legend:")
    lines.append(f"    ×base  = p50 / baseline-p50. <{LATENCY_DEGRADATION_GOOD:.2f} ok, "
                 f"<{LATENCY_DEGRADATION_MILD:.2f} mild, else degraded.")
    lines.append(f"    eff    = actual_rps / ideal_rps (ideal = N / baseline_p50). "
                 f">{int(THROUGHPUT_EFF_GOOD*100)}% ok, "
                 f">{int(THROUGHPUT_EFF_MILD*100)}% mild, else degraded.")
    lines.append("    Any failed call forces DEGRADED regardless of other metrics.")
    lines.append("=" * 92)
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Charts
# ---------------------------------------------------------------------------

def _save(fig, path: str) -> None:
    fig.tight_layout()
    fig.savefig(path, dpi=130, bbox_inches="tight")
    plt.close(fig)


def make_charts(a: Dict[str, Any], out_dir: str) -> List[str]:
    if not HAS_MPL:
        return []
    rows = a["rows"]
    levels = [r["level"] for r in rows]
    paths = []

    # 1. Latency distribution (box plot) — log-scaled numeric x-axis
    lat_data = [a["per_level_latencies"].get(lvl, []) for lvl in levels]
    if any(lat_data):
        fig, ax = plt.subplots(figsize=(11, 5))
        # widths proportional to ~15% of each level's value so boxes look right on a log axis
        widths = [max(0.15 * lvl, 0.2) for lvl in levels]
        bp = ax.boxplot(lat_data, positions=levels, widths=widths,
                        showfliers=True, patch_artist=True, manage_ticks=False)
        for patch in bp["boxes"]:
            patch.set_facecolor("#cfe2ff")
            patch.set_edgecolor("#0d6efd")
        ax.set_xscale("log")
        ax.set_xticks(levels)
        ax.set_xticklabels([str(l) for l in levels], rotation=45, ha="right", fontsize=8)
        ax.set_xlabel("Concurrency (N) — log scale")
        ax.set_ylabel("Latency (s)")
        ax.set_title("Latency distribution per concurrency level (successful calls only)")
        ax.grid(True, which="both", linestyle=":", alpha=0.5)
        p = os.path.join(out_dir, "latency_distribution.png")
        _save(fig, p); paths.append(p)

    # 2. Percentile lines — log x-axis
    fig, ax = plt.subplots(figsize=(11, 5))
    ax.plot(levels, [r["p50_s"] for r in rows], "-o", label="p50", color="#0d6efd")
    ax.plot(levels, [r["p95_s"] for r in rows], "-s", label="p95", color="#fd7e14")
    ax.plot(levels, [r["p99_s"] for r in rows], "-^", label="p99", color="#dc3545")
    ax.axhline(a["baseline_p50"], linestyle="--", color="gray",
               label=f"baseline p50 ({a['baseline_p50']:.2f}s)")
    ax.axhline(a["baseline_p50"] * LATENCY_DEGRADATION_GOOD, linestyle=":", color="#198754",
               alpha=0.7, label=f"{LATENCY_DEGRADATION_GOOD:.2f}× baseline (ok ceiling)")
    ax.axhline(a["baseline_p50"] * LATENCY_DEGRADATION_MILD, linestyle=":", color="#dc3545",
               alpha=0.7, label=f"{LATENCY_DEGRADATION_MILD:.2f}× baseline (mild ceiling)")
    ax.set_xscale("log")
    ax.set_xticks(levels)
    ax.set_xticklabels([str(l) for l in levels], rotation=45, ha="right", fontsize=8)
    ax.set_xlabel("Concurrency (N) — log scale")
    ax.set_ylabel("Latency (s)")
    ax.set_title("Latency percentiles vs concurrency (successful calls only)")
    ax.grid(True, which="both", linestyle=":", alpha=0.5)
    ax.legend(loc="upper left", fontsize=9)
    p = os.path.join(out_dir, "latency_percentiles.png")
    _save(fig, p); paths.append(p)

    # 3. Throughput — log-log
    fig, ax = plt.subplots(figsize=(11, 5))
    ax.plot(levels, [r["ideal_rps"] for r in rows], "--", color="gray",
            label="ideal rps (N / baseline p50)")
    ax.plot(levels, [r["throughput_rps"] for r in rows], "-o", color="#0d6efd",
            label="actual rps")
    ax.set_xscale("log")
    ax.set_yscale("log")
    ax.set_xticks(levels)
    ax.set_xticklabels([str(l) for l in levels], rotation=45, ha="right", fontsize=8)
    ax.set_xlabel("Concurrency (N) — log scale")
    ax.set_ylabel("Requests per second (log)")
    ax.set_title("Throughput scaling: actual vs ideal")
    ax.grid(True, which="both", linestyle=":", alpha=0.5)
    ax.legend(loc="upper left", fontsize=9)
    p = os.path.join(out_dir, "throughput.png")
    _save(fig, p); paths.append(p)

    # 4. Errors and success rate — numeric log x-axis with markers + bars
    failed = [r["failed"] for r in rows]
    success_rate = [r["success_rate"] * 100 for r in rows]
    fail_rate = [(1 - r["success_rate"]) * 100 for r in rows]

    fig, ax = plt.subplots(figsize=(11, 5.5))
    # Bars proportional to log spacing so they're visible across N=1..1000
    widths = [max(0.18 * lvl, 0.2) for lvl in levels]
    ax.bar(levels, failed, width=widths, color="#dc3545", alpha=0.7,
           label="failed calls (count)", edgecolor="#7a1620", linewidth=0.4)
    # Annotate each bar with its absolute count if non-zero
    for x, n in zip(levels, failed):
        if n > 0:
            ax.text(x, n, str(n), ha="center", va="bottom", fontsize=7.5, color="#7a1620")
    ax.set_xscale("log")
    ax.set_xticks(levels)
    ax.set_xticklabels([str(l) for l in levels], rotation=45, ha="right", fontsize=8)
    ax.set_xlabel("Concurrency (N) — log scale")
    ax.set_ylabel("Failed calls")
    ax.set_title("Errors and success rate per concurrency level")
    ax.grid(True, which="both", linestyle=":", alpha=0.5, axis="y")

    ax2 = ax.twinx()
    ax2.plot(levels, success_rate, "-o", color="#198754",
             label="success rate (%)", linewidth=2, markersize=5)
    ax2.plot(levels, fail_rate, "--", color="#dc3545",
             label="failure rate (%)", linewidth=1.4, alpha=0.85)
    ax2.set_ylim(-2, 105)
    ax2.set_ylabel("Rate (%)")

    h1, l1 = ax.get_legend_handles_labels()
    h2, l2 = ax2.get_legend_handles_labels()
    ax.legend(h1 + h2, l1 + l2, loc="center left", fontsize=9, framealpha=0.9)
    p = os.path.join(out_dir, "errors_success.png")
    _save(fig, p); paths.append(p)

    # 5. Error type breakdown (stacked) — numeric log x-axis
    error_types: List[str] = []
    for r in rows:
        for k in r.get("error_breakdown", {}).keys():
            if k not in error_types:
                error_types.append(k)
    if error_types:
        fig, ax = plt.subplots(figsize=(11, 5.5))
        # color cycle for error types
        cmap = plt.get_cmap("tab10")
        widths = [max(0.18 * lvl, 0.2) for lvl in levels]
        bottom = [0] * len(levels)
        for i, et in enumerate(error_types):
            heights = [r.get("error_breakdown", {}).get(et, 0) for r in rows]
            ax.bar(levels, heights, width=widths, bottom=bottom,
                   label=et, color=cmap(i % 10), alpha=0.85,
                   edgecolor="#333", linewidth=0.3)
            bottom = [b + h for b, h in zip(bottom, heights)]
        ax.set_xscale("log")
        ax.set_xticks(levels)
        ax.set_xticklabels([str(l) for l in levels], rotation=45, ha="right", fontsize=8)
        ax.set_xlabel("Concurrency (N) — log scale")
        ax.set_ylabel("Failed calls (by error type)")
        ax.set_title("Error type breakdown per concurrency level")
        ax.grid(True, which="both", linestyle=":", alpha=0.5, axis="y")
        ax.legend(loc="upper left", fontsize=9, framealpha=0.9)
        p = os.path.join(out_dir, "errors_by_type.png")
        _save(fig, p); paths.append(p)

    return paths


# ---------------------------------------------------------------------------
# Markdown rendering
# ---------------------------------------------------------------------------

def render_markdown(a: Dict[str, Any], chart_paths: List[str], source_json: str) -> str:
    args = a["args"]
    md = []
    md.append("# Fabric Data Agent — Scalability Report")
    md.append("")
    md.append(f"**Source:** `{source_json}`  ")
    md.append(f"**Generated:** {time.strftime('%Y-%m-%d %H:%M:%S')}")
    md.append("")
    md.append(f"**Overall verdict:** {a['overall_verdict']}")
    md.append("")
    md.append("## Run configuration")
    md.append("")
    md.append(f"- **Prompt:** `{args.get('prompt')}`")
    md.append(f"- **Mode:** `{args.get('mode')}`")
    md.append(f"- **Timeout:** {args.get('timeout')}s")
    md.append(f"- **Levels:** {args.get('levels')}")
    md.append(f"- **Levels tested:** {a['n_levels']}  ·  **Total calls:** {a['total_calls']}"
              f"  ·  **Total failures:** {a['total_failures']}")
    md.append(f"- **Baseline p50 (N=1):** {a['baseline_p50']:.2f}s")
    if a["aborted"]:
        md.append(f"- **Aborted:** {a['abort_reason']}")
    md.append("")
    md.append("## Per-level metrics")
    md.append("")
    md.append("| N | ok | fail | p50 (s) | p95 (s) | p99 (s) | max (s) | "
              "actual rps | ideal rps | eff | ×baseline | verdict |")
    md.append("|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|---:|:---|")
    for r in a["rows"]:
        md.append(
            f"| {r['level']} | {r['succeeded']} | {r['failed']} | "
            f"{r['p50_s']:.2f} | {r['p95_s']:.2f} | {r['p99_s']:.2f} | {r['max_s']:.2f} | "
            f"{r['throughput_rps']:.2f} | {r['ideal_rps']:.2f} | "
            f"{r['throughput_eff']*100:.0f}% | {r['latency_degradation']:.2f}× | "
            f"`{r['verdict']}` |"
        )
    md.append("")

    # Errors breakdown
    any_errors = any(r["failed"] for r in a["rows"])
    if any_errors:
        md.append("## Errors by level")
        md.append("")
        md.append("| N | failed | error breakdown |")
        md.append("|---:|---:|:---|")
        for r in a["rows"]:
            if r["failed"]:
                breakdown = ", ".join(f"`{k}`×{v}" for k, v in sorted(r["error_breakdown"].items()))
                md.append(f"| {r['level']} | {r['failed']} | {breakdown} |")
        md.append("")

    if chart_paths:
        md.append("## Charts")
        md.append("")
        titles = {
            "latency_distribution.png": "Latency distribution per concurrency level",
            "latency_percentiles.png":  "Latency percentiles vs concurrency",
            "throughput.png":           "Throughput: actual vs ideal",
            "errors_success.png":       "Errors and success rate",
            "errors_by_type.png":       "Error type breakdown",
        }
        for p in chart_paths:
            name = os.path.basename(p)
            md.append(f"### {titles.get(name, name)}")
            md.append("")
            md.append(f"![{name}]({name})")
            md.append("")

    md.append("## How to read the verdict")
    md.append("")
    md.append(f"- **`ok`** — latency stays within **{LATENCY_DEGRADATION_GOOD:.2f}×** of the "
              f"single-call baseline and throughput efficiency is **≥{int(THROUGHPUT_EFF_GOOD*100)}%** of ideal.")
    md.append(f"- **`mild`** — latency between {LATENCY_DEGRADATION_GOOD:.2f}× and "
              f"{LATENCY_DEGRADATION_MILD:.2f}× baseline *or* throughput efficiency between "
              f"{int(THROUGHPUT_EFF_MILD*100)}–{int(THROUGHPUT_EFF_GOOD*100)}%.")
    md.append(f"- **`DEGRADED`** — latency **>{LATENCY_DEGRADATION_MILD:.2f}×** baseline, "
              f"throughput efficiency **<{int(THROUGHPUT_EFF_MILD*100)}%**, or any failed calls.")
    md.append("")
    md.append("*Ideal rps = N / baseline p50; efficiency = actual rps / ideal rps.*")
    md.append("")
    return "\n".join(md)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(
        description="Build a scalability report from a concurrency_test.py run.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("summary_json", nargs="?", default=None,
                   help="Path to summary_*.json (default: latest in --results-dir).")
    p.add_argument("--results-dir", default=_DEFAULT_RESULTS_DIR,
                   help="Directory to scan for summary_*.json when no path is given.")
    p.add_argument("--output-dir", default=None,
                   help="Where to write the report (default: results/report_<ts>/).")
    p.add_argument("--no-charts", action="store_true",
                   help="Skip chart generation even if matplotlib is installed.")
    args = p.parse_args(argv)

    src = args.summary_json or _find_latest_summary(args.results_dir)
    if not src or not os.path.isfile(src):
        print(f"❌ No summary JSON found. Tried: {src or args.results_dir}")
        return 2

    run = load_run(src)
    analysis = analyze(run)

    text = render_text(analysis)
    print(text)

    out_dir = args.output_dir or os.path.join(
        args.results_dir, f"report_{time.strftime('%Y%m%d-%H%M%S')}"
    )
    os.makedirs(out_dir, exist_ok=True)

    chart_paths: List[str] = []
    if not args.no_charts:
        if HAS_MPL:
            chart_paths = make_charts(analysis, out_dir)
        else:
            print("\n(matplotlib not installed — skipping charts. "
                  "`pip install matplotlib` to enable.)")

    md = render_markdown(analysis, chart_paths, src)
    md_path = os.path.join(out_dir, "report.md")
    with open(md_path, "w", encoding="utf-8") as f:
        f.write(md)
    txt_path = os.path.join(out_dir, "report.txt")
    with open(txt_path, "w", encoding="utf-8") as f:
        f.write(text)

    print(f"\n📄 Report written to: {md_path}")
    print(f"📄 Text summary      : {txt_path}")
    for cp in chart_paths:
        print(f"🖼  {cp}")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
