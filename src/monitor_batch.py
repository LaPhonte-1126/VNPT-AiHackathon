"""Real-time monitor and analyzer for Track 2 Harbor job directories.

Usage:
    python src/monitor_batch.py kit/jobs/exp_terminus2_examples
    python src/monitor_batch.py kit/jobs/b0001 --json-out src/last_report.json
"""
from __future__ import annotations

import argparse
import collections
import datetime as dt
import json
import pathlib
import re
import sys
from typing import Any

from job_metrics import agent_elapsed_sec, iter_trial_dirs, parse_iso

QUOTA_TOKENS = 150_000_000
MODEL_DAILY_QUOTAS = {
    "v-pro": 40_000_000,
    "v-swift": 50_000_000,
    "v-flash": 60_000_000,
}
GUARD_MARKERS = {
    "IDEMPOTENT_SKIP": re.compile(r"IDEMPOTENT_SKIP"),
    "NEAR_DUPLICATE_SKIP": re.compile(r"NEAR_DUPLICATE_SKIP"),
    "[PAGINATION INCOMPLETE]": re.compile(r"\[PAGINATION INCOMPLETE\]"),
    "[PARTIAL BATCH": re.compile(r"\[PARTIAL BATCH"),
    "[OCR COVERAGE": re.compile(r"\[OCR COVERAGE"),
    "429/RateLimit": re.compile(r"\b429\b|RateLimit", re.IGNORECASE),
    "pro-esc:": re.compile(r"pro-esc:"),
}


def _iter_strings(value: Any):
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _iter_strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _iter_strings(item)


def _model_family(model: str) -> str | None:
    family = model.rsplit("/", 1)[-1].casefold()
    return family if family in MODEL_DAILY_QUOTAS else None


