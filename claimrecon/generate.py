"""Synthetic data generator.

Creates fake providers, patients, a fee schedule, submitted claims, and the
fixed-width remittance files a payer would send back, with realistic problems
injected at known rates. Every injected problem is recorded in ground_truth so
the pipeline can be scored.

Nothing here is real patient data. Health numbers, names, fee codes and
amounts are all invented.

Usage:
    python -m claimrecon.generate --claims 2000 --seed 42
"""

import argparse
import os
import random
import sqlite3
from datetime import date, timedelta

import json

from claimrecon.ra_format import write_ra, iso_to_yyyymmdd, yyyymmdd_to_iso

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DB_PATH = os.path.join(ROOT, "data", "claimrecon.db")
RA_DIR = os.path.join(ROOT, "data", "inbox", "ra")
SCHEMA = os.path.join(ROOT, "sql", "schema.sql")

PAYER = "OHIP"
PDF_PAYER = "NSTAR"          # fictional private payer that sends PDF statements
PDF_PAYER_SHARE = 0.18
PDF_DIR = os.path.join(ROOT, "data", "inbox", "pdf")
PDF_TRUTH_DIR = os.path.join(ROOT, "data", "truth", "pdf")

FIRST = ["Ava", "Liam", "Noah", "Emma", "Olivia", "Ethan", "Maya", "Lucas", "Zoe", "Arjun",
         "Mei", "Omar", "Sofia", "Jonah", "Priya", "Nathan", "Chloe", "Diego", "Hana", "Kofi"]
LAST = ["Tremblay", "Nguyen", "Singh", "Martin", "Roy", "Chen", "Patel", "Wilson", "Gagnon",
        "Santos", "Kim", "MacDonald", "Ahmed", "Lee", "Bouchard", "Reyes", "Brown", "Cote"]
SPECIALTIES = ["Family Medicine", "Internal Medicine", "Pediatrics", "Dermatology", "Cardiology"]

# Illustrative only. NOT real OHIP fee codes or amounts.
FEE_SCHEDULE = [
    # code,   description,                              cents, requires_referral
    ("X001A", "Minor assessment",                        2500, 0),
    ("X003A", "General assessment",                      8500, 0),
    ("X004A", "General re-assessment",                   3800, 0),
    ("X007A", "Intermediate assessment",                 3900, 0),
    ("X008A", "Mini assessment",                         1500, 0),
    ("X013A", "Counselling, per unit",                   6900, 0),
    ("X265A", "Specialist consultation",                15700, 1),
    ("X266A", "Specialist repeat consultation",          8300, 1),
    ("X400A", "Minor procedure",                         4200, 0),
    ("X555A", "Diagnostic interpretation",               2900, 1),
]
DIAGNOSES = ["250", "401", "460", "493", "724", "780", "300", "917", "692", "786"]

# Illustrative explanatory codes.
EXPLANATORY_CODES = [
    ("PR", "Paid at schedule rate; billed amount exceeded schedule", "REDUCED",
     "No resubmission. Update fee in billing software to schedule rate."),
    ("RF", "Referring provider required for this service", "REJECTED",
     "Add referring provider number and resubmit."),
    ("EL", "Patient not eligible on service date / version code invalid", "REJECTED",
     "Confirm health card version with patient, correct and resubmit."),
    ("TL", "Claim received after submission time limit", "REJECTED",
     "Resubmit with stale-date justification if eligible; otherwise write off."),
    ("IC", "Fee code not valid with diagnosis code", "REJECTED",
     "Review chart, correct fee or diagnosis code and resubmit."),
]

