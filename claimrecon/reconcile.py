"""Rule-based reconciliation of claim items against remittance lines.

Rules handle the cases that are deterministic. Anything the rules cannot
explain is written with needs_review = 1 so the LLM step (weekend 2) or a
billing clerk picks it up.

Statuses
    PAID                      paid in full, no code
    REDUCED                   paid less, payer gave a reduction code
    REJECTED                  paid zero, payer gave a rejection code
    DUPLICATE_PAYMENT         same service paid more than once (refund owed)
    OVERPAYMENT               paid more than billed with no code
    MISMATCHED_REFERENCE      payment found by fuzzy match; payer echoed a wrong accounting number
    UNEXPLAINED_UNDERPAYMENT  paid less with no code (needs investigation)
    MISSING                   payment cycle passed, nothing received
    PENDING                   payment cycle not reached yet
    ORPHAN_PAYMENT            remittance line that matches no claim

Usage:
    python -m claimrecon.reconcile
"""

import sqlite3
from collections import defaultdict
from datetime import date, datetime

from claimrecon.generate import DB_PATH, payment_date_for


# Marker on any result whose evidence failed a data check. Downstream steps
# (including the LLM) may change the status but may never clear the review flag.
UNVERIFIED = "[data unverified]"


def edit_distance(a: str, b: str) -> int:
    """Damerau-Levenshtein (optimal string alignment) so transpositions cost 1."""
    d = [[0] * (len(b) + 1) for _ in range(len(a) + 1)]
    for i in range(len(a) + 1):
        d[i][0] = i
    for j in range(len(b) + 1):
        d[0][j] = j
    for i in range(1, len(a) + 1):
        for j in range(1, len(b) + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            d[i][j] = min(d[i - 1][j] + 1, d[i][j - 1] + 1, d[i - 1][j - 1] + cost)
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                d[i][j] = min(d[i][j], d[i - 2][j - 2] + 1)
    return d[len(a)][len(b)]


def classify_single(item, line, codes):
    """Return (status, reason, action, confidence, needs_review) for one item and one line."""
    billed, paid, code = item["billed_cents"], line["paid_cents"], line["explanatory_code"]
    if code:
        desc, category, fix = codes.get(code, (f"Unknown code {code}", "UNKNOWN", "Look up code"))
        if category == "UNKNOWN":
            if paid == 0:
                return "REJECTED", desc, "Look up code in payer manual, add to explanatory_codes", 0.6, 1
            return "UNEXPLAINED_UNDERPAYMENT", desc, fix, 0.4, 1
        status = "REJECTED" if paid == 0 else category
        return status, f"{code}: {desc}", fix, 0.95, 0
    if paid == billed:
        return "PAID", None, None, 1.0, 0
    if paid > billed:
        return "OVERPAYMENT", "Paid more than billed with no code", "Confirm with payer; refund may be owed", 0.7, 1
    return ("UNEXPLAINED_UNDERPAYMENT", "Paid less than billed with no explanatory code",
            "Investigate: compare to fee schedule, contact payer if unexplained", 0.5, 1)


def reconcile(db_path: str = DB_PATH) -> str:
    con = sqlite3.connect(db_path)
    con.row_factory = sqlite3.Row
    run_id = datetime.now().strftime("run_%Y%m%d_%H%M%S")

    codes = {r["code"]: (r["description"], r["category"], r["fix_action"])
             for r in con.execute("SELECT * FROM explanatory_codes")}
    items = [dict(r) for r in con.execute("""
        SELECT ci.item_id, ci.fee_code, ci.units, ci.billed_cents, c.payer,
               c.accounting_number, c.service_date, c.submitted_date, p.health_number, pr.billing_number
        FROM claim_items ci
        JOIN claims c     ON c.claim_id = ci.claim_id
        JOIN patients p   ON p.patient_id = c.patient_id
        JOIN providers pr ON pr.provider_id = c.provider_id""")]
    statement_status = {(r[0], r[1], r[2]): r[3] for r in con.execute(
        "SELECT payer, billing_number, payment_date, validation_status FROM remittances")}
    lines = [dict(r) for r in con.execute("""
        SELECT rl.*, r.payment_date, r.validation_status, r.source_format
        FROM remittance_lines rl JOIN remittances r ON r.remit_id = rl.remit_id""")]
    line_by_id = {ln["line_id"]: ln for ln in lines}
    latest_remit = con.execute("SELECT MAX(payment_date) FROM remittances").fetchone()[0]
    latest_remit = date.fromisoformat(latest_remit) if latest_remit else date.today()

    by_key = defaultdict(list)
    for ln in lines:
        by_key[(ln["accounting_number"], ln["fee_code"], ln["service_date"])].append(ln)

    results, used, unmatched_items = [], set(), []

    def add(item_id, line_id, status, variance, reason, action, conf, review):
        ln = line_by_id.get(line_id)
        if ln and (ln["validation_status"] != "OK" or ln["extraction_flags"]):
            # Data came from a PDF that failed a check: never auto-resolve on it
            why = ln["extraction_flags"] or f"statement {ln['validation_status']}"
            reason = f"{reason or status} {UNVERIFIED} {why}"
            conf, review = min(conf, 0.6), 1
        results.append((run_id, item_id, line_id, status, variance, reason, action, "RULE", conf, review))

    # Pass 1: exact key match
    for it in items:
        matches = by_key.get((it["accounting_number"], it["fee_code"], it["service_date"]), [])
        if not matches:
            unmatched_items.append(it)
            continue
        for m in matches:
            used.add(m["line_id"])
        total_paid = sum(m["paid_cents"] for m in matches)
        if len(matches) > 1 and total_paid > it["billed_cents"]:
            add(it["item_id"], matches[0]["line_id"], "DUPLICATE_PAYMENT",
                total_paid - it["billed_cents"],
                f"Paid {len(matches)} times across remittances",
                "Flag overpayment; expect payer recovery or issue refund", 0.95, 1)
            continue
        status, reason, action, conf, review = classify_single(it, matches[0], codes)
        add(it["item_id"], matches[0]["line_id"], status, total_paid - it["billed_cents"],
            reason, action, conf, review)

    # Pass 2: fuzzy match orphans to unmatched items on patient + date + fee code
    orphans = [ln for ln in lines if ln["line_id"] not in used]
    orphan_idx = defaultdict(list)
    for ln in orphans:
        orphan_idx[(ln["health_number"], ln["service_date"], ln["fee_code"])].append(ln)

    still_unmatched = []
    for it in unmatched_items:
        cands = [ln for ln in orphan_idx.get((it["health_number"], it["service_date"], it["fee_code"]), [])
                 if ln["line_id"] not in used]
        cands = [(edit_distance(it["accounting_number"], ln["accounting_number"]), ln) for ln in cands]
        cands = [c for c in cands if c[0] <= 2]
        if len(cands) == 1:
            dist, ln = cands[0]
            used.add(ln["line_id"])
            pay_status, _, _, _, _ = classify_single(it, ln, codes)
            conf = 0.9 if dist == 1 else 0.75
            add(it["item_id"], ln["line_id"], "MISMATCHED_REFERENCE", ln["paid_cents"] - it["billed_cents"],
                f"Payer reference {ln['accounting_number']} vs ours {it['accounting_number']} "
                f"(edit distance {dist}); underlying payment status {pay_status}",
                "Link payment to claim; no resubmission needed if paid", conf, 0 if dist == 1 else 1)
        else:
            still_unmatched.append(it)

    # Pass 3: anything left is missing or still pending
    for it in still_unmatched:
        expected = payment_date_for(date.fromisoformat(it["submitted_date"]))
        if expected <= latest_remit:
            st = statement_status.get((it["payer"], it["billing_number"], expected.isoformat()))
            if st and st != "OK":
                # The statement it should be on failed its control total: the line may just not
                # have been extracted. Never auto-call this missing.
                add(it["item_id"], None, "MISSING", -it["billed_cents"],
                    f"Not found on {expected.isoformat()} statement, but that statement failed its "
                    f"control total ({st}); line may not have been extracted {UNVERIFIED}",
                    "Check the original statement before resubmitting", 0.5, 1)
            elif st is None:
                # We never received that payer's remittance for this provider and date. One late
                # file is one problem, not hundreds of missing claims.
                add(it["item_id"], None, "PENDING", 0,
                    f"{it['payer']} remittance for {it['billing_number']} dated {expected.isoformat()} not received",
                    "Wait for the remittance; chase the payer if it is more than 5 business days late", 0.9, 0)
            else:
                add(it["item_id"], None, "MISSING", -it["billed_cents"],
                    f"Expected on {expected.isoformat()} remittance; not found",
                    "Check claim acceptance report; resubmit if not received by payer", 0.9, 0)
        else:
            add(it["item_id"], None, "PENDING", 0, f"Expected {expected.isoformat()}", None, 1.0, 0)

    for ln in lines:
        if ln["line_id"] not in used:
            add(None, ln["line_id"], "ORPHAN_PAYMENT", ln["paid_cents"],
                "Remittance line matches no submitted claim", "Investigate source of payment", 0.5, 1)

    with con:
        con.executemany("""INSERT INTO reconciliation_results
            (run_id, item_id, line_id, status, variance_cents, reason, suggested_action,
             resolved_by, confidence, needs_review) VALUES (?,?,?,?,?,?,?,?,?,?)""", results)
    con.close()
    print(f"{run_id}: wrote {len(results)} results")
    return run_id


if __name__ == "__main__":
    reconcile()
