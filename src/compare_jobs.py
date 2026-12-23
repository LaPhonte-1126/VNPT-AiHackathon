"""Compare two Harbor job directories side by side (stdlib only)."""

from __future__ import annotations

import argparse
import json
import pathlib
import statistics
from datetime import datetime


def _parse_iso(ts: str | None) -> float | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def load_job(job_dir: pathlib.Path) -> dict[str, dict]:
    records: dict[str, dict] = {}
    for res_path in sorted(job_dir.glob("*/result.json")):
        try:
            r = json.loads(res_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            continue
        task = r.get("task_name") or res_path.parent.name.split("__")[0]
        ae = r.get("agent_execution") or {}
        t0, t1 = _parse_iso(ae.get("started_at")), _parse_iso(ae.get("finished_at"))
        dur = max(0.0, t1 - t0) if (t0 is not None and t1 is not None) else 0.0
        err = bool(r.get("exception_info"))

        fin = False
        steps = 0
        tok = 0
        pts: list[int] = []
        gui = 0
        mod_err = fnf_err = attr_err = t124_err = soft_err = 0

        tr_files = list(res_path.parent.rglob("trajectory.json"))
        if tr_files:
            try:
                tr = json.loads(tr_files[0].read_text(encoding="utf-8"))
                st_list = tr.get("steps") or []
                steps = len(st_list)
                for s in st_list:
                    pt = (s.get("metrics") or {}).get("prompt_tokens") or 0
                    if pt > 0:
                        pts.append(int(pt))
                    for tc in s.get("tool_calls") or []:
                        fn = tc.get("function_name", "")
                        if fn == "finish":
                            fin = True
                        if fn in ("gui_desktop", "x11_gui"):
                            gui += 1
                    for ob in (s.get("observation") or {}).get("results") or []:
                        c = str(ob.get("content", ""))
                        if "ModuleNotFoundError" in c:
                            mod_err += 1
                        if "FileNotFoundError" in c or "No such file or directory" in c:
                            fnf_err += 1
                        if "AttributeError" in c:
                            attr_err += 1
                        if "exit_code=124" in c:
                            t124_err += 1
                        if "Không có thao tác" in c or '"error"' in c:
                            soft_err += 1
                fm = tr.get("final_metrics") or {}
                tok = int((fm.get("total_prompt_tokens") or 0) + (fm.get("total_completion_tokens") or 0))
            except (OSError, json.JSONDecodeError):
                pass

        records[task] = dict(
            task=task,
            fin=fin,
            err=err,
            dur=dur,
            steps=steps,
            tok=tok,
            pt_p50=int(statistics.median(pts)) if pts else 0,
            pt_max=max(pts) if pts else 0,
            gui=gui,
            mod=mod_err,
            fnf=fnf_err,
            attr=attr_err,
            t124=t124_err,
            soft=soft_err,
        )
    return records


def _summarize(label: str, items: list[dict]) -> str:
    n = len(items)
    if not n:
        return f"{label}: 0 tasks"
    fin = sum(1 for x in items if x["fin"])
    err = sum(1 for x in items if x["err"])
    avg_dur = sum(x["dur"] for x in items) / n
    avg_st = sum(x["steps"] for x in items) / n
    avg_tok = sum(x["tok"] for x in items) / n
    max_p50 = max(x["pt_p50"] for x in items)
    max_pt = max(x["pt_max"] for x in items)
    return (
        f"{label:14s} n={n:3d} fin={fin:2d}/{n:2d} err={err:2d} avg_s={avg_dur:5.1f} "
        f"avg_st={avg_st:4.1f} avg_tok={avg_tok:9,.0f} pt_p50_max={max_p50:6,} pt_max={max_pt:6,} "
        f"mod={sum(x['mod'] for x in items)} fnf={sum(x['fnf'] for x in items)} "
        f"attr={sum(x['attr'] for x in items)} t124={sum(x['t124'] for x in items)} "
        f"soft={sum(x['soft'] for x in items)} gui={sum(x['gui'] for x in items)}"
    )


def _err_tags(x: dict) -> str:
    tags = []
    for k in ("mod", "fnf", "attr", "t124", "soft"):
        if x[k]:
            tags.append(f"{k}={x[k]}")
    return ",".join(tags) or "clean"


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("base_dir", type=pathlib.Path)
    ap.add_argument("new_dir", type=pathlib.Path)
    ap.add_argument("--only-common", action="store_true")
    args = ap.parse_args()

    base = load_job(args.base_dir)
    new = load_job(args.new_dir)
    common = sorted(set(base) & set(new))
    b_items = [base[k] for k in common] if args.only_common else list(base.values())
    n_items = [new[k] for k in common] if args.only_common else list(new.values())

    print(_summarize(args.base_dir.name, b_items))
    print(_summarize(args.new_dir.name, n_items))
    print(f"\nCOMMON TASKS ({len(common)}):")
    for k in common:
        b, n = base[k], new[k]
        print(
            f"  {k}: "
            f"fin={b['fin']}->{n['fin']} | "
            f"s={b['dur']:.0f}->{n['dur']:.0f} | "
            f"st={b['steps']}->{n['steps']} | "
            f"tok={b['tok']//1000}K->{n['tok']//1000}K | "
            f"ptmax={b['pt_max']//1000}K->{n['pt_max']//1000}K | "
            f"gui={b['gui']}->{n['gui']} | "
            f"err={_err_tags(b)}->{_err_tags(n)}"
        )


if __name__ == "__main__":
    main()
