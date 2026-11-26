"""LLM triage of the review queue.

Takes the latest rule-based run and sends each case the rules couldn't settle
to the model:
  - every item flagged needs_review
  - every MISSING item (the rules can wrongly call a payment missing when the
    payer keyed both the reference and the date wrong)

For each case, code first retrieves candidate payments (unmatched remittance
lines for the same patient within 7 days, or with a near-identical reference).
The model sees the claim, the rule verdict and the candidates, all with patient
identifiers tokenized, and returns a status, an optional linked payment, an
explanation and a next action.

Guardrails applied in code, not trusted to the model:
  - status must be one of the allowed values
  - a linked payment must be one of the candidates offered
  - a payment can only be linked to one claim item
  - confidence below REVIEW_THRESHOLD, or data from an unverified PDF, stays in review

Writes a new run (resolved_by = LLM for triaged cases) so the rule run is kept
for before/after comparison.

Usage:
    python -m claimrecon.triage
"""

import json
import sqlite3
from datetime import date, datetime

from claimrecon.generate import DB_PATH
from claimrecon.llm import get_provider, call_logged
from claimrecon.reconcile import edit_distance, UNVERIFIED
from claimrecon.redact import Redactor, assert_clean

REVIEW_THRESHOLD = 0.8
ALLOWED = {"PAID", "REDUCED", "REJECTED", "DUPLICATE_PAYMENT", "OVERPAYMENT", "MISMATCHED_REFERENCE",
           "UNEXPLAINED_UNDERPAYMENT", "MISSING"}

SYSTEM = ("You are a senior physician-billing reconciliation analyst. You review exceptions that "
          "automated rules could not settle and decide what happened to each claim line. You are careful: "
          "linking a payment to the wrong claim, or calling a paid claim missing, both cost the clinic money. "
          "Reply with one JSON object and nothing else.")

PROMPT = """Review this reconciliation exception.

The case contains:
- item: the service the clinic billed (patient identifiers are tokens like [HN_1])
- rule_result: what the rule engine concluded, and the remittance line it matched, if any
- candidates: unmatched remittance lines that might be this item's payment
- fee_schedule_cents: the schedule rate for this fee code and units
- known_codes: reason codes we have descriptions for

Decide the correct status, one of:
PAID, REDUCED, REJECTED, DUPLICATE_PAYMENT, OVERPAYMENT, MISMATCHED_REFERENCE,
UNEXPLAINED_UNDERPAYMENT, MISSING

Guidance:
- MISMATCHED_REFERENCE: a candidate is clearly this item's payment but the payer's reference
  differs from ours. Payers make keying errors in references and dates (off by a day, digits
  transposed). Require the same fee code and either the same patient token or a reference within
  one or two characters. If two candidates fit equally, do not guess: return MISSING with low confidence.
- REDUCED: paid below billed and the shortfall is explained (a reduction code, or payment exactly
  at the schedule rate when we billed above it).
- REJECTED: paid zero with a rejection code, even one not in known_codes.
- UNEXPLAINED_UNDERPAYMENT: paid below billed with no code and no schedule explanation.
- Keep DUPLICATE_PAYMENT or OVERPAYMENT if the evidence supports the rule result.
- Lines marked with extraction_flags came from an OCR'd PDF and may contain read errors.

Return:
{{
  "status": "...",
  "matched_line_id": integer or null,
  "reason": "one or two sentences a billing clerk can verify",
  "suggested_action": "the concrete next step",
  "confidence": number between 0 and 1
}}

<case>
{case}
</case>"""


def _line_view(ln: dict, red: Redactor) -> dict:
    return {
        "line_id": ln["line_id"], "accounting_number": ln["accounting_number"],
        "health_number": red.token_for("HN", ln["health_number"]), "service_date": ln["service_date"],
        "fee_code": ln["fee_code"], "units": ln["units"], "billed_cents": ln["billed_cents"],
        "paid_cents": ln["paid_cents"], "explanatory_code": ln["explanatory_code"],
        "payment_date": ln["payment_date"], "source": ln["source_format"],
        "extraction_flags": ln["extraction_flags"] or (None if ln["validation_status"] == "OK"
                                                         else f"statement {ln['validation_status']}"),
    }


