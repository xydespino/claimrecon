"""Score a reconciliation run against ground truth and model the time saved.

Writes data/report.md and prints it.

Time-saved assumptions are deliberately explicit so they can be challenged.
Change them in ASSUMPTIONS below, or better, replace them with numbers from
interviewing a real billing clerk.

Usage:
    python -m claimrecon.evaluate            # latest run
    python -m claimrecon.evaluate run_2026...
"""

import glob
import json
import os
import sqlite3
import sys
from collections import Counter, defaultdict

from claimrecon.generate import DB_PATH, ROOT, PDF_TRUTH_DIR

FIELDS = ["accounting_number", "health_number", "service_date", "fee_code",
          "units", "billed_cents", "paid_cents", "explanatory_code"]


def extraction_metrics(con, truth_dir: str = PDF_TRUTH_DIR) -> dict:
    """Field-level accuracy of PDF extraction vs the generator's ground truth.
    Lines are aligned greedily by number of agreeing fields."""
    res = {"PDF_TEXT": Counter(), "PDF_SCAN": Counter()}
    for tpath in sorted(glob.glob(os.path.join(truth_dir, "*.json"))):
        name = os.path.basename(tpath)[:-5]
        row = con.execute("SELECT remit_id, source_format, validation_status FROM remittances "
                          "WHERE source_file = ?", (name,)).fetchone()
        truth = json.load(open(tpath))
        kind = "PDF_SCAN" if truth["scanned"] else "PDF_TEXT"
        c = res[kind]
        c["files"] += 1
        c["truth_lines"] += len(truth["lines"])
        c["truth_fields"] += len(truth["lines"]) * len(FIELDS)
        if row is None:
            c["files_failed"] += 1
            continue
        c["files_total_ok"] += row[2] == "OK"
        got = [dict(zip(FIELDS, r)) for r in con.execute(
            f"SELECT {', '.join(FIELDS)} FROM remittance_lines WHERE remit_id = ?", (row[0],))]
        c["extracted_lines"] += len(got)
        norm = lambda v: "" if v is None else v
        pool = list(got)
        for t in truth["lines"]:
            if not pool:
                break
            scores = [sum(norm(t[f]) == norm(g[f]) for f in FIELDS) for g in pool]
            best = max(range(len(pool)), key=scores.__getitem__)
            c["correct_fields"] += scores[best]
            c["perfect_lines"] += scores[best] == len(FIELDS)
            pool.pop(best)
    return res

ASSUMPTIONS = {
    "manual_minutes_per_line": 2.5,   # clerk ticks off one remittance line against the claim
    "review_minutes_per_flag": 6.0,   # clerk investigates one flagged exception
    "clerk_hourly_cost": 32.0,        # CAD, loaded
}


def summary(con, run_id: str) -> dict:
    rows = con.execute("""SELECT r.status, g.expected_status, r.needs_review
                          FROM reconciliation_results r JOIN ground_truth g ON g.item_id = r.item_id
                          WHERE r.run_id = ?""", (run_id,)).fetchall()
    orphans = con.execute("SELECT COUNT(*) FROM reconciliation_results WHERE run_id = ? AND item_id IS NULL",
                          (run_id,)).fetchone()[0]
    auto = [r for r in rows if not r[2]]
    wrong_missing = sum(1 for r in rows if r[0] == "MISSING" and r[1] != "MISSING")
    return {
        "accuracy": sum(r[0] == r[1] for r in rows) / len(rows),
        "auto_rate": len(auto) / len(rows),
        "auto_accuracy": sum(r[0] == r[1] for r in auto) / len(auto) if auto else 0,
        "auto_errors": sum(r[0] != r[1] for r in auto),
        "queue": len(rows) - len(auto) + orphans,
        "false_missing": wrong_missing,
        "false_missing_auto": sum(1 for r in rows if r[0] == "MISSING" and r[1] != "MISSING" and not r[2]),
    }


def money(cents: int) -> str:
    sign = "-" if cents < 0 else ""
    return f"{sign}${abs(cents) / 100:,.2f}"


