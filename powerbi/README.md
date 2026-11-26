# Power BI impact dashboard: build guide

Run `python -m claimrecon.export_powerbi` after the daily run. It writes 7 CSVs to `data/powerbi/`.
Patient identifiers are never exported.

## 1. Load

**Get data ▸ Folder ▸ `data/powerbi`**, then **Transform data** and expand each CSV into its own
query named after the file (or use **Text/CSV** once per file). In Power Query:

- Set `run_timestamp_utc`, `loaded_at_utc` and `created_at_utc` to Date/Time, and `service_date`,
  `payment_date` and `run_date` to Date.
- Set `billed`, `paid`, `variance`, `total_paid` and `schedule_amount` to Fixed decimal number.
- Set the flags (`needs_review`, `is_latest`, `is_latest_pass`, `ok`, `is_correct_synthetic`) to Whole number.

## 2. Model

```
dim_run ──1:*── fact_reconciliation ──*:1── dim_status
                     │        │
                     *        *
                     1        1
              dim_provider   dim_fee_code
                     1
                     *
            fact_remittance_file        fact_llm_call   (standalone)

dim_date ──1:*── fact_reconciliation[service_date]
```

| From | To | Cardinality | Filter direction |
|---|---|---|---|
| fact_reconciliation[run_id] | dim_run[run_id] | many to one | single |
| fact_reconciliation[status] | dim_status[status] | many to one | single |
| fact_reconciliation[provider_id] | dim_provider[provider_id] | many to one | single |
| fact_reconciliation[fee_code] | dim_fee_code[fee_code] | many to one | single |
| fact_remittance_file[provider_id] | dim_provider[provider_id] | many to one | single |
| fact_reconciliation[service_date] | dim_date[Date] | many to one | single |

Calculated table:

```DAX
dim_date =
ADDCOLUMNS (
    CALENDAR ( DATE ( 2025, 1, 1 ), DATE ( 2027, 12, 31 ) ),
    "Year", YEAR ( [Date] ),
    "Month", FORMAT ( [Date], "mmm yyyy" ),
    "Month Sort", YEAR ( [Date] ) * 100 + MONTH ( [Date] )
)
```

Mark `dim_date` as a date table. Sort `dim_status[bucket]` and `dim_status[status]` by `sort_order`.

## 3. What-if parameters

**Modeling ▸ New parameter ▸ Numeric range.** Keep the default "add slicer" option.

| Parameter | Min | Max | Increment | Default |
|---|---:|---:|---:|---:|
| Manual Minutes per Line | 1 | 5 | 0.5 | 2.5 |
| Review Minutes per Exception | 2 | 15 | 1 | 6 |
| Clerk Hourly Cost | 20 | 60 | 1 | 32 |

These are the assumptions behind every time and money number, so leaving them on the page lets
leadership challenge them live. That makes for a better conversation than a fixed figure.

## 4. Measures

Put these in a `_Measures` table. Measures marked *(synthetic)* depend on ground truth, which
only exists for generated data; label them that way on the report.

