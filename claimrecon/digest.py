"""Daily exception digest for the billing team.

Turns one reconciliation run into what a clerk actually works from:
  - headline numbers for the day
  - a worklist grouped by action (resubmit, chase, refund, investigate)
  - which exceptions are NEW since the previous run
  - any remittance files that failed validation

Writes three files to data/digest/:
  digest_<date>.html   email body (inline styles, renders in Outlook and Gmail)
  digest_<date>.md     same content for Slack / Teams / the repo
  latest.json          machine-readable summary the orchestrator branches on

Patient identifiers are minimized: health numbers are masked to the last 3
digits and names are never included. The claim reference is enough for a
clerk to open the claim in the billing system.
"""

import html
import json
import os
import sqlite3
from collections import defaultdict
from datetime import datetime

from claimrecon.generate import DB_PATH, ROOT

DIGEST_DIR = os.path.join(ROOT, "data", "digest")

# Worklist buckets, in the order a clerk should work them
BUCKETS = [
    ("Resubmit", "Rejected claims to fix and resend", ["REJECTED"]),
    ("Chase", "Payments that never arrived", ["MISSING"]),
    ("Refund or offset", "Paid more than once or more than billed", ["DUPLICATE_PAYMENT", "OVERPAYMENT"]),
    ("Investigate", "Underpaid with no explanation, or uncertain matches",
     ["UNEXPLAINED_UNDERPAYMENT", "MISMATCHED_REFERENCE", "REDUCED", "PAID"]),
    ("Unmatched payments", "Money received that matches no claim", ["ORPHAN_PAYMENT"]),
]


def money(cents: int) -> str:
    sign = "-" if cents < 0 else ""
    return f"{sign}${abs(cents) / 100:,.2f}"


def mask_hn(hn: str) -> str:
    return f"******{hn[-3:]}" if hn else ""


def _previous_run(con, run_id: str):
    row = con.execute("""SELECT MAX(run_id) FROM reconciliation_results
                         WHERE run_id < ? AND run_id LIKE '%_triage'""", (run_id,)).fetchone()
    return row[0] if row else None


