"""Render synthetic payer statements as PDFs, optionally degraded to look scanned.

The payer ("Northstar Health Benefits") is fictional. Two layouts are used so the
extractor can't rely on one fixed template, which is the whole reason to use
an LLM instead of a regex parser.
"""

import os
import random
import subprocess
import tempfile
from datetime import date

from PIL import Image, ImageFilter
from reportlab.lib.pagesizes import letter
from reportlab.pdfgen import canvas

PAYER_NAME = "Northstar Health Benefits"


def _fmt_money(cents: int) -> str:
    return f"${cents / 100:,.2f}"


def _fmt_date(iso: str, style: int) -> str:
    d = date.fromisoformat(iso)
    return d.strftime("%b %d, %Y") if style == 0 else d.strftime("%d/%m/%Y")


def render_statement(path: str, header: dict, lines: list, code_text: dict, layout: int) -> None:
    """header: statement_id, payment_date (iso), provider_name, billing_number, group_number
    lines: dicts with accounting_number, health_number, patient_name, service_date (iso),
           fee_code, units, billed_cents, paid_cents, explanatory_code"""
    c = canvas.Canvas(path, pagesize=letter)
    w, h = letter

    def page_header():
        c.setFont("Helvetica-Bold", 15)
        c.drawString(50, h - 55, PAYER_NAME)
        c.setFont("Helvetica", 9)
        c.drawString(50, h - 70, "Provider Payment Statement / Explanation of Benefits")
        if layout == 0:
            c.drawString(50, h - 95, f"Statement #: {header['statement_id']}")
            c.drawString(50, h - 108, f"Payment Date: {_fmt_date(header['payment_date'], 0)}")
            c.drawString(320, h - 95, f"Payee: {header['provider_name']}")
            c.drawString(320, h - 108, f"Provider No.: {header['billing_number']}   Group: {header['group_number']}")
        else:
            c.drawRightString(w - 50, h - 55, f"STMT {header['statement_id']}")
            c.drawString(50, h - 95, f"Paid to {header['provider_name']} (provider {header['billing_number']}, "
                                     f"group {header['group_number']}) on {_fmt_date(header['payment_date'], 1)}")

    page_header()
    y = h - 140
    if layout == 0:
        cols = [(50, "Claim Ref"), (110, "Member ID"), (185, "Patient"), (285, "DOS"),
                (355, "Proc"), (395, "Qty"), (425, "Billed"), (485, "Paid"), (535, "Rsn")]
    else:
        cols = [(50, "Svc Date"), (115, "Patient Name"), (220, "Health No."), (295, "Your Ref"),
                (355, "Code"), (395, "Units"), (425, "Charged"), (485, "Allowed"), (535, "Adj")]
    c.setFont("Helvetica-Bold", 8)
    for x, t in cols:
        c.drawString(x, y, t)
    y -= 4
    c.line(50, y, w - 40, y)
    y -= 12
    c.setFont("Helvetica", 8)

    for ln in lines:
        if y < 90:
            c.showPage()
            page_header()
            y = h - 140
            c.setFont("Helvetica", 8)
        dfmt = _fmt_date(ln["service_date"], layout)
        if layout == 0:
            vals = [ln["accounting_number"], ln["health_number"], ln["patient_name"][:18], dfmt,
                    ln["fee_code"], str(ln["units"]), _fmt_money(ln["billed_cents"]),
                    _fmt_money(ln["paid_cents"]), ln["explanatory_code"] or ""]
        else:
            vals = [dfmt, ln["patient_name"][:20], ln["health_number"], ln["accounting_number"],
                    ln["fee_code"], str(ln["units"]), _fmt_money(ln["billed_cents"]),
                    _fmt_money(ln["paid_cents"]), ln["explanatory_code"] or ""]
        for (x, _), v in zip(cols, vals):
            c.drawString(x, y, v)
        y -= 13

    y -= 8
    c.line(50, y + 6, w - 40, y + 6)
    total = sum(l["paid_cents"] for l in lines)
    c.setFont("Helvetica-Bold", 9)
    c.drawString(50, y - 6, f"Total Paid This Statement: {_fmt_money(total)}")
    y -= 30
    used = sorted({l["explanatory_code"] for l in lines if l["explanatory_code"]})
    if used:
        c.setFont("Helvetica-Bold", 8)
        c.drawString(50, y, "Reason codes")
        c.setFont("Helvetica", 8)
        for code in used:
            y -= 11
            c.drawString(50, y, f"{code}  {code_text.get(code, 'See payer manual')}")
    c.save()


def degrade_to_scan(pdf_path: str, rng: random.Random) -> None:
    """Rasterize, rotate slightly, blur, add speckle, and save back as an image-only PDF."""
    with tempfile.TemporaryDirectory() as tmp:
        subprocess.run(["pdftoppm", "-r", "150", "-gray", "-png", pdf_path, os.path.join(tmp, "p")],
                       check=True)
        pages = []
        for name in sorted(os.listdir(tmp)):
            im = Image.open(os.path.join(tmp, name)).convert("L")
            im = im.rotate(rng.uniform(-1.2, 1.2), expand=False, fillcolor=255)
            im = im.filter(ImageFilter.GaussianBlur(rng.uniform(0.3, 0.7)))
            px = im.load()
            for _ in range(int(im.size[0] * im.size[1] * 0.0015)):
                x, y = rng.randrange(im.size[0]), rng.randrange(im.size[1])
                px[x, y] = rng.choice([0, 90, 160])
            pages.append(im.convert("RGB"))
        pages[0].save(pdf_path, save_all=True, append_images=pages[1:], resolution=150)