def triage(rule_run: str = None, db_path: str = DB_PATH, provider=None) -> str:
    provider = provider or get_provider()
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    if rule_run is None:
        rule_run = con.execute("""SELECT MAX(run_id) FROM reconciliation_results
                                  WHERE run_id NOT LIKE '%_triage'""").fetchone()[0]
    run_id = f"{rule_run}_triage"
    con.execute("DELETE FROM reconciliation_results WHERE run_id = ?", (run_id,))

    rows = [dict(r) for r in con.execute("SELECT * FROM reconciliation_results WHERE run_id = ?", (rule_run,))]
    lines = {r["line_id"]: dict(r) for r in con.execute("""
        SELECT rl.*, r.payment_date, r.validation_status, r.source_format
        FROM remittance_lines rl JOIN remittances r ON r.remit_id = rl.remit_id""")}
    items = {r["item_id"]: dict(r) for r in con.execute("""
        SELECT ci.item_id, ci.fee_code, ci.units, ci.billed_cents, c.accounting_number, c.service_date,
               c.submitted_date, p.health_number, fs.amount_cents * ci.units AS schedule_cents
        FROM claim_items ci JOIN claims c ON c.claim_id = ci.claim_id
        JOIN patients p ON p.patient_id = c.patient_id
        JOIN fee_schedule fs ON fs.fee_code = ci.fee_code""")}
    codes = {r["code"]: r["description"] for r in con.execute("SELECT code, description FROM explanatory_codes")}
    known_hns = {i["health_number"] for i in items.values()}

    orphan_ids = {r["line_id"] for r in rows if r["status"] == "ORPHAN_PAYMENT"}
    queue = [r for r in rows if r["item_id"] and (r["needs_review"] or r["status"] == "MISSING")]
    queued_ids = {r["result_id"] for r in queue}
    keep = [r for r in rows if r["result_id"] not in queued_ids]

    decisions = []
    for r in queue:
        it = items[r["item_id"]]
        svc = date.fromisoformat(it["service_date"])
        cands = []
        for lid in orphan_ids:
            ln = lines[lid]
            try:
                near_date = abs((date.fromisoformat(ln["service_date"]) - svc).days) <= 7
            except ValueError:
                near_date = False
            if (ln["health_number"] == it["health_number"] and near_date) or \
               (ln["fee_code"] == it["fee_code"] and edit_distance(ln["accounting_number"], it["accounting_number"]) <= 2):
                cands.append(ln)
        if r["status"] == "MISSING" and not cands:
            keep.append(r)   # nothing to look at; no model call needed
            continue

        red = Redactor()
        case = {
            "item": {"accounting_number": it["accounting_number"], "health_number": red.token_for("HN", it["health_number"]),
                     "service_date": it["service_date"], "submitted_date": it["submitted_date"],
                     "fee_code": it["fee_code"], "units": it["units"], "billed_cents": it["billed_cents"]},
            "rule_result": {"status": r["status"], "reason": r["reason"], "suggested_action": r["suggested_action"],
                            "confidence": r["confidence"],
                            "matched_line": _line_view(lines[r["line_id"]], red) if r["line_id"] else None},
            "candidates": [_line_view(c, red) for c in cands[:10]],
            "fee_schedule_cents": it["schedule_cents"],
            "known_codes": codes,
        }
        prompt = PROMPT.format(case=json.dumps(case, indent=1))
        try:
            assert_clean(prompt, known_hns)
            out = call_logged(con, provider, "TRIAGE", str(r["item_id"]), SYSTEM, prompt)
        except Exception as e:
            print(f"item {r['item_id']}: model call failed ({e}); left in review")
            keep.append(r)
            continue
        decisions.append((r, out, {c["line_id"] for c in cands}))

    # Apply guardrails. Highest confidence claims a contested payment first.
    decisions.sort(key=lambda d: -float(d[1].get("confidence") or 0))
    claimed, triaged = set(), []
    for r, out, cand_ids in decisions:
        it = items[r["item_id"]]
        status = out.get("status")
        lid = out.get("matched_line_id")
        conf = max(0.0, min(1.0, float(out.get("confidence") or 0)))
        notes = []
        if status not in ALLOWED:
            notes.append(f"invalid status {status!r}")
            status, conf = r["status"], 0.0
        if lid is not None and lid not in cand_ids and lid != r["line_id"]:
            notes.append("linked a payment that was not offered")
            status, lid, conf = r["status"], r["line_id"], 0.0
        if status == "MISMATCHED_REFERENCE" and lid in claimed:
            notes.append("payment already linked to another item")
            status, lid, conf = "MISSING", None, 0.0
        if lid in cand_ids:
            claimed.add(lid)
        ln = lines.get(lid)
        review = int(conf < REVIEW_THRESHOLD or bool(notes))
        if ln and (ln["extraction_flags"] or ln["validation_status"] != "OK"):
            review = 1
        if UNVERIFIED in (r["reason"] or "") and status == r["status"]:
            review = 1      # the model agreed with a verdict built on unverified data: still a human call
        if status == r["status"] and lid == r["line_id"]:
            variance = r["variance_cents"]      # e.g. duplicates: keep the rule's multi-line total
        else:
            variance = (ln["paid_cents"] if ln else 0) - it["billed_cents"]
        reason = out.get("reason") or ""
        if notes:
            reason = f"{reason} [guardrail: {'; '.join(notes)}]"
        triaged.append((run_id, r["item_id"], lid, status, variance, reason, out.get("suggested_action"),
                        "LLM", conf, review))

    # Orphans not claimed by triage stay orphans
    keep = [k for k in keep if not (k["status"] == "ORPHAN_PAYMENT" and k["line_id"] in claimed)]
    with con:
        con.executemany("""INSERT INTO reconciliation_results (run_id, item_id, line_id, status, variance_cents,
                           reason, suggested_action, resolved_by, confidence, needs_review)
                           VALUES (?,?,?,?,?,?,?,?,?,?)""",
                        [(run_id, k["item_id"], k["line_id"], k["status"], k["variance_cents"], k["reason"],
                          k["suggested_action"], k["resolved_by"], k["confidence"], k["needs_review"]) for k in keep]
                        + triaged)
    con.close()
    print(f"{run_id}: {len(decisions)} cases sent to {provider.name}, "
          f"{sum(1 for t in triaged if not t[9])} auto-resolved, {len(claimed)} orphan payments linked")
    return run_id


if __name__ == "__main__":
    triage()