def build_digest(run_id: str = None, db_path: str = DB_PATH, out_dir: str = DIGEST_DIR,
                 files_today: dict = None) -> dict:
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    if run_id is None:
        run_id = con.execute("SELECT MAX(run_id) FROM reconciliation_results").fetchone()[0]
    prev = _previous_run(con, run_id)
    prev_queue = set()
    if prev:
        prev_queue = {(r[0], r[1]) for r in con.execute(
            "SELECT item_id, line_id FROM reconciliation_results WHERE run_id = ? AND needs_review = 1", (prev,))}

    rows = [dict(r) for r in con.execute("""
        SELECT r.*, c.accounting_number, c.service_date, c.payer, ci.fee_code, ci.billed_cents,
               p.health_number, pr.full_name AS provider,
               rl.accounting_number AS line_ref, rl.paid_cents, rl.explanatory_code, rem.source_file
        FROM reconciliation_results r
        LEFT JOIN claim_items ci      ON ci.item_id = r.item_id
        LEFT JOIN claims c            ON c.claim_id = ci.claim_id
        LEFT JOIN patients p          ON p.patient_id = c.patient_id
        LEFT JOIN providers pr        ON pr.provider_id = c.provider_id
        LEFT JOIN remittance_lines rl ON rl.line_id = r.line_id
        LEFT JOIN remittances rem     ON rem.remit_id = rl.remit_id
        WHERE r.run_id = ?""", (run_id,))]
    con.close()

    items = [r for r in rows if r["item_id"] is not None]
    queue = [r for r in rows if r["needs_review"]]
    for r in queue:
        r["is_new"] = (r["item_id"], r["line_id"]) not in prev_queue
    status_of = {s: b for b, _, ss in BUCKETS for s in ss}
    buckets = defaultdict(list)
    for r in queue:
        buckets[status_of.get(r["status"], "Investigate")].append(r)
    # Actionable even when auto-resolved: rejections, missing payments and duplicates need a person to act
    for r in rows:
        if not r["needs_review"] and r["status"] in ("REJECTED", "MISSING", "DUPLICATE_PAYMENT"):
            r["is_new"] = False
            buckets[status_of[r["status"]]].append(r)

    late = defaultdict(lambda: [0, 0])
    for r in rows:
        if r["status"] == "PENDING" and r["reason"] and "not received" in r["reason"]:
            key = r["reason"].split(" not received")[0]
            late[key][0] += 1
            late[key][1] += r["billed_cents"] or 0

    by_status = defaultdict(lambda: [0, 0])
    for r in items:
        by_status[r["status"]][0] += 1
        by_status[r["status"]][1] += r["variance_cents"]

    summary = {
        "run_id": run_id,
        "generated_at": datetime.now().isoformat(timespec="seconds"),
        "files_today": files_today or {},
        "claim_items": len(items),
        "auto_resolved_pct": round(100 * sum(1 for r in items if not r["needs_review"]) / max(len(items), 1), 1),
        "review_queue": len(queue),
        "new_in_queue": sum(1 for r in queue if r["is_new"]),
        "at_risk_cents": -sum(r["variance_cents"] for r in items
                              if r["status"] in ("REJECTED", "MISSING", "UNEXPLAINED_UNDERPAYMENT")),
        "overpaid_cents": sum(r["variance_cents"] for r in items if r["status"] in ("DUPLICATE_PAYMENT", "OVERPAYMENT")),
        "worklist": {b: len(buckets.get(b, [])) for b, _, _ in BUCKETS},
        "failed_files": (files_today or {}).get("failed_names", []),
        "late_remittances": [{"remittance": k, "claim_items": v[0], "billed_cents": v[1]}
                             for k, v in sorted(late.items())],
    }
    summary["alert"] = bool(summary["failed_files"]) or bool(late) or summary["new_in_queue"] > 50

    os.makedirs(out_dir, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d")
    md = _render_md(summary, buckets, by_status)
    with open(os.path.join(out_dir, f"digest_{stamp}.md"), "w") as f:
        f.write(md)
    with open(os.path.join(out_dir, f"digest_{stamp}.html"), "w") as f:
        f.write(_render_html(summary, buckets, by_status))
    with open(os.path.join(out_dir, "latest.json"), "w") as f:
        json.dump({**summary, "html_path": os.path.join(out_dir, f"digest_{stamp}.html"),
                   "md_path": os.path.join(out_dir, f"digest_{stamp}.md")}, f, indent=1)
    return summary


def _row_cells(r):
    ref = r["accounting_number"] or r["line_ref"] or ""
    return [
        "NEW" if r.get("is_new") else "",
        ref,
        r["provider"] or "",
        r["service_date"] or "",
        r["fee_code"] or "",
        mask_hn(r["health_number"] or ""),
        money(r["billed_cents"]) if r["billed_cents"] is not None else "",
        money(r["variance_cents"]),
        r["status"].replace("_", " ").lower(),
        (r["suggested_action"] or "").strip(),
    ]


HEAD = ["", "Claim ref", "Provider", "Service date", "Fee", "Health no.", "Billed", "Variance", "Status", "Next step"]
MAX_ROWS = 25


def _render_md(s, buckets, by_status):
    ft = s["files_today"]
    out = [f"# ClaimRecon daily digest ({s['generated_at'][:10]})", "",
           f"**{ft.get('ra_loaded', 0)}** RA files and **{ft.get('pdf_loaded', 0)}** PDF statements processed today. "
           f"{s['claim_items']:,} claim items reconciled, **{s['auto_resolved_pct']}%** auto-resolved.", "",
           f"- Review queue: **{s['review_queue']}** ({s['new_in_queue']} new since last run)",
           f"- Revenue at risk (rejected, missing, unexplained): **{money(s['at_risk_cents'])}**",
           f"- Overpayments to return: **{money(s['overpaid_cents'])}**", ""]
    if s["failed_files"]:
        out += ["> **Files that failed validation, moved to quarantine:** " + ", ".join(s["failed_files"]), ""]
    if s["late_remittances"]:
        out += ["## Remittances not received yet", "", "| Remittance | Claim items waiting | Billed |", "|---|---:|---:|"]
        out += [f"| {l['remittance']} | {l['claim_items']} | {money(l['billed_cents'])} |" for l in s["late_remittances"]]
        out.append("")
    for name, desc, _ in BUCKETS:
        rows = sorted(buckets.get(name, []), key=lambda r: (not r.get("is_new"), r["variance_cents"]))
        if not rows:
            continue
        out += [f"## {name} ({len(rows)})", f"_{desc}_", "",
                "| " + " | ".join(HEAD) + " |", "|" + "---|" * len(HEAD)]
        for r in rows[:MAX_ROWS]:
            out.append("| " + " | ".join(c.replace("|", "/") for c in _row_cells(r)) + " |")
        if len(rows) > MAX_ROWS:
            out.append(f"\n_{len(rows) - MAX_ROWS} more in the full queue._")
        out.append("")
    out += ["## All statuses", "", "| Status | Items | Variance |", "|---|---:|---:|"]
    for st, (n, v) in sorted(by_status.items(), key=lambda kv: -kv[1][0]):
        out.append(f"| {st.replace('_', ' ').lower()} | {n:,} | {money(v)} |")
    return "\n".join(out) + "\n"


def _render_html(s, buckets, by_status):
    e = html.escape
    ft = s["files_today"]
    td = 'style="padding:6px 8px;border-bottom:1px solid #e5e5e5;font-size:13px;vertical-align:top;white-space:nowrap"'
    td_wrap = td.replace("white-space:nowrap", "white-space:normal;min-width:260px")
    th = 'style="padding:6px 8px;border-bottom:2px solid #ccc;font-size:12px;text-align:left;color:#555"'
    card = ('style="display:inline-block;margin:0 12px 12px 0;padding:12px 16px;background:#f4f4f2;'
            'border-radius:8px;min-width:150px"')

    def stat(label, value):
        return (f'<div {card}><div style="font-size:12px;color:#666">{e(label)}</div>'
                f'<div style="font-size:22px;font-weight:600">{e(value)}</div></div>')

    parts = [f'<div style="font-family:Segoe UI,Arial,sans-serif;color:#222;max-width:980px">',
             f'<h2 style="margin:0 0 4px">ClaimRecon daily digest</h2>',
             f'<p style="margin:0 0 16px;color:#666">{e(s["generated_at"][:10])}: {ft.get("ra_loaded", 0)} RA files and '
             f'{ft.get("pdf_loaded", 0)} PDF statements processed</p>',
             stat("Auto-resolved", f'{s["auto_resolved_pct"]}%'),
             stat("Review queue", f'{s["review_queue"]} ({s["new_in_queue"]} new)'),
             stat("Revenue at risk", money(s["at_risk_cents"])),
             stat("Overpayments", money(s["overpaid_cents"]))]
    if s["failed_files"]:
        parts.append('<p style="padding:10px 12px;background:#fdecea;border-radius:6px;color:#8a1c1c">'
                     f'<b>Files that failed validation, moved to quarantine:</b> {e(", ".join(s["failed_files"]))}</p>')
    if s["late_remittances"]:
        parts.append('<h3 style="margin:20px 0 8px">Remittances not received yet</h3>'
                     '<table style="border-collapse:collapse"><tr>'
                     + "".join(f"<th {th}>{h}</th>" for h in ("Remittance", "Claim items waiting", "Billed")) + "</tr>"
                     + "".join(f"<tr><td {td}>{e(l['remittance'])}</td><td {td}>{l['claim_items']}</td>"
                               f"<td {td}>{money(l['billed_cents'])}</td></tr>" for l in s["late_remittances"])
                     + "</table>")
    for name, desc, _ in BUCKETS:
        rows = sorted(buckets.get(name, []), key=lambda r: (not r.get("is_new"), r["variance_cents"]))
        if not rows:
            continue
        parts.append(f'<h3 style="margin:20px 0 2px">{e(name)} ({len(rows)})</h3>'
                     f'<p style="margin:0 0 8px;color:#666;font-size:13px">{e(desc)}</p>'
                     '<table style="border-collapse:collapse;width:100%"><tr>'
                     + "".join(f"<th {th}>{e(h)}</th>" for h in HEAD) + "</tr>")
        for r in rows[:MAX_ROWS]:
            cells = _row_cells(r)
            if cells[0]:
                cells[0] = '<span style="background:#e6f1fb;color:#0c447c;padding:1px 6px;border-radius:4px;font-size:11px">NEW</span>'
                parts.append("<tr>" + f"<td {td}>{cells[0]}</td>" + "".join(f"<td {td}>{e(c)}</td>" for c in cells[1:-1])
                             + f"<td {td_wrap}>{e(cells[-1])}</td></tr>")
            else:
                parts.append("<tr>" + "".join(f"<td {td}>{e(c)}</td>" for c in cells[:-1])
                             + f"<td {td_wrap}>{e(cells[-1])}</td></tr>")
        parts.append("</table>")
        if len(rows) > MAX_ROWS:
            parts.append(f'<p style="font-size:12px;color:#666">{len(rows) - MAX_ROWS} more in the full queue.</p>')
    parts.append('<p style="margin-top:24px;font-size:11px;color:#888">Health numbers are masked. '
                 'Open the claim by reference in the billing system for full details.</p></div>')
    return "\n".join(parts)
