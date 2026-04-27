#!/usr/bin/env python3
"""
Concurrency / scalability test harness for Fabric Data Agent.

Fires batches of N simultaneous ``client.ask(...)`` calls at ramping values of
N (1..10, 20..100 step 10, 200..1000 step 100 by default), records per-call
and per-level metrics, and writes CSV + JSON reports.

Authentication happens ONCE via an interactive browser login on a "master"
``FabricDataAgentClient``. Additional client instances (used when
``--mode per-call`` is selected) are created via a local ``_SharedAuthClient``
subclass that reuses the master's credential + token — so we can spin up many
logical clients without re-authenticating.

Usage:

    python concurrency_test.py --prompt "What tables are available?"

Example with all common flags:

    python concurrency_test.py \\
        --prompt "What tables are available?" \\
        --levels "1-10,20-100:10,200-1000:100" \\
        --mode shared \\
        --timeout 180 \\
        --failure-threshold 0.5 \\
        --cooldown 5 \\
        --output-dir ./results
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import csv
import json
import os
import re
import statistics
import sys
import threading
import time
import traceback
import uuid
from dataclasses import dataclass, asdict, field
from typing import Callable, Iterable, List, Optional

try:
    from dotenv import load_dotenv  # type: ignore
    load_dotenv()
except Exception:
    pass

# Allow running from anywhere: ensure the repo root (parent dir) is importable
# so `fabric_data_agent_client` resolves regardless of CWD.
_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), os.pardir))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)
# Default output directory lives next to this script: tests/results/
_DEFAULT_OUTPUT_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "results")

from fabric_data_agent_client import FabricDataAgentClient


# ---------------------------------------------------------------------------
# Shared-auth subclass: reuse credential/token from a master login.
# ---------------------------------------------------------------------------

_SHARED_AUTH_LOCK = threading.Lock()


class _SharedAuthClient(FabricDataAgentClient):
    """
    FabricDataAgentClient that skips interactive auth and instead copies
    credential + token from class-level attributes populated by
    ``install_shared_auth()``.
    """

    _shared_credential = None  # type: ignore[var-annotated]
    _shared_token = None       # type: ignore[var-annotated]

    def _authenticate(self):  # override — no browser popup, no network call
        with _SHARED_AUTH_LOCK:
            cred = _SharedAuthClient._shared_credential
            token = _SharedAuthClient._shared_token
        if cred is None or token is None:
            raise RuntimeError(
                "_SharedAuthClient used before install_shared_auth() was called"
            )
        self.credential = cred
        self.token = token


def install_shared_auth(master: FabricDataAgentClient) -> None:
    """Populate the _SharedAuthClient class with the master's auth objects."""
    with _SHARED_AUTH_LOCK:
        _SharedAuthClient._shared_credential = master.credential
        _SharedAuthClient._shared_token = master.token


# ---------------------------------------------------------------------------
# Ramp spec parser
# ---------------------------------------------------------------------------

def parse_levels(spec: str) -> List[int]:
    """
    Parse a ramp spec like ``"1-10,20-100:10,200-1000:100"`` into an
    ordered, de-duplicated list of positive ints.

    Grammar (comma-separated segments):
        N                  single level
        A-B                inclusive range, stride 1
        A-B:S              inclusive range, stride S
    """
    if not spec or not spec.strip():
        raise ValueError("empty levels spec")

    levels: List[int] = []
    for raw in spec.split(","):
        seg = raw.strip()
        if not seg:
            continue
        try:
            if ":" in seg:
                rng, stride_s = seg.split(":", 1)
                stride = int(stride_s)
            else:
                rng, stride = seg, 1
            if "-" in rng:
                a_s, b_s = rng.split("-", 1)
                a, b = int(a_s), int(b_s)
            else:
                a = b = int(rng)
        except ValueError as e:
            raise ValueError(f"invalid levels segment: {seg!r}") from e

        if a <= 0 or b <= 0 or stride <= 0 or b < a:
            raise ValueError(f"invalid levels segment: {seg!r}")

        n = a
        while n <= b:
            levels.append(n)
            n += stride

    # de-dup while preserving order
    seen = set()
    out: List[int] = []
    for n in levels:
        if n not in seen:
            seen.add(n)
            out.append(n)
    if not out:
        raise ValueError(f"levels spec produced no values: {spec!r}")
    return out


