#!/usr/bin/env python3
"""Compare two VNPT agent job folders (stdlib only).

Usage:
    python src/smoke_eval.py <baseline_job> <candidate_job>

Job arguments may be folder names under kit/jobs/ or paths (absolute/relative).
"""
from __future__ import annotations

import json
import re
import sys
from collections import Counter
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional


REQUIRED_TOOLS = [
    "exec_python",
    "extract_vision",
    "run_bash",
    "read_file",
    "view_image",
    "gui_desktop",
    "x11_gui",
    "finish",
]

ERROR_PATTERNS = [
    "ModuleNotFoundError",
    "FileNotFoundError",
    "SyntaxError",
    "TypeError",
    "AttributeError",
    "KeyError",
    "exit_code=124",
    "CHẶN LẶP",
    "PROTECTED",
]


def resolve_job(arg: str) -> Path:
    p = Path(arg)
    if p.is_dir():
        return p.resolve()
    root = Path(__file__).resolve().parent.parent
    for base in (Path.cwd(), root):
        q = base / arg
        if q.is_dir():
            return q.resolve()
        q = base / "kit" / "jobs" / arg
        if q.is_dir():
            return q.resolve()
    raise SystemExit(f"Job folder not found: {arg}")


def parse_ts(value: Any) -> Optional[datetime]:
    if not value or not isinstance(value, str):
        return None
    s = value.strip()
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        return datetime.fromisoformat(s)
    except ValueError:
        return None


def percentile(values: List[float], q: float) -> float:
    if not values:
        return 0.0
    vals = sorted(values)
    if len(vals) == 1:
        return float(vals[0])
    idx = (len(vals) - 1) * q
    lo = int(idx)
    hi = min(lo + 1, len(vals) - 1)
    frac = idx - lo
    return float(vals[lo] + (vals[hi] - vals[lo]) * frac)


def median(values: List[float]) -> float:
    return percentile(values, 0.5)


def observation_text(obs: Any) -> str:
    if obs is None:
        return ""
    if isinstance(obs, str):
        return obs
    parts: List[str] = []

    def walk(x: Any) -> None:
        if isinstance(x, str):
            parts.append(x)
        elif isinstance(x, dict):
            for v in x.values():
                walk(v)
        elif isinstance(x, list):
            for v in x:
                walk(v)
        elif x is not None:
            parts.append(str(x))

    walk(obs)
    return "\n".join(parts)


