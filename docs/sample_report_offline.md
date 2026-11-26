# ClaimRecon evaluation: run_20261126_003938_triage

## Headline

- Claim items reconciled: **2,964**
- Overall accuracy vs ground truth: **98.5%**
- Auto-resolved (no human review): **91.3%** with **99.7%** accuracy
- Routed to review queue: **263** (257 claim items + 6 orphan payments)

## Rules only vs rules + triage

Triage provider: offline / heuristic-v1 (382 calls)

| Metric | Rules only | + Triage |
|---|---:|---:|
| Overall accuracy | 97.1% | 98.5% |
| Auto-resolved | 89.6% | 91.3% |
| Accuracy of auto-resolved | 98.3% | 99.7% |
| Wrong answers with no human check | 45 | 7 |
| Claims wrongly called MISSING (total) | 67 | 25 |
| ...of which auto-resolved, no human check | 41 | 2 |
| Review queue size | 357 | 263 |

## Accuracy by status

| Status | Support | Precision | Recall |
|---|---:|---:|---:|
| DUPLICATE_PAYMENT | 55 | 98.1% | 94.5% |
| MISMATCHED_REFERENCE | 128 | 96.2% | 99.2% |
| MISSING | 167 | 87.0% | 100.0% |
| PAID | 1956 | 99.9% | 98.2% |
| PENDING | 0 | 0.0% | 0.0% |
| REDUCED | 175 | 100.0% | 100.0% |
| REJECTED | 399 | 100.0% | 98.7% |
| UNEXPLAINED_UNDERPAYMENT | 84 | 89.4% | 100.0% |

## Remaining errors

| Expected | Predicted | Count |
|---|---|---:|
| PAID | MISSING | 22 |
| PAID | UNEXPLAINED_UNDERPAYMENT | 8 |
| PAID | MISMATCHED_REFERENCE | 4 |
| REJECTED | MISSING | 2 |
| REJECTED | UNEXPLAINED_UNDERPAYMENT | 2 |
| DUPLICATE_PAYMENT | PAID | 2 |
| PAID | DUPLICATE_PAYMENT | 1 |
| REJECTED | PENDING | 1 |
| DUPLICATE_PAYMENT | MISMATCHED_REFERENCE | 1 |
| MISMATCHED_REFERENCE | MISSING | 1 |

## Dollars at stake (variance vs billed)

| Status | Amount |
|---|---:|
| REJECTED | -$26,544.00 |
| MISSING | -$11,947.00 |
| REDUCED | -$2,102.80 |
| UNEXPLAINED_UNDERPAYMENT | -$2,034.80 |
| MISMATCHED_REFERENCE | $0.00 |
| PENDING | $0.00 |
| DUPLICATE_PAYMENT | $3,432.00 |

## PDF extraction accuracy

| Source | Files | Control totals OK | Lines found | Field accuracy | Perfect lines |
|---|---:|---:|---:|---:|---:|
| PDF_TEXT | 21 | 100% | 245/245 | 99.9% | 99.2% |
| PDF_SCAN | 19 | 42% | 214/236 | 78.0% | 62.3% |

Extraction provider: offline / heuristic-v1, 40/40 calls succeeded

## Modeled time saved

Assumptions: 2.5 min to manually reconcile a remittance line, 6.0 min to review a flagged exception, $32/hr loaded clerk cost.

- Manual effort for 2,830 remittance lines: **117.9 hrs**
- Effort with ClaimRecon (review queue only): **26.3 hrs**
- Saved: **91.6 hrs (78%)**, about **$2,932** for this batch
