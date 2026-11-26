"""Export a star schema for the Power BI impact dashboard.

Writes CSVs to data/powerbi/. Point Power BI's Folder connector (or one Text/CSV
query per file) at that folder and refresh after each daily run.

    fact_reconciliation   one row per result per run (rules runs and triage runs)
    fact_remittance_file  one row per payer file received
    fact_llm_call         one row per model call (cost, latency, success)
    dim_run               one row per run: type, timestamp, lines reconciled
    dim_provider
    dim_status            status ▶ worklist bucket, with sort order
    dim_fee_code

Money is exported in dollars (2 dp) so Power BI doesn't need to divide.
Patient identifiers are not exported at all.

Usage:
    python -m claimrecon.export_powerbi
"""

import csv
import os
import sqlite3

from claimrecon.generate import DB_PATH, ROOT

OUT_DIR = os.path.join(ROOT, "data", "powerbi")

STATUS_DIM = [
    # status, bucket, description, sort
    ("PAID", "Done", "Paid as billed", 1),
    ("REDUCED", "Done", "Paid less, explained by code or schedule", 2),
    ("MISMATCHED_REFERENCE", "Done", "Payment found under a mistyped payer reference", 3),
    ("PENDING", "Waiting", "Payment cycle not reached or remittance not received", 4),
    ("REJECTED", "Resubmit", "Paid zero with a rejection code", 5),
    ("MISSING", "Chase", "Payment cycle passed, nothing received", 6),
    ("DUPLICATE_PAYMENT", "Refund or offset", "Same service paid more than once", 7),
    ("OVERPAYMENT", "Refund or offset", "Paid more than billed", 8),
    ("UNEXPLAINED_UNDERPAYMENT", "Investigate", "Paid less with no explanation", 9),
    ("ORPHAN_PAYMENT", "Unmatched payments", "Payment that matches no claim", 10),
]


def _write(name: str, header: list, rows) -> int:
    path = os.path.join(OUT_DIR, f"{name}.csv")
    n = 0
    with open(path, "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(header)
        for r in rows:
            w.writerow(r)
            n += 1
    return n


def export(db_path: str = DB_PATH) -> dict:
    os.makedirs(OUT_DIR, exist_ok=True)
    con = sqlite3.connect(db_path)
    counts = {}

    counts["dim_run"] = _write(
        "dim_run",
        ["run_id", "run_type", "run_timestamp_utc", "run_date", "lines_reconciled", "claim_items",
         "llm_calls", "is_latest", "pass_id", "is_latest_pass"],
        con.execute("""
            WITH runs AS (
                SELECT run_id, MIN(created_at) AS ts, COUNT(item_id) AS items
                FROM reconciliation_results GROUP BY run_id
            ), latest AS (SELECT MAX(run_id) AS run_id FROM runs WHERE run_id LIKE '%_triage')
            SELECT r.run_id,
                   CASE WHEN r.run_id LIKE '%_triage' THEN 'Rules + triage' ELSE 'Rules only' END,
                   r.ts, DATE(r.ts),
                   (SELECT COUNT(*) FROM remittance_lines rl JOIN remittances m ON m.remit_id = rl.remit_id
                     WHERE m.loaded_at <= r.ts),
                   r.items,
                   CASE WHEN r.run_id LIKE '%_triage'
                        THEN (SELECT COUNT(*) FROM llm_calls c WHERE c.task = 'TRIAGE'
                              AND c.created_at <= r.ts
                              AND c.created_at >= (SELECT MAX(r2.ts) FROM runs r2 WHERE r2.run_id < r.run_id)) END,
                   CASE WHEN r.run_id = (SELECT run_id FROM latest) THEN 1 ELSE 0 END,
                   REPLACE(r.run_id, '_triage', ''),
                   CASE WHEN REPLACE(r.run_id, '_triage', '') = REPLACE((SELECT run_id FROM latest), '_triage', '')
                        THEN 1 ELSE 0 END
            FROM runs r ORDER BY r.run_id"""))

    counts["fact_reconciliation"] = _write(
        "fact_reconciliation",
        ["result_id", "run_id", "item_id", "line_id", "provider_id", "payer", "fee_code", "service_date",
         "payment_date", "status", "resolved_by", "needs_review", "confidence", "billed", "paid", "variance",
         "source_format", "expected_status_synthetic", "is_correct_synthetic"],
        con.execute("""
            SELECT r.result_id, r.run_id, r.item_id, r.line_id,
                   COALESCE(c.provider_id, pv.provider_id), COALESCE(c.payer, m.payer), ci.fee_code,
                   c.service_date, m.payment_date, r.status, r.resolved_by, r.needs_review,
                   ROUND(r.confidence, 2),
                   ROUND(ci.billed_cents / 100.0, 2), ROUND(rl.paid_cents / 100.0, 2),
                   ROUND(r.variance_cents / 100.0, 2), m.source_format,
                   g.expected_status,
                   CASE WHEN g.expected_status IS NULL THEN NULL
                        WHEN g.expected_status = r.status THEN 1 ELSE 0 END
            FROM reconciliation_results r
            LEFT JOIN claim_items ci      ON ci.item_id = r.item_id
            LEFT JOIN claims c            ON c.claim_id = ci.claim_id
            LEFT JOIN remittance_lines rl ON rl.line_id = r.line_id
            LEFT JOIN remittances m       ON m.remit_id = rl.remit_id
            LEFT JOIN providers pv        ON pv.billing_number = m.billing_number
            LEFT JOIN ground_truth g      ON g.item_id = r.item_id
            ORDER BY r.result_id"""))

    counts["fact_remittance_file"] = _write(
        "fact_remittance_file",
        ["remit_id", "payer", "provider_id", "payment_date", "source_format", "validation_status",
         "lines", "flagged_lines", "total_paid", "loaded_at_utc"],
        con.execute("""
            SELECT m.remit_id, m.payer, p.provider_id, m.payment_date, m.source_format, m.validation_status,
                   COUNT(rl.line_id), SUM(CASE WHEN rl.extraction_flags IS NOT NULL THEN 1 ELSE 0 END),
                   ROUND(m.total_paid_cents / 100.0, 2), m.loaded_at
            FROM remittances m
            LEFT JOIN providers p ON p.billing_number = m.billing_number
            LEFT JOIN remittance_lines rl ON rl.remit_id = m.remit_id
            GROUP BY m.remit_id"""))

    counts["fact_llm_call"] = _write(
        "fact_llm_call",
        ["call_id", "task", "provider", "model", "ok", "latency_ms", "input_tokens", "output_tokens",
         "created_at_utc"],
        con.execute("""SELECT call_id, task, provider, model, ok, latency_ms, input_tokens, output_tokens,
                              created_at FROM llm_calls ORDER BY call_id"""))

    counts["dim_provider"] = _write(
        "dim_provider", ["provider_id", "billing_number", "group_number", "provider_name", "specialty"],
        con.execute("SELECT provider_id, billing_number, group_number, full_name, specialty FROM providers"))

    counts["dim_status"] = _write("dim_status", ["status", "bucket", "description", "sort_order"], STATUS_DIM)

    counts["dim_fee_code"] = _write(
        "dim_fee_code", ["fee_code", "description", "schedule_amount", "requires_referral"],
        con.execute("SELECT fee_code, description, ROUND(amount_cents / 100.0, 2), requires_referral FROM fee_schedule"))

    con.close()
    print("Power BI export:", ", ".join(f"{k} {v:,}" for k, v in counts.items()), f"-> {OUT_DIR}")
    return counts


if __name__ == "__main__":
    export()
