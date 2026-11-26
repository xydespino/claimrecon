"""Offline heuristic stand-ins for the two model tasks.

They read the exact same redacted prompts the LLM gets, so the pipeline,
logging and guardrails are exercised end to end without an API key. They are
also the baseline: the LLM has to beat these numbers to justify its cost.
"""

import json
import re
from datetime import date, datetime

_FIX = str.maketrans({"O": "0", "o": "0", "I": "1", "l": "1", "S": "5", "|": "1", "D": "0", "B": "8"})
_MON = r"(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)"


def _section(prompt: str, tag: str) -> str:
    m = re.search(rf"<{tag}>\n?(.*?)\n?</{tag}>", prompt, re.S)
    return m.group(1) if m else ""


def _cents(s: str):
    s = s.replace(",", "").replace(" ", "").translate(_FIX)
    m = re.match(r"\$?(\d+)[.,]?(\d{2})$", s)
    return int(m.group(1)) * 100 + int(m.group(2)) if m else None


def _date(s: str):
    if re.match(r"[\dOIl|]{1,2}\s?/", s):   # only numeric dates get OCR fixes ("Sep" must stay "Sep")
        s = s.translate(_FIX)
    for fmt in ("%b %d, %Y", "%b %d,%Y", "%d/%m/%Y"):
        try:
            return datetime.strptime(s.replace(" ,", ",").strip(), fmt).date().isoformat()
        except ValueError:
            pass
    return None


def extract(prompt: str) -> dict:
    text = _section(prompt, "statement_text")
    out = {"statement_id": None, "payment_date": None, "billing_number": None,
           "group_number": None, "total_paid_cents": None, "lines": []}

    m = re.search(r"NS\s?([\dOIlS]{7})", text)
    out["statement_id"] = "NS" + m.group(1).translate(_FIX) if m else None
    m = re.search(r"Provider No\.?:?\s*([\dOIlS]{6})|provider\s+([\dOIlS]{6})", text)
    out["billing_number"] = (m.group(1) or m.group(2)).translate(_FIX) if m else None
    m = re.search(r"[Gg]roup:?\s*(G[\dOIlS]{3})", text)
    out["group_number"] = "G" + m.group(1)[1:].translate(_FIX) if m else None
    m = re.search(rf"Payment Date:?\s*({_MON}\W*\d{{1,2}},?\s*\d{{4}})", text)
    if m:
        out["payment_date"] = _date(re.sub(r"[^\w, ]", "", m.group(1)).replace(",", ", ").replace("  ", " "))
    else:
        m = re.search(r"\bon\s+([\dOIlS]{2}/[\dOIlS]{2}/[\dOIlS]{4})", text)
        out["payment_date"] = _date(m.group(1)) if m else None
    m = re.search(r"Total Paid.*?(\$[\d,]+\.\d{2})", text)
    out["total_paid_cents"] = _cents(m.group(1)) if m else None

    for raw in text.splitlines():
        hn = re.search(r"\[HN_\d+\]", raw)
        fee = re.search(r"\b[XK][\dOIlSDB]{3}[A4]\b", raw)
        if not (hn and fee):
            continue
        money = re.findall(r"\$\s?[\d,]+[.,]\s?\d{2}", raw)
        if len(money) < 2:
            continue
        acct = re.search(r"(?<![\d])[\dOI]{8}(?![\d])", raw.replace("[HN", " [HN"))
        d = (re.search(rf"{_MON}\s?\.?\d{{1,2}}\s?,?\s?\d{{4}}", raw)
             or re.search(r"[\dOIlS]{2}\s?/\s?[\dOIlS]{2}\s?/\s?[\dOIlS]{4}", raw))
        dtxt = None
        if d:
            g = d.group(0)
            if "/" in g:
                dtxt = _date(g.replace(" ", ""))
            else:
                mm = re.match(rf"{_MON}\s?\.?(\d{{1,2}})\s?,?\s?(\d{{4}})", g)
                dtxt = _date(f"{mm.group(1)} {mm.group(2)}, {mm.group(3)}") if mm else None
        after_fee = raw[fee.end():]
        u = re.match(r"\W*(\d)\b", after_fee)
        tail = raw[raw.rfind(money[-1]) + len(money[-1]):]
        code = re.search(r"\b([A-Za-z]{2})\b", tail)
        out["lines"].append({
            "accounting_number": acct.group(0).translate(_FIX) if acct else None,
            "health_number": hn.group(0),
            "service_date": dtxt,
            "fee_code": "X" + fee.group(0)[1:4].translate(_FIX) + "A",
            "units": int(u.group(1)) if u else 1,
            "billed_cents": _cents(money[-2]),
            "paid_cents": _cents(money[-1]),
            "explanatory_code": code.group(1).upper() if code else "",
        })
    return out