# ---------------------------------------------------------------------------
# Metrics data classes
# ---------------------------------------------------------------------------

@dataclass
class CallResult:
    level: int
    worker_id: int
    client_id: int
    mode: str
    start_ts: float
    end_ts: float
    latency_s: float
    success: bool
    error_type: str = ""
    error_msg: str = ""
    response_chars: int = 0
    response_preview: str = ""   # truncated response text


@dataclass
class LevelSummary:
    level: int
    mode: str
    submitted: int
    succeeded: int
    failed: int
    success_rate: float
    min_s: float
    mean_s: float
    p50_s: float
    p95_s: float
    p99_s: float
    max_s: float
    level_wall_s: float
    throughput_rps: float
    dispatch_window_s: float = 0.0
    sum_latency_s: float = 0.0
    speedup: float = 0.0
    error_breakdown: dict = field(default_factory=dict)


# ---------------------------------------------------------------------------
# Worker
# ---------------------------------------------------------------------------

RESPONSE_PREVIEW_CHARS = 2000

# Heuristics for detecting failures that client.ask() returned as plain strings
# (the SDK catches exceptions internally and returns them as "Error: ...").
_ERROR_STR_PREFIXES = ("Error:", "ERROR:", "error:")
_HTTP_CODE_RE = re.compile(r"\b(?:Error code|HTTP)\s*[:=]?\s*(\d{3})\b", re.IGNORECASE)
_429_HINT_RE = re.compile(r"\b(429|Too\s*Many\s*Requests|RateLimit|RequestBlocked|throttl)", re.IGNORECASE)
_5XX_HINT_RE = re.compile(r"\b(5\d{2}|InternalError|ServiceUnavailable|BadGateway|GatewayTimeout)\b", re.IGNORECASE)
_CONN_HINT_RE = re.compile(r"(Connection\s*(aborted|reset|refused|closed)|ConnectionResetError|ReadTimeout|ConnectTimeout|RemoteDisconnected)", re.IGNORECASE)
_TIMEOUT_HINT_RE = re.compile(r"\b(timed?\s*out|TimeoutError|Run\s+timed\s+out|exceeded\s+timeout)\b", re.IGNORECASE)
_INCOMPLETE_HINT_RE = re.compile(r"\b(failed|cancelled|incomplete|requires_action|expired)\b", re.IGNORECASE)


def classify_response_as_error(text: str) -> Optional[str]:
    """
    If `text` looks like an error returned by client.ask() (which catches
    exceptions and returns them as strings), return a short error class name;
    otherwise return None to indicate a real response.
    """
    if not text:
        return "EmptyResponse"
    s = text.lstrip()
    if not s.startswith(_ERROR_STR_PREFIXES) \
            and not _429_HINT_RE.search(s[:300]) \
            and not _5XX_HINT_RE.search(s[:300]) \
            and not _CONN_HINT_RE.search(s[:300]):
        return None  # real answer

    # It's an error — classify it.
    m = _HTTP_CODE_RE.search(s[:400])
    if m:
        code = int(m.group(1))
        if code == 429:
            return "HTTP429_RequestBlocked"
        if 500 <= code < 600:
            return f"HTTP{code}"
        return f"HTTP{code}"
    if _429_HINT_RE.search(s[:400]):
        return "HTTP429_RequestBlocked"
    if _CONN_HINT_RE.search(s[:400]):
        return "ConnectionReset"
    if _TIMEOUT_HINT_RE.search(s[:400]):
        return "Timeout"
    if _INCOMPLETE_HINT_RE.search(s[:400]):
        return "RunIncomplete"
    return "ErrorString"


