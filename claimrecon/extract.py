"""Extract payer PDF statements into the remittance tables.

    PDF ──▶ text layer (pdfplumber) or OCR (despeckle + threshold + tesseract)
        ──▶ redact health numbers and patient names
        ──▶ model returns JSON (statement header + lines)
        ──▶ restore real values, then validate and correct in code:
              control total, fee code / reference OCR fixes, health number
              check digit, snap to known patient, unknown reason codes
        ──▶ load into remittances / remittance_lines with per-line flags

The model never decides what's valid. It only turns text into structure, and
deterministic checks decide whether to trust it.

Usage:
    python -m claimrecon.extract
"""

import glob
import os
import sqlite3
import subprocess
import tempfile
from datetime import date

import pdfplumber
import pytesseract
from PIL import Image, ImageFilter

from claimrecon.generate import DB_PATH, PDF_DIR, PDF_PAYER, luhn_digit
from claimrecon.llm import get_provider, call_logged
from claimrecon.load import quarantine
from claimrecon.reconcile import edit_distance
from claimrecon.redact import Redactor, assert_clean

SYSTEM = ("You convert physician payment statements (explanations of benefits) into JSON for a "
          "billing reconciliation system. Reply with one JSON object and nothing else.")

PROMPT = """Extract this payer statement into JSON with exactly this shape:

{{
  "statement_id": "string",
  "payment_date": "YYYY-MM-DD",
  "billing_number": "6-digit provider number",
  "group_number": "string",
  "total_paid_cents": integer,
  "lines": [
    {{
      "accounting_number": "the clinic's 8-digit claim reference (may be labelled Claim Ref or Your Ref)",
      "health_number": "patient health number token exactly as shown, e.g. [HN_3]",
      "service_date": "YYYY-MM-DD",
      "fee_code": "5 characters, letter + 3 digits + letter, e.g. X003A",
      "units": integer,
      "billed_cents": integer,
      "paid_cents": integer,
      "explanatory_code": "2-letter reason/adjustment code, or empty string"
    }}
  ]
}}

Rules:
- Money in integer cents: $1,234.50 -> 123450.
- Dates may be "Jun 01, 2026" or day-first "01/06/2026". Output ISO.
- The text may come from OCR. Fix obvious OCR confusions inside numbers and codes
  (O->0, I or l->1, S->5) but do not guess values that are unreadable; use null.
- Patient identifiers are replaced with tokens like [HN_1] and [PT_2]. Copy tokens as-is.
  Do not include patient names in the output.
- One object per service line, in the order they appear. Ignore page headers,
  footers and the reason code legend.

<statement_text>
{text}
</statement_text>"""

_OCR_FIX = str.maketrans({"O": "0", "o": "0", "I": "1", "l": "1", "S": "5", "B": "8"})


def pdf_text(path: str) -> tuple:
    """Return (text, method) where method is PDF_TEXT or PDF_SCAN."""
    with pdfplumber.open(path) as doc:
        text = "\n".join(pg.extract_text() or "" for pg in doc.pages)
    if len(text.strip()) > 50:
        return text, "PDF_TEXT"
    pages = []
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run(["pdftoppm", "-r", "300", "-gray", "-png", path, os.path.join(tmp, "p")], check=True)
        for img in sorted(glob.glob(os.path.join(tmp, "p*.png"))):
            im = Image.open(img).convert("L").filter(ImageFilter.MedianFilter(3))
            im = im.point(lambda v: 255 if v > 170 else 0)
            pages.append(pytesseract.image_to_string(im, config="--psm 6"))
    return "\n".join(pages), "PDF_SCAN"


def _to_int(v):
    if v is None:
        return None
    if isinstance(v, (int, float)):
        return int(round(v))
    s = str(v).replace("$", "").replace(",", "").strip().translate(_OCR_FIX)
    try:
        return int(round(float(s) * 100)) if "." in s else int(s)
    except ValueError:
        return None


def _hn_valid(hn: str) -> bool:
    return bool(hn) and len(hn) == 10 and hn.isdigit() and luhn_digit(hn[:9]) == hn[9]