# Claim-level scenarios (affect every item on the claim) and their weights.
CLAIM_SCENARIOS = {
    "normal": 0.80,               # items then get item-level scenarios below
    "rejected_eligibility": 0.05,
    "rejected_referral": 0.04,
    "rejected_time_limit": 0.02,
    "missing_payment": 0.05,      # payer never paid or rejected; silently absent
    "reference_typo": 0.04,       # payer echoed back a mangled accounting number
}
ITEM_SCENARIOS = {
    "clean": 0.84,
    "reduced_fee": 0.07,
    "rejected_invalid_code": 0.03,
    "silent_underpayment": 0.04,  # paid less with no explanatory code: the hard case
    "duplicate_payment": 0.02,    # paid twice: an overpayment to flag
    "rejected_unknown_code": 0.01,  # payer used a code missing from our table
}
UNKNOWN_CODES = ["V7", "Q2", "M4"]
EXPECTED_STATUS = {
    "clean": "PAID",
    "reduced_fee": "REDUCED",
    "rejected_invalid_code": "REJECTED",
    "rejected_unknown_code": "REJECTED",
    "rejected_eligibility": "REJECTED",
    "rejected_referral": "REJECTED",
    "rejected_time_limit": "REJECTED",
    "missing_payment": "MISSING",
    "reference_typo": "MISMATCHED_REFERENCE",
    "silent_underpayment": "UNEXPLAINED_UNDERPAYMENT",
    "duplicate_payment": "DUPLICATE_PAYMENT",
}


def pick(rng, weights: dict) -> str:
    return rng.choices(list(weights), weights=list(weights.values()))[0]


def luhn_digit(digits: str) -> str:
    total = 0
    for i, ch in enumerate(reversed(digits)):
        d = int(ch)
        if i % 2 == 0:
            d *= 2
            if d > 9:
                d -= 9
        total += d
    return str((10 - total % 10) % 10)


def fake_health_number(rng) -> str:
    # Starts with 9 so it is obviously synthetic; ends with a check digit.
    body = "9" + "".join(str(rng.randint(0, 9)) for _ in range(8))
    return body + luhn_digit(body)


def mangle(acct: str, rng) -> str:
    """Simulate a keying error: transpose two adjacent characters or swap one digit."""
    chars = list(acct)
    if rng.random() < 0.5:
        i = rng.randint(2, len(chars) - 2)
        if chars[i] != chars[i + 1]:
            chars[i], chars[i + 1] = chars[i + 1], chars[i]
            return "".join(chars)
    i = rng.randint(2, len(chars) - 1)
    chars[i] = str((int(chars[i]) + rng.randint(1, 9)) % 10)
    return "".join(chars)


def payment_date_for(submitted: date) -> date:
    """Payer pays on the 15th of the month after submission."""
    y, m = (submitted.year, submitted.month + 1) if submitted.month < 12 else (submitted.year + 1, 1)
    return date(y, m, 15)