def _run_one(
    client: FabricDataAgentClient,
    prompt: str,
    timeout: int,
    level: int,
    worker_id: int,
    mode: str,
    print_responses: bool = False,
) -> CallResult:
    """Run a single ask() call and return a CallResult. Never raises."""
    start = time.time()
    try:
        resp = client.ask(prompt, timeout=timeout)
        end = time.time()
        resp_str = "" if resp is None else str(resp)
        preview = resp_str[:RESPONSE_PREVIEW_CHARS]
        err_class = classify_response_as_error(resp_str)
        success = err_class is None
        if print_responses:
            truncated = "…[truncated]" if len(resp_str) > RESPONSE_PREVIEW_CHARS else ""
            tag = "✅" if success else f"❌ {err_class}"
            print(f"    ↩ level={level} worker={worker_id} {tag}: {preview}{truncated}")
        return CallResult(
            level=level,
            worker_id=worker_id,
            client_id=id(client),
            mode=mode,
            start_ts=start,
            end_ts=end,
            latency_s=end - start,
            success=success,
            response_chars=len(resp_str),
            response_preview=preview,
            error_type="" if success else (err_class or "ErrorString"),
            error_msg="" if success else preview[:500],
        )
    except BaseException as e:  # noqa: BLE001 — we want to capture everything
        end = time.time()
        return CallResult(
            level=level,
            worker_id=worker_id,
            client_id=id(client),
            mode=mode,
            start_ts=start,
            end_ts=end,
            latency_s=end - start,
            success=False,
            error_type=type(e).__name__,
            error_msg=(str(e) or repr(e))[:500],
            response_chars=0,
        )


# ---------------------------------------------------------------------------
# Per-level executor
# ---------------------------------------------------------------------------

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


def run_level(
    level: int,
    mode: str,
    client_factory: Callable[[], FabricDataAgentClient],
    master: FabricDataAgentClient,
    prompt: str,
    timeout: int,
    print_responses: bool = False,
) -> tuple[LevelSummary, List[CallResult]]:
    """Execute N = `level` concurrent calls and return (summary, per-call results)."""
    # Pre-create clients so construction time isn't counted in request latency.
    if mode == "shared":
        clients = [master] * level
    elif mode == "per-call":
        clients = [client_factory() for _ in range(level)]
    else:
        raise ValueError(f"unknown mode: {mode!r}")

    results: List[CallResult] = []
    level_start = time.time()
    with cf.ThreadPoolExecutor(max_workers=level) as pool:
        futures = [
            pool.submit(_run_one, clients[i], prompt, timeout, level, i, mode, print_responses)
            for i in range(level)
        ]
        for fut in cf.as_completed(futures):
            results.append(fut.result())
    level_wall = time.time() - level_start

    latencies = [r.latency_s for r in results if r.success]
    succeeded = sum(1 for r in results if r.success)
    failed = len(results) - succeeded
    errors: dict = {}
    for r in results:
        if not r.success:
            errors[r.error_type] = errors.get(r.error_type, 0) + 1

    start_ts = [r.start_ts for r in results] or [level_start]
    dispatch_window = max(start_ts) - min(start_ts)
    sum_latency = sum(r.latency_s for r in results)
    speedup = (sum_latency / level_wall) if level_wall > 0 else 0.0

    if latencies:
        summary = LevelSummary(
            level=level,
            mode=mode,
            submitted=level,
            succeeded=succeeded,
            failed=failed,
            success_rate=succeeded / level if level else 0.0,
            min_s=min(latencies),
            mean_s=statistics.fmean(latencies),
            p50_s=_percentile(latencies, 50),
            p95_s=_percentile(latencies, 95),
            p99_s=_percentile(latencies, 99),
            max_s=max(latencies),
            level_wall_s=level_wall,
            throughput_rps=(succeeded / level_wall) if level_wall > 0 else 0.0,
            dispatch_window_s=dispatch_window,
            sum_latency_s=sum_latency,
            speedup=speedup,
            error_breakdown=errors,
        )
    else:
        summary = LevelSummary(
            level=level,
            mode=mode,
            submitted=level,
            succeeded=0,
            failed=failed,
            success_rate=0.0,
            min_s=0.0, mean_s=0.0, p50_s=0.0, p95_s=0.0, p99_s=0.0, max_s=0.0,
            level_wall_s=level_wall,
            throughput_rps=0.0,
            dispatch_window_s=dispatch_window,
            sum_latency_s=sum_latency,
            speedup=speedup,
            error_breakdown=errors,
        )
    return summary, results