def load_trial(trial_dir: Path) -> Optional[Dict[str, Any]]:
    result_path = trial_dir / "result.json"
    if not result_path.is_file():
        return None
    try:
        r = json.loads(result_path.read_text(encoding="utf-8"))
    except Exception:
        return None

    task_name = str(r.get("task_name") or "")
    if task_name.startswith("btc/"):
        task_name = task_name[len("btc/"):]
    if not task_name:
        task_name = str(r.get("trial_name") or trial_dir.name)

    exc = bool(r.get("exception_info"))

    traj_path = trial_dir / "agent" / "trajectory.json"
    steps: List[Dict[str, Any]] = []
    if traj_path.is_file():
        try:
            traj = json.loads(traj_path.read_text(encoding="utf-8"))
            steps = traj.get("steps") or []
            if not isinstance(steps, list):
                steps = []
        except Exception:
            steps = []

    agent_steps = [s for s in steps if isinstance(s, dict) and s.get("source") == "agent"]

    fin = False
    tools: Counter = Counter()
    models: Counter = Counter()
    tokens = 0
    tc_total = 0
    step_records: List[Dict[str, Any]] = []
    lat_list: List[float] = []
    errors: Counter = Counter()

    prev_ts_by_index: List[Optional[datetime]] = []
    last_ts: Optional[datetime] = None
    for s in steps:
        ts = parse_ts(s.get("timestamp")) if isinstance(s, dict) else None
        prev_ts_by_index.append(last_ts)
        if ts is not None:
            last_ts = ts

    step_positions = {id(s): i for i, s in enumerate(steps) if isinstance(s, dict)}

    for s in agent_steps:
        tcs = s.get("tool_calls") or []
        if not isinstance(tcs, list):
            tcs = []
        tc_total += len(tcs)
        for tc in tcs:
            if not isinstance(tc, dict):
                continue
            fname = tc.get("function_name") or tc.get("name") or ""
            if fname:
                tools[fname] += 1
                if fname == "finish":
                    fin = True

        model_name = s.get("model_name") or ""
        short_model = str(model_name).split("/")[-1] if model_name else "unknown"
        models[short_model] += 1

        metrics = s.get("metrics") or {}
        if not isinstance(metrics, dict):
            metrics = {}
        pt = int(metrics.get("prompt_tokens") or 0)
        ct = int(metrics.get("completion_tokens") or 0)
        tokens += pt + ct

        extra = s.get("extra") or {}
        latency: Optional[float] = None
        if isinstance(extra, dict) and extra.get("latency_sec") is not None:
            try:
                v = float(extra.get("latency_sec"))
                if v >= 0:
                    latency = v
            except (TypeError, ValueError):
                latency = None
        if latency is None:
            ts = parse_ts(s.get("timestamp"))
            pos = step_positions.get(id(s))
            prev_ts = prev_ts_by_index[pos] if pos is not None else None
            if ts is not None and prev_ts is not None:
                delta = (ts - prev_ts).total_seconds()
                if 0 < delta < 120:
                    latency = delta
        if latency is not None:
            lat_list.append(latency)
        step_records.append(
            {
                "model": short_model,
                "latency": latency,
                "pt": pt,
                "ct": ct,
            }
        )

        text = observation_text(s.get("observation"))
        if text:
            for pat in ERROR_PATTERNS:
                cnt = text.count(pat)
                if cnt:
                    errors[pat] += cnt

    out_dir = trial_dir / "artifacts" / "app" / "output"
    has_out = False
    if out_dir.is_dir():
        for p in out_dir.rglob("*"):
            if p.is_file():
                has_out = True
                break

    # Wall time from agent_execution window
    wall_s = 0.0
    ae = r.get("agent_execution") or {}
    if isinstance(ae, dict):
        start = parse_ts(ae.get("started_at"))
        end = parse_ts(ae.get("finished_at"))
        if start is not None and end is not None:
            wall_s = max(0.0, (end - start).total_seconds())
    if wall_s == 0.0:
        start = parse_ts(r.get("started_at"))
        end = parse_ts(r.get("finished_at"))
        if start is not None and end is not None:
            wall_s = max(0.0, (end - start).total_seconds())

    n_agent = len(agent_steps)
    return {
        "task_name": task_name,
        "trial_name": str(r.get("trial_name") or trial_dir.name),
        "exc": exc,
        "fin": fin,
        "has_out": has_out,
        "wall_s": wall_s,
        "steps": n_agent,
        "tc_per_step": (tc_total / n_agent) if n_agent else 0.0,
        "tokens": tokens,
        "models": models,
        "lat_list": lat_list,
        "step_records": step_records,
        "tools": tools,
        "errors": errors,
    }


def load_job(job_dir: Path) -> Dict[str, Dict[str, Any]]:
    trials: Dict[str, Dict[str, Any]] = {}
    for sub in sorted(job_dir.iterdir()):
        if not sub.is_dir():
            continue
        rec = load_trial(sub)
        if rec is None:
            continue
        if rec["task_name"] not in trials:
            trials[rec["task_name"]] = rec
    return trials


def summarize(trials: Iterable[Dict[str, Any]]) -> Dict[str, Any]:
    items = list(trials)
    n = len(items)
    lats: List[float] = []
    for t in items:
        lats.extend(t["lat_list"])
    return {
        "n": n,
        "fin": sum(1 for t in items if t["fin"]),
        "has_out": sum(1 for t in items if t["has_out"]),
        "exc": sum(1 for t in items if t["exc"]),
        "avg_wall_s": (sum(t["wall_s"] for t in items) / n) if n else 0.0,
        "avg_steps": (sum(t["steps"] for t in items) / n) if n else 0.0,
        "avg_tc": (sum(t["tc_per_step"] for t in items) / n) if n else 0.0,
        "avg_tok": (sum(t["tokens"] for t in items) / n) if n else 0.0,
        "lat_p50": percentile(lats, 0.50),
        "lat_p90": percentile(lats, 0.90),
        "lats": lats,
    }


def fmt_count(x: int, n: int) -> str:
    pct = (100.0 * x / n) if n else 0.0
    return f"{x}/{n} ({pct:.0f}%)"


def fmt_num(x: float, digits: int = 1) -> str:
    return f"{x:.{digits}f}"


