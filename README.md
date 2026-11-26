# ClaimRecon

**A tool that checks whether doctors got paid correctly, so billing clerks don't have to check
every line by hand.**

Doctors bill the health plan (and private insurers) for every visit. Weeks later the payer sends a
statement listing what it paid: some visits in full, some reduced, some rejected, some not at all.
Today a billing clerk compares those statements to the bills line by line.

ClaimRecon does that comparison automatically. It:

1. **Reads the payment statements**: structured files from the provincial plan, and PDFs from
   private insurers, including scanned ones (using OCR).
2. **Matches every payment to the bill it pays**, using simple rules first.
3. **Asks an AI model about the tricky cases only**, such as a payer that typed the claim number
   wrong. Patient details are hidden from the model, and code double-checks every answer.
4. **Sends the billing team a daily to-do list**: what to resubmit, what to chase, what to refund.

> All data is synthetic. Health numbers, names, fee codes, amounts, explanatory codes and the payer
> "Northstar Health Benefits" are invented. No real patient data is used anywhere in this project.

```mermaid
flowchart LR
    A[Payment statements<br/>files and PDFs] --> B[Read and check]
    B --> C[Match to bills<br/>with rules]
    C -->|clear cases, ~90%| E[Done automatically]
    C -->|tricky cases| D[AI triage<br/>patient data hidden]
    D -->|confident| E
    D -->|unsure| F[Clerk reviews]
    E --> G[Daily to-do list<br/>for the billing team]
    F --> G
```

### What goes in: payer statements, some of them scanned

![A digital and a scanned payer statement](docs/screenshots/01_payer_statements.png)

### What comes out: a daily to-do list for the billing team

![The daily exception digest](docs/screenshots/03_daily_digest.png)

### How well it works

![Rules only vs rules plus triage](docs/screenshots/04_results.png)

![Pipeline run and tests](docs/screenshots/02_pipeline_run.png)

## Results (2,000 synthetic claims, 82 remittances, seed 42)

| Metric | Rules only | Rules + triage |
|---|---:|---:|
| Auto-resolved, no human review | 89.6% | **91.3%** |
| Accuracy of auto-resolved items | 98.3% | **99.7%** |
| Wrong answers with no human check | 45 | **7** |
| Claims wrongly called MISSING with no human check | 41 | **2** \* |
| Review queue | 357 | **263** |
| Modeled clerk time saved per batch | | **~92 hrs (78%)** |

\* This is the costly mistake: a clerk resubmits a claim that was already paid or already rejected.
23 more claims are still labelled MISSING but now sit in the review queue, because the statement
they should have been on failed its control total.

| PDF extraction | Files | Control totals OK | Field accuracy |
|---|---:|---:|---:|
| Digital PDFs | 21 | 100% | 99.9% |
| Scanned PDFs (OCR) | 19 | 42% | 78.0% |

**These numbers use the offline heuristic provider** (see below). They are the baseline the LLM
has to beat. To get Claude's numbers, run with an API key and compare `data/report.md`.

## Architecture

```
 Provincial RA files          Private payer PDFs              Claims DB
 (fixed width)                (digital + scanned)                 │
       │                             │                            │
  load.py                      extract.py                         │
  control totals               text layer or OCR                  │
       │                       ─▶ redact PHI                      │
       │                       ─▶ LLM: text to JSON               │
       │                       ─▶ validate in code                │
       │                          (totals, check digits,          │
       │                           OCR fixes, known patients)     │
       ▼                             ▼                            ▼
  ───────────────────── remittance_lines ─────────────────────────
                                │
                          reconcile.py  (rules)
                          exact match ▶ fuzzy match ▶ missing / pending
                                │
                     ┌──────────┴──────────┐
               confident                 uncertain
              auto-resolved                  │
                                       triage.py  (LLM)
                                       retrieve candidates in code
                                       ─▶ redact ─▶ LLM decides + explains
                                       ─▶ guardrails in code
                                             │
                                   ┌─────────┴─────────┐
                              confident            review queue
                                │
                          evaluate.py: scored against ground truth,
                          before/after comparison, hours and dollars
```

## How the LLM is used, and how it's kept safe

The model does two narrow jobs: turning messy statement text into structure, and making a
judgement call on exceptions. Everything around it is deterministic code.

**Privacy**
- Health numbers and patient names are replaced with tokens (`[HN_3]`, `[PT_7]`) before any
  prompt is built. Matching is OCR-tolerant, so `Chioe Patel` and `91234S6782` are still caught.
- A hard check blocks the call if any known health number or name survives redaction.
- Only redacted prompts are logged (`llm_calls` table). Real values are restored on our side.
- The rules settle about 90% of items, so most patient records never reach a model at all.

**Guardrails (enforced in code, not trusted to the model)**
- The status must be one of the allowed values.
- A linked payment must be one of the candidates code retrieved; a made-up line ID is rejected.
- A payment can be linked to only one claim item.
- Confidence below 0.8 stays in the review queue.
- **The model can't clear a flag raised by failed data validation.** If a verdict rests on a PDF
  whose control total didn't reconcile, a human checks it, even when the model agrees with the rules.

Tests cover each guardrail with a fake provider that misbehaves on purpose.

**Audit trail.** Every model call records the task, provider, model, redacted prompt, response,
latency and token counts.

## Providers

| Provider | When | What it is |
|---|---|---|
| `anthropic` | `ANTHROPIC_API_KEY` is set | Claude via the Messages API (plain HTTPS, no SDK) |
| `offline` | no key, or `CLAIMRECON_PROVIDER=offline` | Regex and heuristic logic that reads the same redacted prompts |

