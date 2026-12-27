#!/usr/bin/env python3
"""Compare two Harbor job directories using result.json and trajectory.json."""

from __future__ import annotations

import argparse
import json
import statistics
import sys
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Iterable

try:
    from .job_metrics import iter_trial_dirs
except ImportError:
    from job_metrics import iter_trial_dirs

GUI_TOOLS = {"gui_desktop", "x11_gui"}


@dataclass(frozen=True)
class Trial:
    task: str
    fin: bool
    err: bool
    dur: float
    steps: int
    tok: float
    pt_p50: float
    pt_max: float
    gui: int
    mod_err: int
    fnf_err: int
    attr_err: int
    t124_err: int


def _read_json(path: Path) -> Any | None:
    try:
        return json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, ValueError):
        return None


def _parse_iso(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _as_number(value: Any) -> float:
    if isinstance(value, bool) or value is None:
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    try:
        return float(value)
    except (TypeError, ValueError):
        return 0.0


def _observation_contents(node: Any) -> Iterable[str]:
    """Yield content strings from a step observation."""
    if isinstance(node, str):
        yield node
    elif isinstance(node, list):
        for item in node:
            yield from _observation_contents(item)
    elif isinstance(node, dict):
        if "content" in node:
            content = node["content"]
            if isinstance(content, str):
                yield content
            elif content is not None:
                yield from _observation_contents(content)
        for key, value in node.items():
            if key != "content" and isinstance(value, (dict, list)):
                yield from _observation_contents(value)


def _duration_seconds(result: dict[str, Any]) -> float:
    agent_exec = result.get("agent_execution")
    agent_exec = agent_exec if isinstance(agent_exec, dict) else {}
    started = _parse_iso(agent_exec.get("started_at"))
    finished = _parse_iso(agent_exec.get("finished_at"))
    if started is None or finished is None:
        started = _parse_iso(result.get("started_at"))
        finished = _parse_iso(result.get("finished_at"))
    if started is None or finished is None:
        return 0.0
    return max(0.0, (finished - started).total_seconds())


def load_trial(trial_dir: Path) -> Trial | None:
    result = _read_json(trial_dir / "result.json")
    if not isinstance(result, dict):
        return None

    task = result.get("task_name") or trial_dir.name.split("__")[0]
    task = str(task)

    tr: dict[str, Any] = {}
    traj_paths = sorted(trial_dir.rglob("trajectory.json"))
    if traj_paths:
        loaded = _read_json(traj_paths[0])
        if isinstance(loaded, dict):
            tr = loaded

    raw_steps = tr.get("steps")
    step_list = raw_steps if isinstance(raw_steps, list) else []

    fin = False
    gui = 0
    prompt_tokens: list[float] = []
    mod_err = fnf_err = attr_err = t124_err = 0

    for step in step_list:
        if not isinstance(step, dict):
            continue

        tool_calls = step.get("tool_calls")
        if isinstance(tool_calls, list):
            for tool_call in tool_calls:
                if not isinstance(tool_call, dict):
                    continue
                name = tool_call.get("function_name")
                if name == "finish":
                    fin = True
                if name in GUI_TOOLS:
                    gui += 1

        metrics = step.get("metrics")
        if isinstance(metrics, dict):
            pt = _as_number(metrics.get("prompt_tokens"))
            if pt > 0:
                prompt_tokens.append(pt)

        for content in _observation_contents(step.get("observation")):
            if "ModuleNotFoundError" in content:
                mod_err += 1
            if "FileNotFoundError" in content or "No such file or directory" in content:
                fnf_err += 1
            if "AttributeError" in content:
                attr_err += 1
            if "exit_code=124" in content:
                t124_err += 1

    final_metrics = tr.get("final_metrics")
    final_metrics = final_metrics if isinstance(final_metrics, dict) else {}
    tok = _as_number(final_metrics.get("total_prompt_tokens")) + _as_number(
        final_metrics.get("total_completion_tokens")
    )

    return Trial(
        task=task,
        fin=fin,
        err=bool(result.get("exception_info")),
        dur=_duration_seconds(result),
        steps=len(step_list),
        tok=tok,
        pt_p50=float(statistics.median(prompt_tokens)) if prompt_tokens else 0.0,
        pt_max=max(prompt_tokens) if prompt_tokens else 0.0,
        gui=gui,
        mod_err=mod_err,
        fnf_err=fnf_err,
        attr_err=attr_err,
        t124_err=t124_err,
    )


def load_job(job_dir: Path) -> list[Trial]:
    trials: list[Trial] = []
    for trial_dir in iter_trial_dirs(job_dir):
        if not (trial_dir / "result.json").is_file():
            continue
        trial = load_trial(trial_dir)
        if trial is not None:
            trials.append(trial)
    return trials


def summarize(trials: list[Trial]) -> dict[str, float | int]:
    n = len(trials)
    if n == 0:
        return {
            "tasks": 0,
            "fin": 0,
            "err": 0,
            "avg_dur": 0.0,
            "avg_steps": 0.0,
            "avg_tok": 0.0,
            "max_pt_p50": 0.0,
            "mod": 0,
            "fnf": 0,
            "attr": 0,
            "t124": 0,
            "gui": 0,
        }
    return {
        "tasks": len({t.task for t in trials}),
        "fin": sum(1 for t in trials if t.fin),
        "err": sum(1 for t in trials if t.err),
        "avg_dur": sum(t.dur for t in trials) / n,
        "avg_steps": sum(t.steps for t in trials) / n,
        "avg_tok": sum(t.tok for t in trials) / n,
        "max_pt_p50": max(t.pt_p50 for t in trials),
        "mod": sum(t.mod_err for t in trials),
        "fnf": sum(t.fnf_err for t in trials),
        "attr": sum(t.attr_err for t in trials),
        "t124": sum(t.t124_err for t in trials),
        "gui": sum(t.gui for t in trials),
    }


def _fmt_num(value: float, digits: int = 0) -> str:
    if digits == 0:
        return f"{value:,.0f}"
    return f"{value:,.{digits}f}"


def _print_summary(
    base_trials: list[Trial],
    new_trials: list[Trial],
    only_common: bool,
) -> None:
    title = "OVERALL SUMMARY"
    if only_common:
        title += " (common tasks only)"
    print(title)
    header = (
        f"{'job':<6} {'tasks':>5} {'fin':>5} {'err':>5} {'avg_dur':>8} "
        f"{'avg_steps':>9} {'avg_tok':>11} {'max_pt_p50':>10} "
        f"{'mod':>4} {'fnf':>4} {'attr':>4} {'t124':>5} {'gui':>4}"
    )
    print(header)
    print("-" * len(header))
    for label, trials in (("base", base_trials), ("new", new_trials)):
        summary = summarize(trials)
        print(
            f"{label:<6} {summary['tasks']:>5} {summary['fin']:>5} {summary['err']:>5} "
            f"{summary['avg_dur']:>8.1f} {summary['avg_steps']:>9.1f} "
            f"{_fmt_num(summary['avg_tok']):>11} {_fmt_num(summary['max_pt_p50']):>10} "
            f"{summary['mod']:>4} {summary['fnf']:>4} {summary['attr']:>4} "
            f"{summary['t124']:>5} {summary['gui']:>4}"
        )


def _fmt_tags(trials: list[Trial]) -> str:
    counts = {
        "mod": sum(t.mod_err for t in trials),
        "fnf": sum(t.fnf_err for t in trials),
        "attr": sum(t.attr_err for t in trials),
        "t124": sum(t.t124_err for t in trials),
    }
    parts = [f"{name}={count}" for name, count in counts.items() if count]
    return ",".join(parts) if parts else "-"


def _fmt_task_side(trials: list[Trial]) -> str:
    n = len(trials)
    fin_count = sum(1 for t in trials if t.fin)
    fin = ("True" if fin_count else "False") if n == 1 else f"{fin_count}/{n}"
    dur = sum(t.dur for t in trials) / n
    steps = sum(t.steps for t in trials) / n
    tok = sum(t.tok for t in trials) / n
    pt_max = max(t.pt_max for t in trials)
    steps_str = str(int(steps)) if n == 1 else f"{steps:.1f}"
    return (
        f"fin={fin}, dur={dur:.1f}s, st={steps_str}, "
        f"tok={tok:.0f}, ptmax={pt_max:.0f}, err_tags={_fmt_tags(trials)}"
    )


def _group_by_task(trials: list[Trial]) -> dict[str, list[Trial]]:
    grouped: dict[str, list[Trial]] = {}
    for trial in trials:
        grouped.setdefault(trial.task, []).append(trial)
    return grouped


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Compare two Harbor job directories."
    )
    parser.add_argument("base_job_dir", type=Path)
    parser.add_argument("new_job_dir", type=Path)
    parser.add_argument(
        "--only-common",
        action="store_true",
        help="limit the overall summary to tasks present in both jobs",
    )
    args = parser.parse_args(argv)

    for label, path in (("base", args.base_job_dir), ("new", args.new_job_dir)):
        if not path.is_dir():
            print(f"error: {label} job directory not found: {path}", file=sys.stderr)
            return 2

    base_trials = load_job(args.base_job_dir)
    new_trials = load_job(args.new_job_dir)
    base_by_task = _group_by_task(base_trials)
    new_by_task = _group_by_task(new_trials)
    common_tasks = sorted(set(base_by_task) & set(new_by_task))
    common_set = set(common_tasks)

    summary_base = base_trials
    summary_new = new_trials
    if args.only_common:
        summary_base = [t for t in base_trials if t.task in common_set]
        summary_new = [t for t in new_trials if t.task in common_set]

    print(f"Base: {args.base_job_dir}")
    print(f"New:  {args.new_job_dir}")
    print()
    _print_summary(summary_base, summary_new, args.only_common)
    print()
    print(f"PER-TASK DIFF (common tasks: {len(common_tasks)})")
    if not common_tasks:
        print("(no common tasks)")
    else:
        for task in common_tasks:
            base_side = _fmt_task_side(base_by_task[task])
            new_side = _fmt_task_side(new_by_task[task])
            print(f"{task} | base({base_side}) -> new({new_side})")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