def evaluate(run_id: str = None, db_path: str = DB_PATH) -> str:
    con = sqlite3.connect(db_path)
    if run_id is None:
        run_id = con.execute("SELECT MAX(run_id) FROM reconciliation_results").fetchone()[0]

    rows = con.execute("""
        SELECT r.item_id, r.status, g.expected_status, g.scenario, r.needs_review, r.variance_cents
        FROM reconciliation_results r
        JOIN ground_truth g ON g.item_id = r.item_id
        WHERE r.run_id = ?""", (run_id,)).fetchall()
    orphan_count = con.execute("""SELECT COUNT(*) FROM reconciliation_results
                                  WHERE run_id = ? AND item_id IS NULL""", (run_id,)).fetchone()[0]
    n_lines = con.execute("SELECT COUNT(*) FROM remittance_lines").fetchone()[0]

    total = len(rows)
    correct = sum(1 for r in rows if r[1] == r[2])
    auto = sum(1 for r in rows if not r[4])
    auto_correct = sum(1 for r in rows if not r[4] and r[1] == r[2])
    flagged = total - auto + orphan_count

    # Per-status precision / recall
    tp, fp, fn = Counter(), Counter(), Counter()
    confusion = defaultdict(Counter)
    for _, pred, exp, _, _, _ in rows:
        confusion[exp][pred] += 1
        if pred == exp:
            tp[exp] += 1
        else:
            fp[pred] += 1
            fn[exp] += 1
    labels = sorted(set(tp) | set(fp) | set(fn))

    dollars = Counter()
    for _, pred, _, _, _, var in rows:
        if pred != "PAID":
            dollars[pred] += var

    a = ASSUMPTIONS
    manual_hours = n_lines * a["manual_minutes_per_line"] / 60
    tool_hours = flagged * a["review_minutes_per_flag"] / 60
    saved = manual_hours - tool_hours

    out = [f"# ClaimRecon evaluation: {run_id}", ""]
    out += ["## Headline", "",
            f"- Claim items reconciled: **{total:,}**",
            f"- Overall accuracy vs ground truth: **{correct / total:.1%}**",
            f"- Auto-resolved (no human review): **{auto / total:.1%}** "
            f"with **{(auto_correct / auto if auto else 0):.1%}** accuracy",
            f"- Routed to review queue: **{flagged:,}** "
            f"({total - auto:,} claim items + {orphan_count:,} orphan payments)", ""]

    if run_id.endswith("_triage"):
        base = run_id[: -len("_triage")]
        b, t = summary(con, base), summary(con, run_id)
        calls = con.execute("SELECT provider, model, COUNT(*) FROM llm_calls WHERE task = 'TRIAGE' "
                            "GROUP BY provider, model").fetchall()
        out += ["## Rules only vs rules + triage", "",
                f"Triage provider: {', '.join(f'{c[0]} / {c[1]} ({c[2]} calls)' for c in calls) or 'none'}", "",
                "| Metric | Rules only | + Triage |", "|---|---:|---:|",
                f"| Overall accuracy | {b['accuracy']:.1%} | {t['accuracy']:.1%} |",
                f"| Auto-resolved | {b['auto_rate']:.1%} | {t['auto_rate']:.1%} |",
                f"| Accuracy of auto-resolved | {b['auto_accuracy']:.1%} | {t['auto_accuracy']:.1%} |",
                f"| Wrong answers with no human check | {b['auto_errors']} | {t['auto_errors']} |",
                f"| Claims wrongly called MISSING (total) | {b['false_missing']} | {t['false_missing']} |",
                f"| ...of which auto-resolved, no human check | {b['false_missing_auto']} | {t['false_missing_auto']} |",
                f"| Review queue size | {b['queue']} | {t['queue']} |", ""]

    out += ["## Accuracy by status", "",
            "| Status | Support | Precision | Recall |", "|---|---:|---:|---:|"]
    for lab in labels:
        sup = tp[lab] + fn[lab]
        prec = tp[lab] / (tp[lab] + fp[lab]) if (tp[lab] + fp[lab]) else 0
        rec = tp[lab] / sup if sup else 0
        out.append(f"| {lab} | {sup} | {prec:.1%} | {rec:.1%} |")

    misses = [(exp, pred, n) for exp, c in confusion.items() for pred, n in c.items() if pred != exp]
    if misses:
        out += ["", "## Remaining errors", "",
                "| Expected | Predicted | Count |", "|---|---|---:|"]
        for exp, pred, n in sorted(misses, key=lambda x: -x[2]):
            out.append(f"| {exp} | {pred} | {n} |")

    out += ["", "## Dollars at stake (variance vs billed)", "",
            "| Status | Amount |", "|---|---:|"]
    for k, v in sorted(dollars.items(), key=lambda kv: kv[1]):
        out.append(f"| {k} | {money(v)} |")

    ext = extraction_metrics(con)
    if any(v["files"] for v in ext.values()):
        out += ["", "## PDF extraction accuracy", "",
                "| Source | Files | Control totals OK | Lines found | Field accuracy | Perfect lines |",
                "|---|---:|---:|---:|---:|---:|"]
        for kind, c in ext.items():
            if not c["files"]:
                continue
            out.append(f"| {kind} | {c['files']} | {c['files_total_ok'] / c['files']:.0%} | "
                       f"{c['extracted_lines']}/{c['truth_lines']} | "
                       f"{c['correct_fields'] / c['truth_fields']:.1%} | "
                       f"{c['perfect_lines'] / c['truth_lines']:.1%} |")
        prov = con.execute("SELECT provider, model, COUNT(*), SUM(ok), SUM(input_tokens), SUM(output_tokens) "
                           "FROM llm_calls WHERE task = 'EXTRACT' GROUP BY provider, model").fetchall()
        for p in prov:
            out.append(f"\nExtraction provider: {p[0]} / {p[1]}, {p[3]}/{p[2]} calls succeeded"
                       + (f", {p[4]:,} input + {p[5]:,} output tokens" if p[4] else ""))

    out += ["", "## Modeled time saved", "",
            f"Assumptions: {a['manual_minutes_per_line']} min to manually reconcile a remittance line, "
            f"{a['review_minutes_per_flag']} min to review a flagged exception, "
            f"${a['clerk_hourly_cost']:.0f}/hr loaded clerk cost.", "",
            f"- Manual effort for {n_lines:,} remittance lines: **{manual_hours:,.1f} hrs**",
            f"- Effort with ClaimRecon (review queue only): **{tool_hours:,.1f} hrs**",
            f"- Saved: **{saved:,.1f} hrs ({saved / manual_hours:.0%})**, "
            f"about **${saved * a['clerk_hourly_cost']:,.0f}** for this batch", ""]

    report = "\n".join(out)
    with open(os.path.join(ROOT, "data", "report.md"), "w") as f:
        f.write(report)
    print(report)
    con.close()
    return report


if __name__ == "__main__":
    evaluate(sys.argv[1] if len(sys.argv) > 1 else None)
