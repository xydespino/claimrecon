-- ClaimRecon schema
-- Written for SQLite but kept close to ANSI SQL so it ports to Postgres / SQL Server.
-- All money is stored as integer cents to avoid floating point errors.

-- ---------- Reference data ----------

CREATE TABLE providers (
    provider_id      INTEGER PRIMARY KEY,
    billing_number   CHAR(6)      NOT NULL UNIQUE,
    group_number     CHAR(4)      NOT NULL,
    full_name        VARCHAR(100) NOT NULL,
    specialty        VARCHAR(50)  NOT NULL
);

CREATE TABLE patients (
    patient_id       INTEGER PRIMARY KEY,
    health_number    CHAR(10)     NOT NULL UNIQUE,   -- synthetic only
    version_code     CHAR(2)      NOT NULL,
    first_name       VARCHAR(50)  NOT NULL,
    last_name        VARCHAR(50)  NOT NULL,
    date_of_birth    DATE         NOT NULL,
    sex              CHAR(1)      NOT NULL
);

-- Illustrative fee schedule. Codes and amounts are made up, NOT real OHIP values.
CREATE TABLE fee_schedule (
    fee_code           CHAR(5)      PRIMARY KEY,
    description        VARCHAR(120) NOT NULL,
    amount_cents       INTEGER      NOT NULL,
    requires_referral  INTEGER      NOT NULL DEFAULT 0  -- boolean
);

-- Payer explanatory codes. Illustrative; swap in real MOH codes when you research them.
CREATE TABLE explanatory_codes (
    code          CHAR(2)      PRIMARY KEY,
    description   VARCHAR(200) NOT NULL,
    category      VARCHAR(30)  NOT NULL,   -- REDUCED / REJECTED / ADJUSTMENT
    fix_action    VARCHAR(200) NOT NULL
);

-- ---------- What the clinic submitted ----------

CREATE TABLE claims (
    claim_id           INTEGER PRIMARY KEY,
    accounting_number  CHAR(8)     NOT NULL UNIQUE,  -- clinic's own claim reference
    provider_id        INTEGER     NOT NULL REFERENCES providers(provider_id),
    patient_id         INTEGER     NOT NULL REFERENCES patients(patient_id),
    payer              VARCHAR(10) NOT NULL,
    service_date       DATE        NOT NULL,
    submitted_date     DATE        NOT NULL,
    referring_provider CHAR(6)                      -- NULL when no referral
);

CREATE TABLE claim_items (
    item_id          INTEGER PRIMARY KEY,
    claim_id         INTEGER  NOT NULL REFERENCES claims(claim_id),
    fee_code         CHAR(5)  NOT NULL REFERENCES fee_schedule(fee_code),
    units            INTEGER  NOT NULL DEFAULT 1,
    diagnosis_code   CHAR(3)  NOT NULL,
    billed_cents     INTEGER  NOT NULL
);

-- ---------- What the payer sent back ----------

CREATE TABLE remittances (
    remit_id          VARCHAR(12) PRIMARY KEY,
    payer             VARCHAR(10) NOT NULL,
    group_number      CHAR(4)     NOT NULL,
    billing_number    CHAR(6)     NOT NULL,
    payment_date      DATE        NOT NULL,
    total_paid_cents  INTEGER     NOT NULL,
    source_file       VARCHAR(200) NOT NULL,
    source_format     VARCHAR(20)  NOT NULL,    -- FIXED_WIDTH / PDF_TEXT / PDF_SCAN
    validation_status VARCHAR(20)  NOT NULL DEFAULT 'OK',  -- OK / TOTAL_MISMATCH
    statement_ref     VARCHAR(20),              -- payer's own statement number (PDFs)
    loaded_at         TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE remittance_lines (
    line_id            INTEGER PRIMARY KEY,
    remit_id           VARCHAR(12) NOT NULL REFERENCES remittances(remit_id),
    accounting_number  CHAR(8)     NOT NULL,
    health_number      CHAR(10)    NOT NULL,
    version_code       CHAR(2),
    service_date       DATE        NOT NULL,
    fee_code           CHAR(5)     NOT NULL,
    units              INTEGER     NOT NULL,
    billed_cents       INTEGER     NOT NULL,
    paid_cents         INTEGER     NOT NULL,
    explanatory_code   CHAR(2),                -- NULL / blank when paid as billed
    extraction_flags   VARCHAR(200)            -- PDF only: comma-separated validation notes
);

-- ---------- Reconciliation output ----------

CREATE TABLE reconciliation_results (
    result_id         INTEGER PRIMARY KEY,
    run_id            VARCHAR(30) NOT NULL,
    item_id           INTEGER     REFERENCES claim_items(item_id),     -- NULL for orphan payments
    line_id           INTEGER     REFERENCES remittance_lines(line_id), -- NULL for missing payments
    status            VARCHAR(30) NOT NULL,
    variance_cents    INTEGER     NOT NULL DEFAULT 0,   -- paid minus billed
    reason            VARCHAR(200),
    suggested_action  VARCHAR(200),
    resolved_by       VARCHAR(10) NOT NULL,   -- RULE / LLM / HUMAN
    confidence        REAL        NOT NULL,
    needs_review      INTEGER     NOT NULL DEFAULT 0,
    created_at        TIMESTAMP   NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- ---------- Audit trail of every model call ----------

CREATE TABLE llm_calls (
    call_id        INTEGER PRIMARY KEY,
    task           VARCHAR(20)  NOT NULL,   -- EXTRACT / TRIAGE
    provider       VARCHAR(20)  NOT NULL,
    model          VARCHAR(50)  NOT NULL,
    subject_ref    VARCHAR(50),             -- file name or item_id
    prompt_redacted TEXT        NOT NULL,   -- only the redacted prompt is ever stored
    response       TEXT,
    ok             INTEGER      NOT NULL,
    latency_ms     INTEGER,
    input_tokens   INTEGER,
    output_tokens  INTEGER,
    created_at     TIMESTAMP    NOT NULL DEFAULT CURRENT_TIMESTAMP
);

-- ---------- Ground truth for evaluation (generator writes this, pipeline never reads it) ----------

CREATE TABLE ground_truth (
    item_id         INTEGER PRIMARY KEY REFERENCES claim_items(item_id),
    scenario        VARCHAR(30) NOT NULL,
    expected_status VARCHAR(30) NOT NULL
);

CREATE INDEX ix_lines_match ON remittance_lines (accounting_number, fee_code, service_date);
CREATE INDEX ix_items_claim ON claim_items (claim_id);
