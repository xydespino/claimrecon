"""Load remittance files from the inbox into the database.

Validates control totals on each file. Files already loaded are skipped, so the
loader is safe to re-run (this is what an n8n / Power Automate trigger will call).

Usage:
    python -m claimrecon.load
"""

import os
import sqlite3

from claimrecon.ra_format import parse_ra, yyyymmdd_to_iso, RAFormatError
from claimrecon.generate import DB_PATH, RA_DIR


def quarantine(path: str) -> None:
    """Move a file that failed validation out of the inbox so it is reported once, not every day."""
    qdir = os.path.join(os.path.dirname(os.path.dirname(path)), "quarantine")
    os.makedirs(qdir, exist_ok=True)
    os.replace(path, os.path.join(qdir, os.path.basename(path)))


def load_all(db_path: str = DB_PATH, inbox: str = RA_DIR) -> dict:
    con = sqlite3.connect(db_path)
    done = {r[0] for r in con.execute("SELECT source_file FROM remittances")}
    stats = {"loaded": 0, "skipped": 0, "failed": 0, "lines": 0, "failed_names": []}

    for name in sorted(os.listdir(inbox)):
        if not name.endswith(".txt"):
            continue
        if name in done:
            stats["skipped"] += 1
            continue
        path = os.path.join(inbox, name)
        try:
            ra = parse_ra(path)
        except RAFormatError as e:
            print(f"REJECTED FILE {name}: {e}")
            stats["failed"] += 1
            stats["failed_names"].append(name)
            quarantine(path)
            continue

        h = ra.header
        with con:  # one transaction per file
            con.execute(
                """INSERT INTO remittances (remit_id, payer, group_number, billing_number, payment_date,
                   total_paid_cents, source_file, source_format) VALUES (?,?,?,?,?,?,?,?)""",
                (h["remit_id"], h["payer"], h["group_number"], h["billing_number"],
                 yyyymmdd_to_iso(h["payment_date"]), ra.trailer["total_paid_cents"],
                 name, "FIXED_WIDTH"),
            )
            con.executemany(
                """INSERT INTO remittance_lines
                   (remit_id, accounting_number, health_number, version_code, service_date,
                    fee_code, units, billed_cents, paid_cents, explanatory_code)
                   VALUES (?,?,?,?,?,?,?,?,?,?)""",
                [(h["remit_id"], d["accounting_number"], d["health_number"], d["version_code"],
                  yyyymmdd_to_iso(d["service_date"]), d["fee_code"], d["units"],
                  d["billed_cents"], d["paid_cents"], d["explanatory_code"] or None)
                 for d in ra.details],
            )
        stats["loaded"] += 1
        stats["lines"] += len(ra.details)

    con.close()
    print(f"Files loaded: {stats['loaded']}, skipped: {stats['skipped']}, "
          f"failed: {stats['failed']}, lines: {stats['lines']}")
    return stats


if __name__ == "__main__":
    load_all()
