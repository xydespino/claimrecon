"""Production-style daily run. This is what the scheduler (n8n / Power Automate) calls.

Unlike run_pipeline.py it does NOT generate data. It:
  1. loads any new RA files from data/inbox/ra
  2. extracts any new PDF statements from data/inbox/pdf
  3. reconciles everything and triages the review queue
  4. writes the exception digest (data/digest/)
  5. prints the digest summary as JSON on the last line of stdout

Re-running with no new files is safe: nothing is loaded twice.

Exit codes (so the orchestrator can branch without parsing anything):
  0  ran cleanly
  2  ran, but at least one file failed validation and needs a person
  1  crashed

Usage:
    python run_daily.py
"""

import json
import sys
import traceback

from claimrecon.load import load_all
from claimrecon.extract import extract_all
from claimrecon.reconcile import reconcile
from claimrecon.triage import triage
from claimrecon.digest import build_digest


def main() -> int:
    ra = load_all()
    pdf = extract_all()
    rule_run = reconcile()
    final_run = triage(rule_run)
    files = {
        "ra_loaded": ra["loaded"], "ra_skipped": ra["skipped"], "ra_failed": ra["failed"],
        "pdf_loaded": pdf["loaded"], "pdf_skipped": pdf["skipped"], "pdf_failed": pdf["failed"],
        "pdf_total_mismatch": pdf["total_mismatch"],
        "failed_names": ra.get("failed_names", []) + pdf.get("failed_names", []),
    }
    summary = build_digest(final_run, files_today=files)
    print(json.dumps(summary))
    return 2 if summary["failed_files"] else 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except Exception:
        traceback.print_exc()
        sys.exit(1)