def _acct_dist(a: str, b: str) -> int:
    from claimrecon.reconcile import edit_distance
    return edit_distance(a or "", b or "")


def triage(prompt: str) -> dict:
    case = json.loads(_section(prompt, "case"))
    item, rule = case["item"], case["rule_result"]
    status = rule["status"]
    svc = date.fromisoformat(item["service_date"])

    if status == "MISSING":
        scored = []
        for c in case["candidates"]:
            if c["fee_code"] != item["fee_code"]:
                continue
            try:
                ddays = abs((date.fromisoformat(c["service_date"]) - svc).days)
            except ValueError:
                continue
            same_pt = c["health_number"] == item["health_number"]
            dist = _acct_dist(c["accounting_number"], item["accounting_number"])
            if ddays <= 2 and (same_pt or dist <= 1) and dist <= 2:
                scored.append((ddays + dist - (2 if same_pt else 0), c))
        scored.sort(key=lambda x: x[0])
        if scored and (len(scored) == 1 or scored[0][0] < scored[1][0]):
            c = scored[0][1]
            return {"status": "MISMATCHED_REFERENCE", "matched_line_id": c["line_id"],
                    "reason": (f"Same patient and fee code; payer reference {c['accounting_number']} vs ours "
                               f"{item['accounting_number']}, service date {c['service_date']} vs "
                               f"{item['service_date']}. Payer keying error."),
                    "suggested_action": "Link payment to claim. Do not resubmit.",
                    "confidence": 0.85}
        return {"status": "MISSING", "matched_line_id": None,
                "reason": "No plausible payment found among candidates",
                "suggested_action": "Check claim acceptance report; resubmit if payer has no record",
                "confidence": 0.85}

    line = rule.get("matched_line") or {}
    if status == "UNEXPLAINED_UNDERPAYMENT":
        paid, billed, sched = line.get("paid_cents", 0), item["billed_cents"], case["fee_schedule_cents"]
        if paid == sched and billed > sched:
            return {"status": "REDUCED", "matched_line_id": line.get("line_id"),
                    "reason": "Paid exactly the schedule rate; billed above schedule but payer omitted the code",
                    "suggested_action": "Update fee to schedule rate", "confidence": 0.8}
        pct = paid / billed if billed else 0
        return {"status": "UNEXPLAINED_UNDERPAYMENT", "matched_line_id": line.get("line_id"),
                "reason": f"Paid {pct:.0%} of billed and {paid / sched:.0%} of schedule with no reason code",
                "suggested_action": "Open payer inquiry with claim reference and service details",
                "confidence": 0.6}
    if status == "REJECTED":
        code = line.get("explanatory_code")
        if code in case.get("known_codes", {}):
            # A known code: the rule already explained it; agree and keep its action
            return {"status": "REJECTED", "matched_line_id": line.get("line_id"),
                    "reason": f"{code}: {case['known_codes'][code]}",
                    "suggested_action": rule.get("suggested_action"), "confidence": 0.9}
        return {"status": "REJECTED", "matched_line_id": line.get("line_id"),
                "reason": f"Paid $0 with code {code}, which is not in our code table",
                "suggested_action": f"Look up code {code} in the payer manual and add it to explanatory_codes",
                "confidence": 0.7}
    if status == "MISMATCHED_REFERENCE":
        return {"status": status, "matched_line_id": line.get("line_id"),
                "reason": "Patient, date and fee code agree; reference differs by 2 characters",
                "suggested_action": "Link payment to claim", "confidence": 0.85}
    # DUPLICATE_PAYMENT, OVERPAYMENT and anything else: keep the rule verdict
    return {"status": status, "matched_line_id": line.get("line_id"), "reason": rule.get("reason"),
            "suggested_action": rule.get("suggested_action"), "confidence": rule.get("confidence", 0.5)}