# ---------------------------------------------------------------------------
# Reporting
# ---------------------------------------------------------------------------

_SUMMARY_HEADER = [
    "level", "mode", "submitted", "succeeded", "failed", "success_rate",
    "min_s", "mean_s", "p50_s", "p95_s", "p99_s", "max_s",
    "level_wall_s", "throughput_rps",
    "dispatch_window_s", "sum_latency_s", "speedup",
    "error_breakdown",
]
_CALLS_HEADER = [
    "level", "worker_id", "client_id", "mode", "start_ts", "end_ts",
    "latency_s", "success", "error_type", "error_msg", "response_chars",
    "response_preview",
]


def _open_csv(path: str, header: List[str]) -> tuple:
    f = open(path, "w", newline="", encoding="utf-8")
    w = csv.writer(f)
    w.writerow(header)
    f.flush()
    return f, w


def _append_summary_row(writer, s: LevelSummary) -> None:
    writer.writerow([
        s.level, s.mode, s.submitted, s.succeeded, s.failed, f"{s.success_rate:.4f}",
        f"{s.min_s:.3f}", f"{s.mean_s:.3f}", f"{s.p50_s:.3f}",
        f"{s.p95_s:.3f}", f"{s.p99_s:.3f}", f"{s.max_s:.3f}",
        f"{s.level_wall_s:.3f}", f"{s.throughput_rps:.3f}",
        f"{s.dispatch_window_s:.3f}", f"{s.sum_latency_s:.3f}", f"{s.speedup:.3f}",
        json.dumps(s.error_breakdown, sort_keys=True),
    ])


def _append_call_rows(writer, calls: Iterable[CallResult]) -> None:
    for c in calls:
        writer.writerow([
            c.level, c.worker_id, c.client_id, c.mode,
            f"{c.start_ts:.6f}", f"{c.end_ts:.6f}", f"{c.latency_s:.6f}",
            int(c.success), c.error_type, c.error_msg, c.response_chars,
            c.response_preview,
        ])


def _print_level_row(s: LevelSummary) -> None:
    err_s = ",".join(f"{k}:{v}" for k, v in sorted(s.error_breakdown.items())) or "-"
    print(
        f"  level={s.level:>4d}  ok={s.succeeded:>4d}/{s.submitted:<4d}"
        f"  fail={s.failed:<3d}  sr={s.success_rate*100:5.1f}%"
        f"  p50={s.p50_s:6.2f}s  p95={s.p95_s:6.2f}s  p99={s.p99_s:6.2f}s  max={s.max_s:6.2f}s"
        f"  wall={s.level_wall_s:6.2f}s  rps={s.throughput_rps:5.2f}"
        f"  errors=[{err_s}]"
    )
    # Parallelism evidence: dispatch window + speedup vs serial equivalent
    ideal = s.submitted if s.submitted > 0 else 1
    print(
        f"        dispatch_window={s.dispatch_window_s*1000:6.1f}ms"
        f"  (all {s.submitted} submitted within this window)"
        f"  |  sum_latency={s.sum_latency_s:7.2f}s  wall={s.level_wall_s:6.2f}s"
        f"  → speedup={s.speedup:5.2f}x  (ideal={ideal:d}x)"
    )


# ---------------------------------------------------------------------------
# Sanity check
# ---------------------------------------------------------------------------

def sanity_single_call(client: FabricDataAgentClient, prompt: str, timeout: int) -> bool:
    print("\n🩺 Sanity check: single call…")
    t0 = time.time()
    try:
        resp = client.ask(prompt, timeout=timeout)
    except Exception as e:
        print(f"❌ Sanity check raised {type(e).__name__}: {e}")
        return False
    dt = time.time() - t0
    resp_str = "" if resp is None else str(resp)
    ok = bool(resp_str.strip())
    print(f"  latency={dt:.2f}s  ok={ok}  response_chars={len(resp_str)}")
    if resp_str:
        preview = resp_str[:RESPONSE_PREVIEW_CHARS]
        truncated = "…[truncated]" if len(resp_str) > RESPONSE_PREVIEW_CHARS else ""
        print("  ↩ response:")
        for line in preview.splitlines() or [preview]:
            print(f"      {line}")
        if truncated:
            print(f"      {truncated}")
    if not ok:
        print("❌ Empty response — aborting before the concurrency ramp.")
    return ok


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

