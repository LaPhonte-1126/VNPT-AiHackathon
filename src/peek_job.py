"""Quick live peek at the last N steps of every trajectory in a Harbor job dir."""

import json
import pathlib
import sys


def main() -> None:
    job_dir = pathlib.Path(sys.argv[1]) if len(sys.argv) > 1 else pathlib.Path("kit/jobs/smoke_d1d6")
    last_n = int(sys.argv[2]) if len(sys.argv) > 2 else 6
    for tr_p in sorted(job_dir.rglob("trajectory.json")):
        tname = tr_p.parent.parent.name.split("__")[0]
        try:
            tr = json.loads(tr_p.read_text(encoding="utf-8"))
        except Exception as e:
            print(f"=== {tname}: read err {e} ===")
            continue
        steps = tr.get("steps", [])
        print(f"=== {tname} (total_steps={len(steps)}, last {last_n}) ===")
        for s in steps[-last_n:]:
            sid = s.get("step_id")
            mn = (s.get("model_name") or "").split("/")[-1]
            pt = (s.get("metrics") or {}).get("prompt_tokens") or 0
            tcs = [((tc.get("function_name") or tc.get("name")), str(tc.get("arguments", ""))[:100]) for tc in s.get("tool_calls", [])]
            obs = [str(o.get("content", "")).replace("\n", " ")[:95] for o in (s.get("observation") or {}).get("results", [])]
            print(f"  S{sid} [{mn} pt={pt}]: {tcs} -> {obs}")


if __name__ == "__main__":
    main()