def read_json(path: pathlib.Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except Exception:
        return None


def extract_trajectory_metrics(trial_dir: pathlib.Path) -> dict[str, Any]:
    """Pull step count, token usage, model calls, and errors from trajectory.json."""
    traj_candidates = [
        trial_dir / "agent" / "trajectory.json",
        trial_dir / "agent" / "trajectory.jsonl",
    ]
    steps = 0
    prompt_tokens = 0
    completion_tokens = 0
    total_tokens = 0
    models: collections.Counter[str] = collections.Counter()
    model_calls: collections.Counter[str] = collections.Counter()
    model_tokens: collections.Counter[str] = collections.Counter()
    guard_counts: collections.Counter[str] = collections.Counter()
    last_error = None
    last_msg = ""

    tpath = next((p for p in traj_candidates if p.is_file()), None)
    if tpath is None:
        return {
            "has_trajectory": False,
            "steps": 0,
            "prompt_tokens": 0,
            "completion_tokens": 0,
            "total_tokens": 0,
            "models": {},
            "model_calls": {},
            "model_tokens": {},
            "guard_counts": {},
            "last_error": None,
            "last_msg": "",
        }

    data = read_json(tpath)
    if isinstance(data, dict):
        step_list = data.get("steps") or []
        if isinstance(step_list, list):
            steps = len(step_list)
            for s in step_list:
                if not isinstance(s, dict):
                    continue
                m = s.get("metrics") or {}
                if isinstance(m, dict):
                    pt = m.get("prompt_tokens") or m.get("input_tokens") or 0
                    ct = m.get("completion_tokens") or m.get("output_tokens") or 0
                    pt_i = int(pt) if isinstance(pt, (int, float)) else 0
                    ct_i = int(ct) if isinstance(ct, (int, float)) else 0
                    prompt_tokens += pt_i
                    completion_tokens += ct_i
                    tt = m.get("total_tokens")
                    if pt_i + ct_i > 0:
                        total_tokens += pt_i + ct_i
                        step_tokens = pt_i + ct_i
                    elif isinstance(tt, (int, float)):
                        total_tokens += int(tt)
                        step_tokens = int(tt)
                    else:
                        step_tokens = 0
                model = s.get("model_name") or s.get("model")
                if model:
                    model_name = str(model)
                    models[model_name] += 1
                    family = _model_family(model_name)
                    if family:
                        model_calls[family] += 1
                        model_tokens[family] += step_tokens if isinstance(m, dict) else 0
                for call in s.get("tool_calls") or []:
                    if not isinstance(call, dict):
                        continue
                    arguments = "\n".join(_iter_strings(call.get("arguments")))
                    for name in ("save_plan", "apply_plan"):
                        if f"{name}(" in arguments:
                            guard_counts[name] += 1
                obs = s.get("observation") or {}
                for r in (obs.get("results") or []) if isinstance(obs, dict) else ():
                    c = r.get("content") or "" if isinstance(r, dict) else ""
                    if not isinstance(c, str):
                        c = str(c)
                    if isinstance(c, str):
                        for marker, pattern in GUARD_MARKERS.items():
                            if pattern.search(c):
                                guard_counts[marker] += 1
                    if any(k in c for k in ("Traceback", "exit_code=1", "exit_code=124", "Lỗi ")):
                        lines_e = [ln.strip() for ln in c.splitlines() if ln.strip()]
                        if lines_e:
                            last_error = lines_e[-1][:160]
            if step_list and isinstance(step_list[-1], dict):
                last_msg = str(step_list[-1].get("message") or "")[:200]
        final = data.get("final_metrics") or {}
        if isinstance(final, dict):
            if prompt_tokens == 0:
                prompt_tokens = int(final.get("total_prompt_tokens") or 0)
            if completion_tokens == 0:
                completion_tokens = int(final.get("total_completion_tokens") or 0)
            if total_tokens == 0:
                total_tokens = int(final.get("total_tokens") or 0)

    if total_tokens == 0:
        total_tokens = prompt_tokens + completion_tokens

    return {
        "has_trajectory": True,
        "steps": steps,
        "prompt_tokens": prompt_tokens,
        "completion_tokens": completion_tokens,
        "total_tokens": total_tokens,
        "models": dict(models),
        "model_calls": dict(model_calls),
        "model_tokens": dict(model_tokens),
        "guard_counts": dict(guard_counts),
        "last_error": last_error,
        "last_msg": last_msg.replace("\n", " "),
    }


def analyze_job(job_dir: pathlib.Path) -> dict[str, Any]:
    job_res = read_json(job_dir / "result.json") or {}
    job_cfg = read_json(job_dir / "config.json") or {}
    trial_dirs = iter_trial_dirs(job_dir)
    n_total = job_res.get("n_total_trials") or len(trial_dirs)

    trials: list[dict[str, Any]] = []
    for entry in trial_dirs:
        task_name = entry.name.split("__")[0]
        domain = task_name.split(".")[0]
        res = read_json(entry / "result.json")
        reward_json = read_json(entry / "verifier" / "reward.json")
        checks_json = read_json(entry / "verifier" / "checks.json")
        traj = extract_trajectory_metrics(entry)

        elapsed_s = agent_elapsed_sec(res)

        status = "running"
        exc_type = None
        exc_msg = None
        rewards: dict[str, Any] = {}
        if res is not None:
            ei = res.get("exception_info")
            if ei:
                status = "error"
                exc_type = ei.get("exception_type") if isinstance(ei, dict) else str(ei)
                exc_msg = (ei.get("exception_message") if isinstance(ei, dict) else "") or ""
            elif res.get("finished_at"):
                status = "done"
            vr = res.get("verifier_result") or {}
            if isinstance(vr, dict) and isinstance(vr.get("rewards"), dict):
                rewards = vr["rewards"]
        if not rewards and isinstance(reward_json, dict):
            rewards = reward_json

        # Fallback token info from result.json agent_result
        ar = (res or {}).get("agent_result") or {}
        if traj["total_tokens"] == 0 and isinstance(ar, dict):
            pt = ar.get("n_input_tokens") or 0
            ct = ar.get("n_output_tokens") or 0
            if isinstance(pt, (int, float)):
                traj["prompt_tokens"] = int(pt)
            if isinstance(ct, (int, float)):
                traj["completion_tokens"] = int(ct)
            traj["total_tokens"] = traj["prompt_tokens"] + traj["completion_tokens"]

        failed_checks: list[str] = []
        if isinstance(checks_json, dict):
            for k, v in checks_json.items():
                if isinstance(v, dict) and v.get("passed") is False:
                    failed_checks.append(f"{k}: {str(v.get('detail') or v.get('message') or '')[:80]}")
        elif isinstance(checks_json, list):
            for item in checks_json:
                if isinstance(item, dict) and item.get("passed") is False:
                    failed_checks.append(
                        f"{item.get('id') or item.get('name')}: {str(item.get('detail') or item.get('message') or '')[:80]}"
                    )

        trials.append({
            "trial_dir": entry.name,
            "task": task_name,
            "domain": domain,
            "status": status,
            "elapsed_s": round(elapsed_s, 1) if elapsed_s is not None else None,
            "rewards": rewards,
            "exception_type": exc_type,
            "exception_msg": str(exc_msg)[:200] if exc_msg else None,
            "steps": traj["steps"],
            "prompt_tokens": traj["prompt_tokens"],
            "completion_tokens": traj["completion_tokens"],
            "total_tokens": traj["total_tokens"],
            "models": traj["models"],
            "model_calls": traj["model_calls"],
            "model_tokens": traj["model_tokens"],
            "guard_counts": traj["guard_counts"],
            "has_trajectory": traj["has_trajectory"],
            "last_error": traj["last_error"],
            "failed_checks": failed_checks[:6],
            "last_msg": traj["last_msg"],
        })

    done_trials = [t for t in trials if t["status"] in ("done", "error")]
    times = [t["elapsed_s"] for t in done_trials if t["elapsed_s"] is not None]
    total_tok = sum(t["total_tokens"] for t in trials)
    done_tok = sum(t["total_tokens"] for t in done_trials)
    avg_tok = (done_tok / len(done_trials)) if done_trials else 0
    avg_time = (sum(times) / len(times)) if times else 0
    projected_100_tok = avg_tok * 100

    by_domain: dict[str, dict[str, Any]] = collections.defaultdict(
        lambda: {"done": 0, "err": 0, "running": 0, "rewards": [], "tokens": 0, "times": []}
    )
    exc_counts: collections.Counter[str] = collections.Counter()
    model_calls: collections.Counter[str] = collections.Counter()
    model_tokens: collections.Counter[str] = collections.Counter()
    guard_counts: collections.Counter[str] = collections.Counter()
    for t in trials:
        d = by_domain[t["domain"]]
        if t["status"] == "done":
            d["done"] += 1
        elif t["status"] == "error":
            d["err"] += 1
            if t["exception_type"]:
                exc_counts[t["exception_type"]] += 1
        else:
            d["running"] += 1
        if "reward" in t["rewards"] and isinstance(t["rewards"]["reward"], (int, float)):
            d["rewards"].append(float(t["rewards"]["reward"]))
        d["tokens"] += t["total_tokens"]
        if t["elapsed_s"] is not None:
            d["times"].append(t["elapsed_s"])
        model_calls.update(t["model_calls"])
        model_tokens.update(t["model_tokens"])
        guard_counts.update(t["guard_counts"])

    projected_model_burn = {
        model: {
            "tokens": model_tokens[model],
            "calls": model_calls[model],
            "projected_100_tokens": round(
                sum(t["model_tokens"].get(model, 0) for t in done_trials) / len(done_trials) * 100
            ) if done_trials else 0,
            "daily_quota_tokens": quota,
            "projected_pct_daily_quota": round(
                (
                    sum(t["model_tokens"].get(model, 0) for t in done_trials)
                    / len(done_trials)
                    * 100
                    / quota
                    * 100
                ),
                1,
            ) if done_trials else 0.0,
        }
        for model, quota in MODEL_DAILY_QUOTAS.items()
    }
    last_exception_type = next(
        (t["exception_type"] for t in reversed(trials) if t["exception_type"]),
        None,
    )

    return {
        "job_dir": str(job_dir),
        "agent": (job_cfg.get("agents") or [{}])[0].get("name") or (job_cfg.get("agents") or [{}])[0].get("import_path"),
        "n_total": n_total,
        "n_seen": len(trials),
        "n_done": sum(1 for t in trials if t["status"] == "done"),
        "n_error": sum(1 for t in trials if t["status"] == "error"),
        "n_running": sum(1 for t in trials if t["status"] == "running"),
        "avg_elapsed_s": round(avg_time, 1),
        "total_tokens": total_tok,
        "avg_tokens_per_done": round(avg_tok),
        "projected_100_tokens": round(projected_100_tok),
        "projected_100_pct_quota": round(projected_100_tok / QUOTA_TOKENS * 100, 1),
        "exceptions": dict(exc_counts),
        "exception_count": sum(exc_counts.values()),
        "last_exception_type": last_exception_type,
        "model_burn": projected_model_burn,
        "guard_counts": dict(guard_counts),
        "by_domain": {
            k: {
                "done": v["done"],
                "err": v["err"],
                "running": v["running"],
                "avg_reward": round(sum(v["rewards"]) / len(v["rewards"]), 3) if v["rewards"] else None,
                "tokens": v["tokens"],
                "avg_s": round(sum(v["times"]) / len(v["times"]), 1) if v["times"] else None,
            }
            for k, v in sorted(by_domain.items())
        },
        "trials": trials,
    }


def print_report(rep: dict[str, Any]) -> None:
    print(f"JOB: {rep['job_dir']} | agent={rep['agent']}")
    print(
        f"PROGRESS: done={rep['n_done']} err={rep['n_error']} running={rep['n_running']} "
        f"/ seen={rep['n_seen']} (total={rep['n_total']})"
    )
    print(
        f"SPEED & TOKENS: avg_s={rep['avg_elapsed_s']}s | total_tok={rep['total_tokens']:,} | "
        f"avg_tok={rep['avg_tokens_per_done']:,} | proj_100={rep['projected_100_tokens']:,} "
        f"({rep['projected_100_pct_quota']}% of 150M quota)"
    )
    print("MODEL BURN (observed and projected 100 tasks vs daily quotas):")
    for model, d in rep["model_burn"].items():
        print(
            f"  {model}: calls={d['calls']:,} tok={d['tokens']:,} "
            f"proj_100={d['projected_100_tokens']:,} vs {d['daily_quota_tokens']:,}/day "
            f"({d['projected_pct_daily_quota']}%)"
        )
    if any(t["has_trajectory"] for t in rep["trials"]):
        print(f"GUARD EXECUTIONS: {rep['guard_counts']}")
    if rep["exceptions"]:
        print(f"EXCEPTIONS: {rep['exceptions']}")
    exc_last = f" last={rep['last_exception_type']}" if rep["last_exception_type"] else ""
    print(f"EXC: count={rep['exception_count']}{exc_last}")
    print("DOMAINS:")
    for dom, d in rep["by_domain"].items():
        print(
            f"  {dom}: done={d['done']} err={d['err']} run={d['running']} "
            f"avg_reward={d['avg_reward']} avg_s={d['avg_s']}s tok={d['tokens']:,}"
        )
    print("TRIALS:")
    for t in rep["trials"]:
        r = t["rewards"].get("reward")
        f = t["rewards"].get("f")
        g = t["rewards"].get("g")
        p = t["rewards"].get("p")
        score_s = f"R={r} F={f} G={g} P={p}" if r is not None else "no-grade"
        exc_s = f" EXC={t['exception_type']}" if t["exception_type"] else ""
        print(
            f"  [{t['status']:7s}] {t['task']:36s} t={t['elapsed_s']}s steps={t['steps']} "
            f"tok={t['total_tokens']:,} {score_s}{exc_s}"
        )
        for fc in t["failed_checks"][:3]:
            print(f"      FAIL: {fc}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("job_dir", type=pathlib.Path)
    parser.add_argument("--json-out", type=pathlib.Path, default=None)
    args = parser.parse_args()
    if not args.job_dir.exists():
        print(f"job_dir not found: {args.job_dir}", file=sys.stderr)
        return 1
    rep = analyze_job(args.job_dir)
    print_report(rep)
    if args.json_out:
        args.json_out.write_text(json.dumps(rep, ensure_ascii=False, indent=2), encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