def validate(stmt: dict, ctx: dict) -> tuple:
    """Normalize and check one extracted statement. Returns (header, lines, status)."""
    lines_out = []
    for ln in stmt.get("lines") or []:
        flags = []
        acct = str(ln.get("accounting_number") or "").translate(_OCR_FIX)
        acct = "".join(ch for ch in acct if ch.isdigit()).zfill(8)[-8:]

        fee = str(ln.get("fee_code") or "").upper().strip()
        if len(fee) == 5:
            fee = fee[0] + fee[1:4].translate(_OCR_FIX) + fee[4]
        if fee not in ctx["fee_codes"]:
            flags.append("FEE_CODE_UNKNOWN")

        hn = "".join(str(ln.get("health_number") or "").translate(_OCR_FIX).split())
        if not (_hn_valid(hn) and hn in ctx["health_numbers"]):
            near = [k for k in ctx["health_numbers"] if edit_distance(hn, k) <= 2] if hn else []
            if len(near) == 1:
                hn = near[0]
                flags.append("HN_CORRECTED")
            else:
                flags.append("HN_INVALID")

        try:
            svc = date.fromisoformat(str(ln.get("service_date"))).isoformat()
        except ValueError:
            svc, flags = "1900-01-01", flags + ["DATE_UNREADABLE"]

        billed, paid = _to_int(ln.get("billed_cents")), _to_int(ln.get("paid_cents"))
        if billed is None or paid is None:
            flags.append("AMOUNT_UNREADABLE")
            billed, paid = billed or 0, paid or 0
        elif paid > billed:
            flags.append("PAID_GT_BILLED")

        code = str(ln.get("explanatory_code") or "").upper().strip()[:2]
        if code and code not in ctx["codes"]:
            flags.append("CODE_UNKNOWN")

        lines_out.append({
            "accounting_number": acct, "health_number": hn, "service_date": svc, "fee_code": fee,
            "units": _to_int(ln.get("units")) or 1, "billed_cents": billed, "paid_cents": paid,
            "explanatory_code": code or None, "extraction_flags": ",".join(flags) or None,
        })

    total = _to_int(stmt.get("total_paid_cents"))
    status = "OK" if total == sum(l["paid_cents"] for l in lines_out) else "TOTAL_MISMATCH"
    header = {
        "statement_id": str(stmt.get("statement_id") or "")[:12],
        "payment_date": str(stmt.get("payment_date") or ""),
        "billing_number": "".join(ch for ch in str(stmt.get("billing_number") or "") if ch.isdigit()),
        "group_number": str(stmt.get("group_number") or ""),
        "total_paid_cents": total if total is not None else sum(l["paid_cents"] for l in lines_out),
    }
    return header, lines_out, status


def extract_all(db_path: str = DB_PATH, inbox: str = PDF_DIR, provider=None) -> dict:
    provider = provider or get_provider()
    con = sqlite3.connect(db_path)
    done = {r[0] for r in con.execute("SELECT source_file FROM remittances")}
    patients = con.execute("SELECT health_number, first_name || ' ' || last_name FROM patients").fetchall()
    ctx = {
        "health_numbers": {p[0] for p in patients},
        "fee_codes": {r[0] for r in con.execute("SELECT fee_code FROM fee_schedule")},
        "codes": {r[0] for r in con.execute("SELECT code FROM explanatory_codes")},
        "providers": {r[0]: r[1] for r in con.execute("SELECT billing_number, group_number FROM providers")},
    }
    names = [p[1] for p in patients]
    stats = {"loaded": 0, "skipped": 0, "failed": 0, "lines": 0, "total_mismatch": 0, "flagged_lines": 0,
             "failed_names": []}

    for path in sorted(glob.glob(os.path.join(inbox, "*.pdf"))):
        name = os.path.basename(path)
        if name in done:
            stats["skipped"] += 1
            continue
        text, method = pdf_text(path)
        red = Redactor(names)
        safe = red.redact(text)
        prompt = PROMPT.format(text=safe)
        try:
            assert_clean(prompt, ctx["health_numbers"], names)
            raw = call_logged(con, provider, "EXTRACT", name, SYSTEM, prompt)
        except Exception as e:
            con.commit()
            print(f"FAILED {name}: {e}")
            stats["failed"] += 1
            stats["failed_names"].append(name)
            quarantine(path)
            continue
        header, lines, status = validate(red.restore(raw), ctx)
        if header["billing_number"] not in ctx["providers"]:
            print(f"FAILED {name}: provider number {header['billing_number']!r} not recognized")
            stats["failed"] += 1
            stats["failed_names"].append(name)
            quarantine(path)
            continue

        remit_id = header["statement_id"] or name[:12]
        with con:
            con.execute("""INSERT INTO remittances (remit_id, payer, group_number, billing_number, payment_date,
                           total_paid_cents, source_file, source_format, validation_status, statement_ref)
                           VALUES (?,?,?,?,?,?,?,?,?,?)""",
                        (remit_id, PDF_PAYER, header["group_number"], header["billing_number"],
                         header["payment_date"], header["total_paid_cents"], name, method, status,
                         header["statement_id"]))
            con.executemany("""INSERT INTO remittance_lines (remit_id, accounting_number, health_number,
                               version_code, service_date, fee_code, units, billed_cents, paid_cents,
                               explanatory_code, extraction_flags) VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                            [(remit_id, l["accounting_number"], l["health_number"], None, l["service_date"],
                              l["fee_code"], l["units"], l["billed_cents"], l["paid_cents"],
                              l["explanatory_code"], l["extraction_flags"]) for l in lines])
        stats["loaded"] += 1
        stats["lines"] += len(lines)
        stats["total_mismatch"] += status != "OK"
        stats["flagged_lines"] += sum(1 for l in lines if l["extraction_flags"])

    con.close()
    print(f"PDFs loaded: {stats['loaded']} (provider: {provider.name}), failed: {stats['failed']}, "
          f"lines: {stats['lines']}, flagged lines: {stats['flagged_lines']}, "
          f"control-total mismatches: {stats['total_mismatch']}")
    return stats


if __name__ == "__main__":
    extract_all()