def build(n_claims: int, seed: int, n_providers: int = 8, n_patients: int = 600,
          pdfs: bool = True, scan_share: float = 0.5) -> None:
    rng = random.Random(seed)
    for d in (RA_DIR, PDF_DIR, PDF_TRUTH_DIR):
        os.makedirs(d, exist_ok=True)
        for f in os.listdir(d):
            os.remove(os.path.join(d, f))
    if os.path.exists(DB_PATH):
        os.remove(DB_PATH)

    con = sqlite3.connect(DB_PATH)
    with open(SCHEMA) as f:
        con.executescript(f.read())

    # Reference data
    providers = []
    for pid in range(1, n_providers + 1):
        bn = f"{rng.randint(100000, 999999)}"
        providers.append((pid, bn, "G" + str(rng.randint(100, 999)),
                          f"Dr. {rng.choice(FIRST)} {rng.choice(LAST)}", rng.choice(SPECIALTIES)))
    con.executemany("INSERT INTO providers VALUES (?,?,?,?,?)", providers)

    patients, seen = [], set()
    for pid in range(1, n_patients + 1):
        hn = fake_health_number(rng)
        while hn in seen:
            hn = fake_health_number(rng)
        seen.add(hn)
        dob = date(1940, 1, 1) + timedelta(days=rng.randint(0, 30000))
        patients.append((pid, hn, rng.choice(["AB", "CD", "EF", "GH", "JK"]),
                         rng.choice(FIRST), rng.choice(LAST), dob.isoformat(), rng.choice("MF")))
    con.executemany("INSERT INTO patients VALUES (?,?,?,?,?,?,?)", patients)
    con.executemany("INSERT INTO fee_schedule VALUES (?,?,?,?)", FEE_SCHEDULE)
    con.executemany("INSERT INTO explanatory_codes VALUES (?,?,?,?)", EXPLANATORY_CODES)

    fees = {c: (amt, ref) for c, _, amt, ref in FEE_SCHEDULE}
    no_ref_codes = [c for c, (_, r) in fees.items() if not r]
    ref_codes = [c for c, (_, r) in fees.items() if r]
    referrers = [p[1] for p in providers]

    claims, items, truth = [], [], []
    # remit_lines[(billing_number, payment_date)] -> list of DTL dicts
    remit_lines: dict = {}
    item_id = 0
    start = date(2026, 6, 1)

    for claim_id in range(1, n_claims + 1):
        prov = rng.choice(providers)
        pat = rng.choice(patients)
        acct = f"{claim_id:08d}"
        cscen = pick(rng, CLAIM_SCENARIOS)
        payer = PDF_PAYER if (pdfs and rng.random() < PDF_PAYER_SHARE) else PAYER

        if cscen == "rejected_time_limit":
            service = date(2025, 10, 1) + timedelta(days=rng.randint(0, 40))
            submitted = date(2026, 6, 1) + timedelta(days=rng.randint(0, 100))
        else:
            service = start + timedelta(days=rng.randint(0, 120))
            submitted = service + timedelta(days=rng.randint(1, 20))
        pay_date = payment_date_for(submitted)

        # Decide the items on this claim
        if cscen == "rejected_referral":
            codes = [rng.choice(ref_codes)]
            referring = None
        else:
            n_items = rng.choices([1, 2, 3], weights=[0.6, 0.3, 0.1])[0]
            codes = rng.sample(list(fees), n_items)
            referring = rng.choice(referrers) if any(fees[c][1] for c in codes) else None

        claims.append((claim_id, acct, prov[0], pat[0], payer, service.isoformat(),
                       submitted.isoformat(), referring))

        for code in codes:
            item_id += 1
            units = rng.choices([1, 2, 3], weights=[0.85, 0.1, 0.05])[0] if code == "X013A" else 1
            sched = fees[code][0] * units
            iscen = cscen if cscen != "normal" else pick(rng, ITEM_SCENARIOS)
            billed = sched
            if iscen == "reduced_fee":
                billed = int(round(sched * rng.uniform(1.08, 1.30), -1))

            items.append((item_id, claim_id, code, units, rng.choice(DIAGNOSES), billed))
            truth.append((item_id, iscen, EXPECTED_STATUS[iscen]))

            if iscen == "missing_payment":
                continue  # nothing on the remittance

            line = {
                "accounting_number": acct,
                "health_number": pat[1],
                "version_code": pat[2],
                "service_date": iso_to_yyyymmdd(service.isoformat()),
                "fee_code": code,
                "units": units,
                "billed_cents": billed,
                "paid_cents": billed,
                "explanatory_code": "",
                "patient_name": f"{pat[3]} {pat[4]}",
            }
            if iscen == "reduced_fee":
                line.update(paid_cents=sched, explanatory_code="PR")
            elif iscen == "rejected_invalid_code":
                line.update(paid_cents=0, explanatory_code="IC")
            elif iscen == "rejected_eligibility":
                line.update(paid_cents=0, explanatory_code="EL")
            elif iscen == "rejected_referral":
                line.update(paid_cents=0, explanatory_code="RF")
            elif iscen == "rejected_time_limit":
                line.update(paid_cents=0, explanatory_code="TL")
            elif iscen == "silent_underpayment":
                line.update(paid_cents=int(round(billed * rng.uniform(0.5, 0.9), -1)))
            elif iscen == "rejected_unknown_code":
                line.update(paid_cents=0, explanatory_code=rng.choice(UNKNOWN_CODES))
            elif iscen == "reference_typo":
                line.update(accounting_number=mangle(acct, rng))
                if rng.random() < 0.3:
                    # Payer also keyed the service date a day off: defeats exact-key fuzzy matching
                    shifted = service + timedelta(days=rng.choice([-1, 1]))
                    line.update(service_date=iso_to_yyyymmdd(shifted.isoformat()))

            key = (payer, prov[1], prov[2], pay_date.isoformat())
            remit_lines.setdefault(key, []).append(line)
            if iscen == "duplicate_payment":
                # Same service paid again, often on the next cycle
                dup_date = payment_date_for(pay_date) if rng.random() < 0.6 else pay_date
                remit_lines.setdefault((payer, prov[1], prov[2], dup_date.isoformat()), []).append(dict(line))

    con.executemany("INSERT INTO claims VALUES (?,?,?,?,?,?,?,?)", claims)
    con.executemany("INSERT INTO claim_items VALUES (?,?,?,?,?,?)", items)
    con.executemany("INSERT INTO ground_truth VALUES (?,?,?)", truth)
    con.commit()
    con.close()

    # Write one remittance per payer per provider per payment date
    from claimrecon.pdf_render import render_statement, degrade_to_scan
    prov_names = {p[1]: p[3] for p in providers}
    code_text = {c: d for c, d, _, _ in EXPLANATORY_CODES}
    n_files, n_pdf, n_scan = 0, 0, 0
    for (payer, bn, grp, pay_iso), lines in sorted(remit_lines.items()):
        rng.shuffle(lines)
        ymd = iso_to_yyyymmdd(pay_iso)
        if payer == PAYER:
            remit_id = f"{bn}{ymd[2:]}"  # 6 + 6 = 12 chars
            header = {"payer": PAYER, "group_number": grp, "billing_number": bn,
                      "payment_date": ymd, "remit_id": remit_id}
            write_ra(os.path.join(RA_DIR, f"RA_{bn}_{ymd}.txt"), header, lines)
            n_files += 1
            continue
        # PDF statement
        pdf_lines = [dict(l, service_date=yyyymmdd_to_iso(l["service_date"])) for l in lines]
        stmt_id = f"NS{rng.randint(10**6, 10**7 - 1)}"
        header = {"statement_id": stmt_id, "payment_date": pay_iso, "provider_name": prov_names[bn],
                  "billing_number": bn, "group_number": grp}
        name = f"NSTAR_{bn}_{ymd}.pdf"
        path = os.path.join(PDF_DIR, name)
        render_statement(path, header, pdf_lines, code_text, layout=rng.randint(0, 1))
        scanned = rng.random() < scan_share
        if scanned:
            degrade_to_scan(path, rng)
            n_scan += 1
        truth_lines = [{k: l[k] for k in ("accounting_number", "health_number", "service_date", "fee_code",
                                          "units", "billed_cents", "paid_cents", "explanatory_code")}
                       for l in pdf_lines]
        with open(os.path.join(PDF_TRUTH_DIR, name + ".json"), "w") as f:
            json.dump({"header": header, "scanned": scanned, "lines": truth_lines}, f, indent=1)
        n_pdf += 1

    print(f"Generated {n_claims} claims, {item_id} claim items, {n_files} RA files, "
          f"{n_pdf} PDF statements ({n_scan} scanned)")
    print(f"Database: {DB_PATH}")
    print(f"Remittance files: {RA_DIR}")


def main():
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--claims", type=int, default=2000)
    ap.add_argument("--seed", type=int, default=42)
    args = ap.parse_args()
    build(args.claims, args.seed)


if __name__ == "__main__":
    main()
