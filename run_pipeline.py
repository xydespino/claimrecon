"""Run the whole pipeline: generate, load RA files, extract PDFs, reconcile, triage, evaluate.

Provider: set ANTHROPIC_API_KEY to use Claude, or CLAIMRECON_PROVIDER=offline for the heuristic baseline.
"""

import argparse

from claimrecon.generate import build
from claimrecon.load import load_all
from claimrecon.extract import extract_all
from claimrecon.reconcile import reconcile
from claimrecon.triage import triage
from claimrecon.evaluate import evaluate

if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--claims", type=int, default=2000)
    ap.add_argument("--seed", type=int, default=42)
    ap.add_argument("--no-pdfs", action="store_true", help="skip the PDF payer (weekend 1 behaviour)")
    args = ap.parse_args()

    build(args.claims, args.seed, pdfs=not args.no_pdfs)
    load_all()
    if not args.no_pdfs:
        extract_all()
    rule_run = reconcile()
    final_run = triage(rule_run)
    print()
    evaluate(final_run)