```DAX
Claim Items =
CALCULATE ( COUNTROWS ( fact_reconciliation ), NOT ISBLANK ( fact_reconciliation[item_id] ) )

Auto-resolved Items =
CALCULATE ( [Claim Items], fact_reconciliation[needs_review] = 0 )

Auto-resolve % =
DIVIDE ( [Auto-resolved Items], [Claim Items] )

Review Queue =
CALCULATE ( COUNTROWS ( fact_reconciliation ), fact_reconciliation[needs_review] = 1 )

Revenue at Risk =
- CALCULATE (
    SUM ( fact_reconciliation[variance] ),
    fact_reconciliation[status] IN { "REJECTED", "MISSING", "UNEXPLAINED_UNDERPAYMENT" }
)

Overpayments =
CALCULATE (
    SUM ( fact_reconciliation[variance] ),
    fact_reconciliation[status] IN { "DUPLICATE_PAYMENT", "OVERPAYMENT" }
)

Lines Reconciled =
SUM ( dim_run[lines_reconciled] )

Manual Hours =
[Lines Reconciled] * [Manual Minutes per Line Value] / 60

Assisted Hours =
[Review Queue] * [Review Minutes per Exception Value] / 60

Hours Saved =
[Manual Hours] - [Assisted Hours]

Hours Saved % =
DIVIDE ( [Hours Saved], [Manual Hours] )

Labour Saved $ =
[Hours Saved] * [Clerk Hourly Cost Value]

Accuracy (synthetic) =
DIVIDE (
    CALCULATE ( [Claim Items], fact_reconciliation[is_correct_synthetic] = 1 ),
    [Claim Items]
)

Unchecked Errors (synthetic) =
CALCULATE (
    [Claim Items],
    fact_reconciliation[needs_review] = 0,
    fact_reconciliation[is_correct_synthetic] = 0
)

Model Calls =
COUNTROWS ( fact_llm_call )

Model Tokens =
SUM ( fact_llm_call[input_tokens] ) + SUM ( fact_llm_call[output_tokens] )

Avg Model Latency (s) =
DIVIDE ( AVERAGE ( fact_llm_call[latency_ms] ), 1000 )

Model Call Success % =
DIVIDE ( CALCULATE ( COUNTROWS ( fact_llm_call ), fact_llm_call[ok] = 1 ), [Model Calls] )

Files Failing Control Totals % =
DIVIDE (
    CALCULATE ( COUNTROWS ( fact_remittance_file ), fact_remittance_file[validation_status] <> "OK" ),
    COUNTROWS ( fact_remittance_file )
)
```

`Model Tokens` is blank when the offline provider ran (it reports no tokens). It fills in once
the pipeline runs on Claude.

## 5. Pages

### Page 1: Impact (for leadership)

No page filter here: each visual looks at different runs, so filter per visual.

| Visual | Fields | Visual-level filter |
|---|---|---|
| 4 cards | Hours Saved (Hours Saved % as reference label), Labour Saved $, Auto-resolve %, Revenue at Risk | `dim_run[is_latest] = 1` |
| Clustered bar: "What triage adds" | Axis `dim_run[run_type]`; values Unchecked Errors (synthetic), Review Queue | `dim_run[is_latest_pass] = 1` |
| Line: "Auto-resolve rate by run" | Axis `dim_run[run_timestamp_utc]`; value Auto-resolve % | `dim_run[run_type] = "Rules + triage"` |
| What-if slicers | The three parameters, in a narrow right-hand panel titled "Assumptions" | none |

### Page 2: Worklist (for the billing team)

Page filter: `dim_run[is_latest] = 1`

| Visual | Fields |
|---|---|
| Matrix | Rows `dim_status[bucket]` ▸ `dim_status[status]`; columns `dim_provider[provider_name]`; values Claim Items, Revenue at Risk |
| Stacked bar | Axis `dim_provider[provider_name]`; legend `dim_status[bucket]`; value Review Queue |
| Slicers | `fact_reconciliation[payer]`, `fact_reconciliation[source_format]`, `fact_reconciliation[needs_review]` |
| Drillthrough page "Provider detail" | Table of claim items for one provider: service_date, fee_code, status, billed, paid, variance, resolved_by, confidence |

### Page 3: Quality and cost (for the automation owner)

| Visual | Fields |
|---|---|
| Bar: "Accuracy by status (synthetic)" | Axis `dim_status[status]`; value Accuracy (synthetic); page filter `is_latest = 1` |
| Stacked column: "Payer files by source" | Axis `fact_remittance_file[source_format]`; legend `validation_status`; value count of remit_id |
| Cards | Model Calls, Model Tokens, Avg Model Latency (s), Model Call Success %, Files Failing Control Totals % |
| Table | `fact_llm_call` grouped by task and model: Model Calls, Model Tokens, Avg Model Latency (s) |

## 6. Design notes

- Use the same status colours on every page: Done in grey, Waiting in blue, Resubmit and Chase
  in amber, Refund or offset in purple, Investigate and Unmatched payments in red.
- Put a text box on page 1: "Synthetic data. Time and cost figures depend on the assumptions in
  the right-hand panel."
- Name the file `ClaimRecon Impact.pbix`, and save a PDF export of page 1 into `docs/` so people
  can see it without Power BI.
