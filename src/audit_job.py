"""Reusable multi-job error & non-finish auditor for VNPT Track 2 batches."""
from __future__ import annotations

import collections
import json
import pathlib
import re
import sys
from datetime import datetime

JOBS_DIR = pathlib.Path(r"C:\prc\VNPT\kit\jobs")
MOD_RE = re.compile(r"ModuleNotFoundError: No module named '([^']+)'")
FNF_RE = re.compile(r"FileNotFoundError: \[Errno \d+\] [^:]+: '([^']+)'")
SYN_RE = re.compile(r"\bSyntaxError\b")
URL_ERR_RE = re.compile(r"\bURLError\b")
KEY_ERR_RE = re.compile(r"\bKeyError\b")
GUI_400_RE = re.compile(r"gui_desktop lỗi \(rc=400|HTTP Error 400|status.?400", re.I)


def audit_job(job_name: str) -> None:
    jp = pathlib.Path(job_name) if pathlib.Path(job_name).exists() else JOBS_DIR / job_name
    if not jp.exists():
        print(f"[SKIP] Not found: {jp}")
        return
    tot = 0
    nf = 0
    exc = 0
    dom_nf: collections.Counter[str] = collections.Counter()
    dom_tot: collections.Counter[str] = collections.Counter()
    reasons: collections.Counter[str] = collections.Counter()
    mods: collections.Counter[str] = collections.Counter()
    fnfs: collections.Counter[str] = collections.Counter()
    signals: collections.Counter[str] = collections.Counter()

    for d in sorted(jp.iterdir()):
        rp = d / "result.json"
        if not rp.exists():
            continue
        r = json.loads(rp.read_text(encoding="utf-8"))
        tn = r.get("task_name", "").replace("btc/", "")
        dm = tn.split(".")[0]
        if r.get("exception_info"):
            exc += 1
            continue
        tot += 1
        dom_tot[dm] += 1
        sec = 0.0
        ae = r.get("agent_execution") or {}
        if ae.get("started_at") and ae.get("finished_at"):
            sec = (
                datetime.fromisoformat(ae["finished_at"].replace("Z", "+00:00"))
                - datetime.fromisoformat(ae["started_at"].replace("Z", "+00:00"))
            ).total_seconds()

        fin = False
        steps = 0
        tp = d / "agent" / "trajectory.json"
        if tp.exists():
            t = json.loads(tp.read_text(encoding="utf-8"))
            st = t.get("steps") or []
            steps = len(st)
            for s in st:
                for tc in s.get("tool_calls") or []:
                    if tc.get("function_name") == "finish":
                        fin = True
                obs = s.get("observation") or {}
                for res in obs.get("results") or []:
                    txt = str(res.get("content") or "")
                    for m in MOD_RE.findall(txt):
                        mods[m] += 1
                    for f in FNF_RE.findall(txt):
                        fnfs[f] += 1
                    if SYN_RE.search(txt):
                        signals["SyntaxError"] += 1
                    if URL_ERR_RE.search(txt):
                        signals["URLError"] += 1
                    if KEY_ERR_RE.search(txt):
                        signals["KeyError"] += 1
                    if GUI_400_RE.search(txt):
                        signals["gui_400"] += 1
                    if "CHẶN LẶP LỆNH" in txt:
                        signals["repeat_block"] += 1
                    if "JSON rỗng" in txt or "toàn mảng rỗng" in txt:
                        signals["empty_json"] += 1
                    if "CẢNH BÁO CÚ PHÁP PYTHON" in txt:
                        signals["py_syntax_caught"] += 1

        if not fin:
            nf += 1
            dom_nf[dm] += 1
            if steps >= 64:
                reasons["max_steps(>=64)"] += 1
            elif sec >= 530:
                reasons["soft_timeout(>=530s)"] += 1
            elif sec >= 470:
                reasons["near_timeout(470-530s)"] += 1
            else:
                reasons["early_exit(<470s)"] += 1

    print(f"=== {jp.name}: completed={tot}, exc={exc}, not_fin={nf}/{tot} ===")
    print("  BY_DOMAIN      :", {k: f"{dom_nf[k]}/{dom_tot[k]}" for k in sorted(dom_tot)})
    print("  NOT_FIN_REASONS:", dict(reasons))
    print("  SIGNALS        :", dict(signals))
    if mods:
        print("  MOD_NOT_FOUND  :", dict(mods.most_common(8)))
    if fnfs:
        print("  FNF_TOP        :", dict(fnfs.most_common(8)))


if __name__ == "__main__":
    targets = sys.argv[1:] or ["b0004", "b0005"]
    for name in targets:
        audit_job(name)
