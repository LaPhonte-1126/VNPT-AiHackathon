"""Full-file deterministic output audit (100% coverage, 0 LLM tokens) for verifier handoff.

Replaces blind `4000 + 2000` char truncation with structured summaries + anomaly lists
computed over every row of every file in `/app/output/` plus `/tmp/work/writes.jsonl`.
"""
from __future__ import annotations

import json
from typing import Any


def build_full_output_audit_py() -> str:
    """Return a self-contained stdlib Python script auditing 100% of `/app/output/`."""
    return (
        "import collections, csv, json, os, re, sys\n"
        "if '/tmp' not in sys.path: sys.path.append('/tmp')\n"
        "root = '/app/output'\n"
        "files_report = []\n"
        "anomalies = []\n"
        "out_ids = set()\n"
        "id_re = re.compile(r'\\b[A-Z]{2,6}[-_]?\\d{2,}\\b')\n"
        "def _sample(seq):\n"
        "  n = len(seq)\n"
        "  if n <= 8: return seq\n"
        "  mid = n // 2\n"
        "  return seq[:3] + [{'_omitted': n - 8}] + seq[mid:mid+2] + seq[-3:]\n"
        "def _scan_ids(obj, acc):\n"
        "  if isinstance(obj, str):\n"
        "    for m in id_re.findall(obj): acc.add(m)\n"
        "  elif isinstance(obj, dict):\n"
        "    for k, v in obj.items(): _scan_ids(v, acc)\n"
        "  elif isinstance(obj, list):\n"
        "    for v in obj: _scan_ids(v, acc)\n"
        "def _audit_records(records, name):\n"
        "  rep = {'rows': len(records)}\n"
        "  if not records:\n"
        "    anomalies.append(f'{name}: 0 bản ghi')\n"
        "    return rep\n"
        "  if isinstance(records[0], dict):\n"
        "    null_cnt = collections.Counter()\n"
        "    num_sum = collections.Counter()\n"
        "    key_seen = collections.Counter()\n"
        "    id_keys = [k for k in records[0].keys() if str(k).strip().lower() in ('id','ma','code','sku') or str(k).strip().lower().endswith(('_id','_code')) or str(k).strip().lower().startswith(('ma_','so_'))]\n"
        "    for r in records:\n"
        "      if not isinstance(r, dict): continue\n"
        "      for k, v in r.items():\n"
        "        if v is None or (isinstance(v, str) and not v.strip()): null_cnt[str(k)] += 1\n"
        "        elif isinstance(v, (int, float)) and not isinstance(v, bool): num_sum[str(k)] += v\n"
        "      for ik in id_keys:\n"
        "        val = str(r.get(ik) or '').strip()\n"
        "        if val: key_seen[(ik, val)] += 1\n"
        "    dups = [f'{k}={v}(x{c})' for (k, v), c in key_seen.items() if c > 1]\n"
        "    if dups: anomalies.append(f'{name}: trùng khóa ' + ', '.join(dups[:8]))\n"
        "    if null_cnt: rep['null_empty'] = dict(null_cnt.most_common(6))\n"
        "    if num_sum: rep['numeric_sums'] = {k: round(v, 4) if isinstance(v, float) else v for k, v in list(num_sum.items())[:8]}\n"
        "  rep['sample'] = _sample(records)\n"
        "  return rep\n"
        "if os.path.isdir(root):\n"
        "  for dp, _, fns in os.walk(root):\n"
        "    for fn in sorted(fns):\n"
        "      p = os.path.join(dp, fn)\n"
        "      rel = os.path.relpath(p, root)\n"
        "      try:\n"
        "        sz = os.path.getsize(p)\n"
        "        low = p.lower()\n"
        "        if low.endswith('.json'):\n"
        "          raw = open(p, 'r', encoding='utf-8-sig', errors='replace').read()\n"
        "          data = json.loads(raw)\n"
        "          _scan_ids(data, out_ids)\n"
        "          entry = {'file': rel, 'bytes': sz, 'type': type(data).__name__}\n"
        "          if isinstance(data, list):\n"
        "            entry.update(_audit_records(data, rel))\n"
        "          elif isinstance(data, dict):\n"
        "            entry['keys'] = list(data.keys())[:20]\n"
        "            entry['scalar'] = {k: v for k, v in list(data.items())[:15] if not isinstance(v, (list, dict))}\n"
        "            lists = {k: _audit_records(v, f'{rel}.{k}') for k, v in data.items() if isinstance(v, list)}\n"
        "            if lists: entry['lists'] = lists\n"
        "          files_report.append(entry)\n"
        "        elif low.endswith('.csv'):\n"
        "          raw = open(p, 'r', encoding='utf-8-sig', errors='replace').read()\n"
        "          rows = list(csv.reader(raw.splitlines()))\n"
        "          blank_tail = 0\n"
        "          for r in reversed(rows):\n"
        "            if not any(c.strip() for c in r): blank_tail += 1\n"
        "            else: break\n"
        "          if blank_tail: anomalies.append(f'{rel}: {blank_tail} dòng trống cuối CSV')\n"
        "          hdr = rows[0] if rows else []\n"
        "          body = [r for r in rows[1:] if any(c.strip() for c in r)]\n"
        "          bad_cols = sum(1 for r in body if len(r) != len(hdr))\n"
        "          if bad_cols: anomalies.append(f'{rel}: {bad_cols} dòng lệch số cột so với header ({len(hdr)})')\n"
        "          recs = [dict(zip(hdr, r)) for r in body] if hdr else []\n"
        "          for rec in recs: _scan_ids(rec, out_ids)\n"
        "          entry = {'file': rel, 'bytes': sz, 'header': hdr[:20], 'bad_cols': bad_cols}\n"
        "          entry.update(_audit_records(recs, rel))\n"
        "          files_report.append(entry)\n"
        "        elif low.endswith(('.xlsx', '.xls')):\n"
        "          import vnpt_kit\n"
        "          smap = vnpt_kit.read_xlsx_sheets(p)\n"
        "          sh_rep = {}\n"
        "          for sn in list(smap.keys())[:5]:\n"
        "            tbl = vnpt_kit.read_table(p, sheet=sn)\n"
        "            _scan_ids(tbl, out_ids)\n"
        "            sh_rep[sn] = _audit_records(tbl, f'{rel}[{sn}]')\n"
        "          ferrs = [e for e in (getattr(vnpt_kit, '_scan_xlsx_formula_errors', lambda _: [])(p) or [])]\n"
        "          if ferrs: anomalies.append(f'{rel}: lỗi công thức Excel ' + ', '.join(str(x) for x in ferrs[:6]))\n"
        "          files_report.append({'file': rel, 'bytes': sz, 'sheets': sh_rep})\n"
        "        elif sz <= 200000:\n"
        "          txt = open(p, 'r', encoding='utf-8-sig', errors='replace').read()\n"
        "          _scan_ids(txt, out_ids)\n"
        "          lines = txt.splitlines()\n"
        "          files_report.append({'file': rel, 'bytes': sz, 'lines': len(lines), 'head': lines[:5], 'tail': lines[-5:]})\n"
        "        else:\n"
        "          files_report.append({'file': rel, 'bytes': sz, 'note': 'large_binary_or_text'})\n"
        "      except Exception as e:\n"
        "        anomalies.append(f'{rel}: lỗi đọc {type(e).__name__}: {e}')\n"
        "mut_lines = []\n"
        "mut_ids = set()\n"
        "mut_err = 0\n"
        "mut_ok2 = 0\n"
        "mp = '/tmp/work/writes.jsonl'\n"
        "if os.path.isfile(mp):\n"
        "  try:\n"
        "    for ln in open(mp, 'r', encoding='utf-8', errors='replace'):\n"
        "      s = ln.strip()\n"
        "      if not s: continue\n"
        "      mut_lines.append(s)\n"
        "      _scan_ids(s, mut_ids)\n"
        "      try:\n"
        "        mo = json.loads(s)\n"
        "        st = int(mo.get('status') or 0)\n"
        "        if st >= 400: mut_err += 1\n"
        "        if 200 <= st < 300 and mo.get('ok') is not False: mut_ok2 += 1\n"
        "      except Exception: pass\n"
        "  except Exception: pass\n"
        "missing_in_out = sorted(mut_ids - out_ids)[:12] if (mut_ids and out_ids) else []\n"
        "missing_in_mut = sorted(out_ids - mut_ids)[:12] if (mut_ids and out_ids) else []\n"
        "if mut_err and mut_ok2 == 0: anomalies.append(f'writes.jsonl: {mut_err} lệnh ghi trả HTTP >=400')\n"
        "checklist_obj = None\n"
        "cp = '/tmp/work/checklist.json'\n"
        "if os.path.isfile(cp):\n"
        "  try:\n"
        "    if os.path.getsize(cp) <= 65536:\n"
        "      _co = json.loads(open(cp, 'r', encoding='utf-8-sig', errors='replace').read())\n"
        "      if isinstance(_co, list):\n"
        "        checklist_obj = _co[:200]\n"
        "      elif isinstance(_co, dict) and isinstance(_co.get('items'), list):\n"
        "        checklist_obj = {'items': _co['items'][:200]}\n"
        "  except Exception: pass\n"
        "print(json.dumps({\n"
        "  'files': files_report,\n"
        "  'anomalies': anomalies,\n"
        "  'writes_total': len(mut_lines),\n"
        "  'writes_ok2': mut_ok2,\n"
        "  'writes_err': mut_err,\n"
        "  'writes_tail': mut_lines[-10:],\n"
        "  'id_cross_check': {'mut_only': missing_in_out, 'out_only': missing_in_mut},\n"
        "  'checklist': checklist_obj,\n"
        "}, ensure_ascii=False))\n"
    )