def print_overall(base_s: Dict[str, Any], cand_s: Dict[str, Any], n: int) -> None:
    print(f"== Overall (overlapping tasks N={n}) ==")
    header = f"{'metric':<12} {'baseline':>18} {'candidate':>18}"
    print(header)
    print("-" * len(header))
    rows = [
        ("fin", fmt_count(base_s["fin"], n), fmt_count(cand_s["fin"], n)),
        ("has_out", fmt_count(base_s["has_out"], n), fmt_count(cand_s["has_out"], n)),
        ("exc", fmt_count(base_s["exc"], n), fmt_count(cand_s["exc"], n)),
        ("avg_wall_s", fmt_num(base_s["avg_wall_s"]), fmt_num(cand_s["avg_wall_s"])),
        ("avg_steps", fmt_num(base_s["avg_steps"], 2), fmt_num(cand_s["avg_steps"], 2)),
        ("avg_tc/step", fmt_num(base_s["avg_tc"], 2), fmt_num(cand_s["avg_tc"], 2)),
        ("avg_tok", fmt_num(base_s["avg_tok"], 0), fmt_num(cand_s["avg_tok"], 0)),
        ("lat_p50", fmt_num(base_s["lat_p50"], 2), fmt_num(cand_s["lat_p50"], 2)),
        ("lat_p90", fmt_num(base_s["lat_p90"], 2), fmt_num(cand_s["lat_p90"], 2)),
    ]
    for name, b, c in rows:
        print(f"{name:<12} {b:>18} {c:>18}")


def print_model_breakdown(cand_trials: List[Dict[str, Any]]) -> None:
    print()
    print("== Candidate model breakdown ==")
    calls: Counter = Counter()
    lats: Dict[str, List[float]] = {}
    pts: Dict[str, List[float]] = {}
    cts: Dict[str, List[float]] = {}
    for t in cand_trials:
        for rec in t["step_records"]:
            m = rec["model"]
            calls[m] += 1
            lats.setdefault(m, [])
            pts.setdefault(m, [])
            cts.setdefault(m, [])
            if rec["latency"] is not None:
                lats[m].append(rec["latency"])
            pts[m].append(rec["pt"])
            cts[m].append(rec["ct"])
    total_calls = sum(calls.values())
    if not total_calls:
        print("(no agent steps)")
        return
    header = f"{'model':<20} {'calls':>7} {'pct':>6} {'lat_p50':>9} {'lat_p90':>9} {'pt_p50':>9} {'ct_p50':>9}"
    print(header)
    print("-" * len(header))
    for m, cnt in calls.most_common():
        pct = 100.0 * cnt / total_calls
        print(
            f"{m:<20} {cnt:>7} {pct:>5.1f}% "
            f"{median(lats[m]):>9.2f} {percentile(lats[m], 0.9):>9.2f} "
            f"{median(pts[m]):>9.0f} {median(cts[m]):>9.0f}"
        )


def print_tools(base_trials: List[Dict[str, Any]], cand_trials: List[Dict[str, Any]]) -> None:
    print()
    print("== Tool usage (baseline vs candidate) ==")
    base_tools: Counter = Counter()
    cand_tools: Counter = Counter()
    for t in base_trials:
        base_tools.update(t["tools"])
    for t in cand_trials:
        cand_tools.update(t["tools"])

    shown = list(REQUIRED_TOOLS)
    extra = [k for k in (set(base_tools) | set(cand_tools)) if k not in shown]
    extra.sort(key=lambda k: (-(base_tools[k] + cand_tools[k]), k))
    shown.extend(extra[:12])

    width = max([len(k) for k in shown] + [len("tool")])
    header = f"{'tool':<{width}} {'baseline':>9} {'candidate':>10} {'delta':>9}"
    print(header)
    print("-" * len(header))
    for k in shown:
        b = base_tools.get(k, 0)
        c = cand_tools.get(k, 0)
        print(f"{k:<{width}} {b:>9} {c:>10} {c - b:>+9}")


def yn(v: bool) -> str:
    return "1" if v else "0"


