"""Fixed-width remittance advice (RA) format: writer and parser.

This is a simplified layout INSPIRED BY provincial remittance files such as OHIP's
remittance advice. It is not the official MOH specification. Once you have the
real spec, only this file needs to change.

Every record is 80 characters, starting with a 3-character record type.

HR1  header      one per file
DTL  detail      one per paid / adjusted / rejected service
TRL  trailer     one per file, with a control count and total
"""

from dataclasses import dataclass

RECORD_LEN = 80

# (field name, start, length, kind)  start is 0-based; kind: "s" string, "n" integer
LAYOUTS = {
    "HR1": [
        ("record_type", 0, 3, "s"),
        ("payer", 3, 4, "s"),
        ("group_number", 7, 4, "s"),
        ("billing_number", 11, 6, "s"),
        ("payment_date", 17, 8, "s"),   # YYYYMMDD
        ("remit_id", 25, 12, "s"),
    ],
    "DTL": [
        ("record_type", 0, 3, "s"),
        ("accounting_number", 3, 8, "s"),
        ("health_number", 11, 10, "s"),
        ("version_code", 21, 2, "s"),
        ("service_date", 23, 8, "s"),
        ("fee_code", 31, 5, "s"),
        ("units", 36, 2, "n"),
        ("billed_cents", 38, 9, "n"),
        ("paid_cents", 47, 9, "n"),
        ("explanatory_code", 56, 2, "s"),
    ],
    "TRL": [
        ("record_type", 0, 3, "s"),
        ("record_count", 3, 6, "n"),
        ("total_paid_cents", 9, 11, "n"),
    ],
}


class RAFormatError(ValueError):
    pass


def _format_record(rec_type: str, values: dict) -> str:
    buf = [" "] * RECORD_LEN
    for name, start, length, kind in LAYOUTS[rec_type]:
        raw = rec_type if name == "record_type" else values.get(name, "")
        if kind == "n":
            text = str(int(raw or 0)).zfill(length)
        else:
            text = str(raw or "").ljust(length)
        if len(text) > length:
            raise RAFormatError(f"{rec_type}.{name} value {raw!r} exceeds {length} chars")
        buf[start:start + length] = list(text)
    return "".join(buf)


def _parse_record(line: str) -> dict:
    line = line.rstrip("\r\n").ljust(RECORD_LEN)
    rec_type = line[:3]
    if rec_type not in LAYOUTS:
        raise RAFormatError(f"Unknown record type {rec_type!r}")
    out = {}
    for name, start, length, kind in LAYOUTS[rec_type]:
        chunk = line[start:start + length]
        out[name] = int(chunk) if kind == "n" else chunk.strip()
    return out


def yyyymmdd_to_iso(s: str) -> str:
    return f"{s[0:4]}-{s[4:6]}-{s[6:8]}"


def iso_to_yyyymmdd(s: str) -> str:
    return s.replace("-", "")


@dataclass
class RemittanceFile:
    header: dict
    details: list
    trailer: dict


def write_ra(path: str, header: dict, details: list) -> None:
    lines = [_format_record("HR1", header)]
    lines += [_format_record("DTL", d) for d in details]
    total = sum(int(d["paid_cents"]) for d in details)
    lines.append(_format_record("TRL", {"record_count": len(details), "total_paid_cents": total}))
    with open(path, "w", newline="\n") as f:
        f.write("\n".join(lines) + "\n")


def parse_ra(path: str) -> RemittanceFile:
    """Parse and validate one RA file. Raises RAFormatError on control-total mismatch."""
    header, trailer, details = None, None, []
    with open(path) as f:
        for n, line in enumerate(f, 1):
            if not line.strip():
                continue
            rec = _parse_record(line)
            t = rec["record_type"]
            if t == "HR1":
                if header is not None:
                    raise RAFormatError(f"{path}:{n} second header")
                header = rec
            elif t == "DTL":
                details.append(rec)
            elif t == "TRL":
                trailer = rec
    if header is None or trailer is None:
        raise RAFormatError(f"{path}: missing header or trailer")
    if trailer["record_count"] != len(details):
        raise RAFormatError(f"{path}: trailer count {trailer['record_count']} != {len(details)} details")
    paid = sum(d["paid_cents"] for d in details)
    if trailer["total_paid_cents"] != paid:
        raise RAFormatError(f"{path}: trailer total {trailer['total_paid_cents']} != {paid}")
    return RemittanceFile(header, details, trailer)