DEFAULT_LEVELS = "1-10,20-100:10,200-1000:100"


def _build_argparser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Concurrency / scalability test harness for Fabric Data Agent.",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("--prompt", default="What tables are available in the lakehouse?",
                   help="Question sent by every worker.")
    p.add_argument("--levels", default=DEFAULT_LEVELS,
                   help="Ramp spec, e.g. '1-10,20-100:10,200-1000:100'.")
    p.add_argument("--mode", choices=("shared", "per-call"), default="shared",
                   help="'shared' = one client reused by all workers; "
                        "'per-call' = one _SharedAuthClient per worker (same auth).")
    p.add_argument("--timeout", type=int, default=180,
                   help="Per-call timeout (seconds) passed to client.ask().")
    p.add_argument("--failure-threshold", type=float, default=0.5,
                   help="Abort ramp when failures/N exceeds this fraction.")
    p.add_argument("--cooldown", type=float, default=5.0,
                   help="Seconds to sleep between levels.")
    p.add_argument("--output-dir", default=_DEFAULT_OUTPUT_DIR,
                   help="Directory for CSV/JSON outputs.")
    p.add_argument("--max-level", type=int, default=None,
                   help="Optional hard cap on concurrency (levels above this are skipped).")
    p.add_argument("--skip-sanity", action="store_true",
                   help="Skip the pre-ramp single-call regression check.")
    p.add_argument("--print-responses", action="store_true",
                   help="Echo each worker's response text (truncated) during the ramp. "
                        "Off by default because high concurrency would flood stdout.")
    p.add_argument("--tenant-id", default=os.getenv("TENANT_ID"),
                   help="Azure tenant ID (defaults to $TENANT_ID).")
    p.add_argument("--data-agent-url", default=os.getenv("DATA_AGENT_URL"),
                   help="Fabric Data Agent URL (defaults to $DATA_AGENT_URL).")
    return p