def build_checklist_audit_summary(
    checklist_obj: Any,
    *,
    surface_type: str = "biz_only",
    writes_total: int = 0,
    bash_write_count: int = 0,
    gui_write_count: int = 0,
) -> str:
    """Summarize optional `/tmp/work/checklist.json` with default-FAIL ratchet checks (0 LLM tokens)."""
    if checklist_obj is None:
        return ""
    if isinstance(checklist_obj, dict):
        raw_items = checklist_obj.get("items")
    elif isinstance(checklist_obj, list):
        raw_items = checklist_obj
    else:
        return ""
    if not isinstance(raw_items, list):
        return ""
    items = [it for it in raw_items if isinstance(it, dict)]
    if not items:
        return ""

    surf = str(surface_type or "biz_only").strip().lower()
    wt = max(0, int(writes_total or 0))
    bwc = max(0, int(bash_write_count or 0))
    gwc = max(0, int(gui_write_count or 0))
    biz_no_writes = (surf == "biz_only" and wt == 0 and bwc == 0)
    gui_no_writes = (surf in ("x11", "http_gui", "gui_api") and gwc == 0)

    counts = {"verified": 0, "written": 0, "in_progress": 0, "pending": 0}
    unverified_claims: list[str] = []
    for idx, it in enumerate(items):
        item_id = str(it.get("id") or it.get("item_id") or f"#{idx + 1}").strip()[:48]
        st = str(it.get("status") or "pending").strip().lower()
        if st not in counts:
            st = "pending"
        counts[st] += 1
        if st in ("written", "verified"):
            ev_ref = it.get("evidence_ref")
            has_ev = bool(ev_ref.strip()) if isinstance(ev_ref, str) else bool(ev_ref)
            reasons: list[str] = []
            if not has_ev:
                reasons.append("thiếu evidence_ref")
            if biz_no_writes:
                reasons.append("biz_only writes=0")
            elif gui_no_writes:
                reasons.append("gui_writes=0")
            if reasons:
                unverified_claims.append(f"{item_id}({', '.join(reasons)})")

    base = (
        f"CHECKLIST_AUDIT: total={len(items)}, verified={counts['verified']}, "
        f"written={counts['written']}, pending={counts['pending']}"
    )
    if counts["in_progress"]:
        base += f", in_progress={counts['in_progress']}"
    if unverified_claims:
        base += f" | UNVERIFIED_CLAIM ({len(unverified_claims)}): " + "; ".join(unverified_claims[:10])
    return base


