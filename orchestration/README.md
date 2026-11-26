# Orchestration

`run_daily.py` is the single entry point a scheduler calls. It processes only new files, so it's
safe to re-run, and it reports through exit codes and `data/digest/latest.json`, so the scheduler
never has to parse logs.

| Exit code | Meaning | What the scheduler should do |
|---|---|---|
| 0 | Clean run | Send the digest |
| 2 | Ran, but a file failed validation and was quarantined | Send the digest; it lists the file |
| 1 | Crashed | Alert the automation owner with the log tail; send no digest |

`latest.json` carries `alert: true` when there are quarantined files, late remittances, or more
than 50 new exceptions. That flag decides whether the team also gets pinged in chat.

## Option A: n8n (self-hosted)

`n8n_claimrecon_daily.json` is an importable workflow:

```
Weekdays 7am ─▶ Run ClaimRecon ─▶ Read summary and log ─▶ Parse results ─▶ Run crashed?
                                                                            │yes ─▶ Email: run failed
                                                                            │no  ─▶ Read digest HTML ─▶ Email digest to billing team
                                                                                                          ─▶ Needs attention? ─▶ Slack #billing-ops
```

1. In n8n: **Workflows ▸ Import from file**, then choose the JSON.
2. Change `/opt/claimrecon` to wherever the repo lives on the n8n host.
3. Add SMTP credentials to both email nodes and Slack credentials to the Slack node, and change
   the example addresses.
4. Set `ANTHROPIC_API_KEY` in the n8n host's environment, or leave it unset to run the offline provider.

The Execute Command node only exists in self-hosted n8n, which is also what you'd want for PHI:
the files never leave your infrastructure.

## Option B: Power Automate

The same flow with a cloud flow and an on-premises data gateway. The gateway lets the cloud flow
reach the server where Python and the files live.

| Step | Power Automate action | Setting |
|---|---|---|
| 1 | **Recurrence** | Weekdays, 7:00, Eastern time |
| 2 | **Run a script** via a Desktop flow (Power Automate Desktop) | `python run_daily.py`, working folder = repo; capture the exit code into `ExitCode` |
| 3 | **Get file content** (File System connector, through the gateway) | `data\digest\latest.json` |
| 4 | **Parse JSON** | Schema generated from a sample `latest.json` |
| 5 | **Condition** `ExitCode` equals 1 | Yes: **Send an email (V2)** to the automation owner with `data\last_run.log`. No: continue |
| 6 | **Get file content** | the path in `html_path` |
| 7 | **Send an email (V2)** to the billing shared mailbox | Body = file content, Is HTML = Yes; Subject uses `review_queue` and `new_in_queue` |
| 8 | **Condition** `alert` is true | Yes: **Post message in a chat or channel** (Teams) to the billing ops channel |

Alternative trigger: swap step 1 for **When a file is created in a folder** on the remittance
drop folder (SharePoint or the File System connector) to run as soon as a payer file lands,
instead of on a schedule.

## Operational notes

- **Quarantine.** Files that fail validation are moved to `data/inbox/quarantine/`. Fix or re-request
  the file, then drop it back in the inbox; the next run picks it up.
- **Late remittances.** If a payer's file for a provider and cycle hasn't arrived, its claims show
  as PENDING with a "not received" reason, and the digest lists the file. They aren't flagged as
  hundreds of individually missing claims.
- **Audit.** Every model call is in the `llm_calls` table with its redacted prompt and response.