def main(argv: Optional[List[str]] = None) -> int:
    args = _build_argparser().parse_args(argv)

    if not args.tenant_id or not args.data_agent_url:
        print("❌ TENANT_ID and DATA_AGENT_URL must be set (env or CLI flag).")
        return 2

    try:
        levels = parse_levels(args.levels)
    except ValueError as e:
        print(f"❌ Bad --levels: {e}")
        return 2
    if args.max_level is not None:
        levels = [n for n in levels if n <= args.max_level]
        if not levels:
            print(f"❌ --max-level={args.max_level} filtered out every level in --levels.")
            return 2

    os.makedirs(args.output_dir, exist_ok=True)
    ts = time.strftime("%Y%m%d-%H%M%S")
    summary_csv_path = os.path.join(args.output_dir, f"summary_{ts}.csv")
    calls_csv_path = os.path.join(args.output_dir, f"calls_{ts}.csv")
    summary_json_path = os.path.join(args.output_dir, f"summary_{ts}.json")

    print("=" * 78)
    print("Fabric Data Agent — concurrency test")
    print("=" * 78)
    print(f"  tenant_id       : {args.tenant_id}")
    print(f"  data_agent_url  : {args.data_agent_url}")
    print(f"  prompt          : {args.prompt!r}")
    print(f"  mode            : {args.mode}")
    print(f"  timeout         : {args.timeout}s")
    print(f"  levels ({len(levels)}) : {levels}")
    print(f"  failure-threshold: {args.failure_threshold}")
    print(f"  cooldown        : {args.cooldown}s")
    print(f"  output-dir      : {args.output_dir}")
    print(f"  outputs         :\n    {summary_csv_path}\n    {calls_csv_path}\n    {summary_json_path}")

    # --- one-time auth via master client ---
    print("\n🔐 Authenticating master client (interactive browser)…")
    master = FabricDataAgentClient(
        tenant_id=args.tenant_id,
        data_agent_url=args.data_agent_url,
    )
    install_shared_auth(master)

    def client_factory() -> FabricDataAgentClient:
        return _SharedAuthClient(
            tenant_id=args.tenant_id,
            data_agent_url=args.data_agent_url,
        )

    # --- sanity check ---
    if not args.skip_sanity:
        if not sanity_single_call(master, args.prompt, args.timeout):
            return 3

    # --- ramp ---
    sum_f, sum_w = _open_csv(summary_csv_path, _SUMMARY_HEADER)
    call_f, call_w = _open_csv(calls_csv_path, _CALLS_HEADER)

    all_summaries: List[LevelSummary] = []
    all_calls: List[CallResult] = []
    aborted = False
    abort_reason = ""
    run_started = time.time()

    try:
        print("\n🚀 Starting ramp…\n")
        for i, n in enumerate(levels):
            print(f"[{i+1}/{len(levels)}] concurrency={n}  mode={args.mode}")
            summary, calls = run_level(
                level=n,
                mode=args.mode,
                client_factory=client_factory,
                master=master,
                prompt=args.prompt,
                timeout=args.timeout,
                print_responses=args.print_responses,
            )
            all_summaries.append(summary)
            all_calls.extend(calls)
            _append_summary_row(sum_w, summary)
            _append_call_rows(call_w, calls)
            sum_f.flush(); call_f.flush()
            _print_level_row(summary)

            failure_rate = 1.0 - summary.success_rate
            if failure_rate > args.failure_threshold:
                aborted = True
                abort_reason = (
                    f"failure_rate={failure_rate:.2%} exceeded threshold "
                    f"{args.failure_threshold:.2%} at level={n}"
                )
                print(f"\n⛔ Aborting further levels: {abort_reason}")
                break

            if i < len(levels) - 1 and args.cooldown > 0:
                time.sleep(args.cooldown)
    finally:
        sum_f.close(); call_f.close()

    # --- final JSON dump ---
    payload = {
        "started_ts": run_started,
        "finished_ts": time.time(),
        "args": {
            "prompt": args.prompt,
            "levels": levels,
            "mode": args.mode,
            "timeout": args.timeout,
            "failure_threshold": args.failure_threshold,
            "cooldown": args.cooldown,
            "data_agent_url": args.data_agent_url,
            "tenant_id": args.tenant_id,
        },
        "aborted": aborted,
        "abort_reason": abort_reason,
        "summaries": [asdict(s) for s in all_summaries],
        "calls": [asdict(c) for c in all_calls],
    }
    with open(summary_json_path, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, default=str)

    print("\n" + "=" * 78)
    print("Done.")
    print(f"  summary CSV : {summary_csv_path}")
    print(f"  calls CSV   : {calls_csv_path}")
    print(f"  summary JSON: {summary_json_path}")
    if aborted:
        print(f"  aborted     : {abort_reason}")
    print("=" * 78)
    return 0


# ---------------------------------------------------------------------------
# Inline sanity tests for parse_levels (run: python concurrency_test.py --self-test)
# ---------------------------------------------------------------------------

def _self_test() -> int:
    cases = [
        ("1", [1]),
        ("1-3", [1, 2, 3]),
        ("1-10,20-100:10,200-1000:100",
         [1, 2, 3, 4, 5, 6, 7, 8, 9, 10,
          20, 30, 40, 50, 60, 70, 80, 90, 100,
          200, 300, 400, 500, 600, 700, 800, 900, 1000]),
        ("5, 5, 5-7", [5, 6, 7]),
        ("10-10:3", [10]),
    ]
    bad = ["", "0", "-1", "5-1", "1-5:0", "foo", "1-a"]
    ok = True
    for spec, expect in cases:
        got = parse_levels(spec)
        if got != expect:
            print(f"FAIL parse_levels({spec!r}) -> {got} != {expect}")
            ok = False
    for spec in bad:
        try:
            parse_levels(spec)
        except ValueError:
            continue
        print(f"FAIL parse_levels({spec!r}) did not raise")
        ok = False
    print("self-test:", "ok" if ok else "FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    if len(sys.argv) == 2 and sys.argv[1] == "--self-test":
        sys.exit(_self_test())
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n⏹️  Interrupted.")
        sys.exit(130)
    except Exception:
        traceback.print_exc()
        sys.exit(1)