The offline provider makes the pipeline runnable in CI and gives an honest baseline. The key
question for the LLM: the OCR text contains the identifiers for about 99% of lines, but the regex
parser structures only 62% of scanned lines perfectly. That gap is what the model should close.

```bash
export ANTHROPIC_API_KEY=...
export CLAIMRECON_MODEL=claude-haiku-5-5   # optional
python run_pipeline.py
```

## Running it every day (weekend 3)

`run_daily.py` is the production entry point. It processes only files that arrived since the last
run, reconciles, triages, and writes a digest for the billing team.

- **Exception digest** (`data/digest/`): an HTML email, a markdown copy and `latest.json`. Work is
  grouped by what to do next (resubmit, chase, refund or offset, investigate), with new exceptions
  marked. Health numbers are masked to the last 3 digits.
- **Late remittances.** When a payer's file for a provider and cycle hasn't arrived, its claims are
  PENDING and the digest names the missing file. It doesn't report hundreds of individually
  missing claims.
- **Quarantine.** A file that fails validation is moved to `data/inbox/quarantine/` and reported once.
- **Exit codes** 0 / 2 / 1 (clean / quarantined a file / crashed) let a scheduler branch without
  parsing logs.
- **Orchestration** (`orchestration/`): an importable n8n workflow (schedule, run, email the digest,
  Slack when something needs attention, alert on crash) and the Power Automate equivalent.
- **Power BI** (`powerbi/`): `python -m claimrecon.export_powerbi` writes a star schema with no
  patient identifiers. The build guide has the model, DAX measures, what-if parameters for the
  assumptions, and a 3-page layout. The measures reproduce `data/report.md` exactly.
- **Business case**: a one-page proposal for a 6-week shadow-mode pilot, with scenarios.

### See it running

n8n runs the pipeline on a schedule, reads the summary, and emails the billing team their to-do list:

![n8n workflow](docs/screenshots/05_n8n_workflow.png)

![Daily digest email](docs/screenshots/06_digest_email.png)

## Statuses

| Status | Meaning | Default action |
|---|---|---|
| PAID | Paid as billed | None |
| REDUCED | Paid less, explained by a code or the schedule rate | Update fee in billing software |
| REJECTED | Paid zero, with a rejection code | Fix per code and resubmit |
| DUPLICATE_PAYMENT | Same service paid more than once | Flag overpayment |
| MISMATCHED_REFERENCE | Payment found, but the payer keyed the reference (and sometimes the date) wrong | Link payment, don't resubmit |
| UNEXPLAINED_UNDERPAYMENT | Paid less with no explanation | Payer inquiry |
| MISSING | Payment cycle has passed and nothing was received | Check acceptance report, resubmit |
| ORPHAN_PAYMENT | Payment matches no claim | Investigate |
| PENDING | Payment cycle not reached, or the payer's remittance hasn't arrived | Wait; chase the payer if late |

## Run it

Needs Python 3.10+ and the system packages `tesseract` and `poppler-utils`.

```bash
pip install -r requirements.txt
python run_pipeline.py              # generate data + everything; report in data/report.md
python run_daily.py                 # production-style run on whatever is in the inbox
python -m claimrecon.export_powerbi # CSVs for the dashboard
python run_pipeline.py --no-pdfs    # weekend 1 behaviour, RA files only
python -m unittest discover tests
```

## Project layout

```
sql/schema.sql            reference data, claims, remittances, results, LLM audit log, ground truth
claimrecon/generate.py    synthetic claims and remittances with injected problems at known rates
claimrecon/ra_format.py   fixed-width RA writer and parser
claimrecon/pdf_render.py  payer PDF statements in two layouts, plus scan degradation
claimrecon/load.py        validated, idempotent RA loader
claimrecon/extract.py     PDF ▶ text/OCR ▶ redact ▶ LLM ▶ validate ▶ load
claimrecon/redact.py      PHI tokenization, restore, leak check
claimrecon/llm.py         provider interface, Claude provider, audit logging
claimrecon/offline.py     heuristic baseline provider
claimrecon/reconcile.py   rule-based matcher
claimrecon/triage.py      LLM triage of the review queue with guardrails
claimrecon/evaluate.py    scoring, before/after comparison, time-saved model
claimrecon/digest.py      daily exception digest (HTML, markdown, JSON)
claimrecon/export_powerbi.py  star-schema CSV export
run_daily.py              scheduler entry point
orchestration/            n8n workflow JSON + Power Automate guide
powerbi/                  dashboard build guide (model, DAX, pages)
```

## Known limitations

- **Remaining auto-resolved errors (7).** Most are harmless label differences, e.g. OCR read a
  reference as `90001257`, so a clean claim is labelled MISMATCHED_REFERENCE but still linked to the
  correct payment. Two are real misses involving duplicate payments on statements that dropped a line.
- **Scanned PDFs are text-only.** Sending page images to a vision model would likely extract better,
  but redacting PHI inside images needs OCR bounding boxes and masking first. Not done yet.
- **Formats are simplified.** The RA layout is my own, loosely based on provincial remittance files,
  not the official MOH specification. Fee codes and explanatory codes are illustrative.

## Roadmap

- [x] Weekend 1: schema, synthetic generator, RA parser, rule-based reconciliation, evaluation
- [x] Weekend 2: PDF statements (digital + scanned OCR), PHI redaction, LLM extraction and triage
      with guardrails, audit log, offline baseline, before/after evaluation
- [x] Weekend 3: daily incremental run, exception digest, late-remittance detection, quarantine,
      n8n workflow + Power Automate guide, Power BI export and build guide, business case
- [ ] Run with Claude and publish the LLM vs baseline comparison
- [ ] Build the Power BI report from the guide; save a PDF of page 1 to docs/
- [ ] Loom walkthrough (2 to 3 minutes)