def print_per_task(overlap: List[str], base: Dict[str, Dict[str, Any]], cand: Dict[str, Dict[str, Any]]) -> None:
    print()
    print("== Per-task delta (base -> cand) ==")
    task_w = min(48, max([len(t) for t in overlap] + [len("task")]))
    header = (
        f"{'task':<{task_w}} {'fin':>8} {'out':>8} {'wall_s':>15} "
        f"{'steps':>11} {'tok':>17}"
    )
    print(header)
    print("-" * len(header))
    for task in sorted(overlap):
        b = base[task]
        c = cand[task]
        name = task if len(task) <= task_w else task[: task_w - 3] + "..."
        btok = f"{b['tokens'] / 1000.0:.1f}k"
        ctok = f"{c['tokens'] / 1000.0:.1f}k"
        fin_s = f"{yn(b['fin'])}->{yn(c['fin'])}"
        out_s = f"{yn(b['has_out'])}->{yn(c['has_out'])}"
        wall_s = f"{b['wall_s']:.1f}->{c['wall_s']:.1f}"
        steps_s = f"{b['steps']}->{c['steps']}"
        tok_s = f"{btok}->{ctok}"
        print(
            f"{name:<{task_w}} {fin_s:>8} {out_s:>8} {wall_s:>15} "
            f"{steps_s:>11} {tok_s:>17}"
        )


def print_errors(base_trials: List[Dict[str, Any]], cand_trials: List[Dict[str, Any]]) -> None:
    print()
    print("== Error counts (baseline vs candidate) ==")
    base_err: Counter = Counter()
    cand_err: Counter = Counter()
    for t in base_trials:
        base_err.update(t["errors"])
    for t in cand_trials:
        cand_err.update(t["errors"])
    keys = sorted(
        set(ERROR_PATTERNS) | set(base_err) | set(cand_err),
        key=lambda k: (-(base_err[k] + cand_err[k]), ERROR_PATTERNS.index(k) if k in ERROR_PATTERNS else 999, k),
    )
    any_err = any(base_err.get(k, 0) or cand_err.get(k, 0) for k in keys)
    if not any_err:
        print("(none)")
        return
    width = max([len(k) for k in keys] + [len("error")])
    header = f"{'error':<{width}} {'baseline':>9} {'candidate':>10}"
    print(header)
    print("-" * len(header))
    for k in keys:
        b = base_err.get(k, 0)
        c = cand_err.get(k, 0)
        if b == 0 and c == 0:
            continue
        print(f"{k:<{width}} {b:>9} {c:>10}")


def main(argv: List[str]) -> int:
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

    if len(argv) != 3:
        print("Usage: python src/smoke_eval.py <baseline_job> <candidate_job>", file=sys.stderr)
        return 2

    base_dir = resolve_job(argv[1])
    cand_dir = resolve_job(argv[2])
    base_all = load_job(base_dir)
    cand_all = load_job(cand_dir)

    overlap = sorted(set(base_all) & set(cand_all))
    print(f"Baseline : {base_dir.name} ({len(base_all)} trials)")
    print(f"Candidate: {cand_dir.name} ({len(cand_all)} trials)")
    print(f"Overlap  : {len(overlap)} task(s)")

    if not overlap:
        print()
        print("== Candidate standalone summary ==")
        cand_items = [cand_all[k] for k in sorted(cand_all)]
        cs = summarize(cand_items)
        n = cs["n"]
        print(f"trials={n}")
        print(f"fin={fmt_count(cs['fin'], n)} has_out={fmt_count(cs['has_out'], n)} exc={fmt_count(cs['exc'], n)}")
        print(
            f"avg_wall_s={fmt_num(cs['avg_wall_s'])} avg_steps={fmt_num(cs['avg_steps'], 2)} "
            f"avg_tc/step={fmt_num(cs['avg_tc'], 2)} avg_tok={fmt_num(cs['avg_tok'], 0)}"
        )
        print(f"lat_p50={fmt_num(cs['lat_p50'], 2)} lat_p90={fmt_num(cs['lat_p90'], 2)}")
        print_model_breakdown(cand_items)
        print_tools([], cand_items)
        print_errors([], cand_items)
        return 0

    base_items = [base_all[k] for k in overlap]
    cand_items = [cand_all[k] for k in overlap]
    bs = summarize(base_items)
    cs = summarize(cand_items)
    n = len(overlap)

    print_overall(bs, cs, n)
    print_model_breakdown(cand_items)
    print_tools(base_items, cand_items)
    print_per_task(overlap, base_all, cand_all)
    print_errors(base_items, cand_items)
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