def format_audit_for_verifier(
    audit: dict[str, Any],
    out_check: str,
    surface_type: str = "biz_only",
    gui_write_count: int = 0,
    bash_write_count: int = 0,
    checklist_summary: str = "",
) -> tuple[str, str]:
    """Format full-coverage audit dict into `(preview, evidence)` for zero-history red-team."""
    files = audit.get("files") or []
    anomalies = audit.get("anomalies") or []
    cross = audit.get("id_cross_check") or {}
    writes_total = int(audit.get("writes_total") or 0)
    writes_err = int(audit.get("writes_err") or 0)
    writes_tail = audit.get("writes_tail") or []
    surf = str(surface_type or "biz_only").strip().lower()
    gui_wc = max(0, int(gui_write_count or 0))
    bash_wc = max(0, int(bash_write_count or 0))

    preview = json.dumps(
        {
            "full_file_audit": files,
            "anomalies": anomalies,
            "id_cross_check": cross,
        },
        ensure_ascii=False,
    )
    if len(preview) > 5800:
        preview = preview[:5800] + " ...[cắt phần mẫu, toàn bộ thống kê/anomaly ở đầu]"

    ev_lines = [f"OUT_CHECK: {out_check}"]
    ev_lines.append(f"ANOMALIES ({len(anomalies)}): " + ("; ".join(str(x) for x in anomalies[:12]) if anomalies else "không"))
    if cross.get("mut_only") or cross.get("out_only"):
        ev_lines.append(
            f"CODE_OVERLAP_REF (chỉ tham khảo mẫu mã, có thể gồm SKU sản phẩm): mut_only={cross.get('mut_only', [])}, out_only={cross.get('out_only', [])}"
        )
    if surf == "biz_only":
        if writes_total == 0 and bash_wc == 0:
            ev_lines.append("WRITES_LOG: total=0 (chưa có lệnh POST/PUT/PATCH/DELETE nào ghi lên web/API — nếu đề yêu cầu duyệt/từ chối/cập nhật/gửi thư thì ĐÂY LÀ BLOCKER!)")
        elif writes_total == 0:
            ev_lines.append(f"WRITES_LOG: total=0 (chưa ghi nhận qua writes.jsonl; bash_write_count={bash_wc})")
        else:
            ev_lines.append(f"WRITES_LOG: total={writes_total}, err_4xx_5xx={writes_err}")
    elif surf in ("x11", "http_gui", "gui_api"):
        if gui_wc == 0:
            ev_lines.append("GUI_WRITES_OBSERVED: count=0 (chưa ghi nhận thao tác ghi qua GUI — nếu đề yêu cầu thay đổi trạng thái trên giao diện thì kiểm tra lại)")
        else:
            ev_lines.append(f"GUI_WRITES_OBSERVED: count={gui_wc}")
        if writes_total > 0:
            ev_lines.append(f"WRITES_LOG: total={writes_total}, err_4xx_5xx={writes_err}")
    elif surf == "pure_cli":
        if writes_total > 0:
            ev_lines.append(f"WRITES_LOG: total={writes_total}, err_4xx_5xx={writes_err}")
        else:
            ev_lines.append("WRITES_LOG: n/a (pure_cli)")
    else:
        ev_lines.append(f"WRITES_LOG: total={writes_total}, err_4xx_5xx={writes_err}")
    if writes_tail:
        ev_lines.append("WRITES_TAIL:\n" + "\n".join(str(x)[:200] for x in writes_tail[-8:]))
    eff_checklist = str(checklist_summary or "").strip()
    if not eff_checklist and audit.get("checklist") is not None:
        eff_checklist = build_checklist_audit_summary(
            audit.get("checklist"),
            surface_type=surf,
            writes_total=writes_total,
            bash_write_count=bash_wc,
            gui_write_count=gui_wc,
        )
    if eff_checklist:
        ev_lines.append(eff_checklist)
    return preview, "\n".join(ev_lines)
