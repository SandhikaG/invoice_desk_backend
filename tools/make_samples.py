"""Generates the fictional reference data and the 9 sample invoice PDFs.

Run from the project root:  python tools/make_samples.py
Every company, GSTIN and bank account here is invented.
"""
import csv
import io
import json
import random
import re
import sys
from pathlib import Path

from PIL import Image, ImageFilter
import pypdfium2 as pdfium
from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.units import mm
from reportlab.pdfgen import canvas

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from app.gst import make_gstin  # noqa: E402

DATA = ROOT / "data"
SAMPLES = ROOT / "samples"
DATA.mkdir(exist_ok=True)
SAMPLES.mkdir(exist_ok=True)

BUYER = {
    "name": "Northwind Components Pvt Ltd",
    "gstin": make_gstin("29", "AABCN4471K"),
    "address": "Plot 14, Peenya Industrial Area, Bengaluru 560058, Karnataka",
}

V = {
    "V001": dict(name="Kaveri Logistics Pvt Ltd", aliases="Kaveri Logistics Private Limited|Kaveri Logistics",
                 gstin=make_gstin("29", "AAGCK4821L"), bank="HDFC Bank", account="50200012345678", ifsc="HDFC0001234",
                 address="No. 88, Hosur Road, Bengaluru 560068"),
    "V002": dict(name="Helix Cloud Services LLP", aliases="Helix Cloud Services|Helix Cloud",
                 gstin=make_gstin("27", "AAJFH7730P"), bank="Kotak Mahindra Bank", account="9912345601", ifsc="KKBK0000652",
                 address="Unit 402, Baner Road, Pune 411045, Maharashtra"),
    "V003": dict(name="Brightline Print Solutions Pvt Ltd", aliases="Brightline Print Solutions|Brightline Prints",
                 gstin=make_gstin("29", "AAFCB2290Q"), bank="ICICI Bank", account="012305004567", ifsc="ICIC0000123",
                 address="21, 5th Cross, Rajajinagar, Bengaluru 560010"),
    "V004": dict(name="Ananta Packaging Industries", aliases="Ananta Packaging",
                 gstin=make_gstin("33", "AAPFA5521M"), bank="State Bank of India", account="38912345678", ifsc="SBIN0007788",
                 address="SIDCO Estate, Ambattur, Chennai 600098, Tamil Nadu"),
    "V005": dict(name="Shree Ganesh Electricals", aliases="Sri Ganesh Electricals|Shree Ganesh Electrical Works",
                 gstin=make_gstin("29", "BQKPS6612R"), bank="Canara Bank", account="0412101009988", ifsc="CNRB0000412",
                 address="7, Old Market Road, Yeshwanthpur, Bengaluru 560022"),
    "V006": dict(name="Nimbus Office Supplies Pvt Ltd", aliases="Nimbus Office Supplies",
                 gstin=make_gstin("29", "AADCN9034H"), bank="Axis Bank", account="917020045566778", ifsc="UTIB0000009",
                 address="45, Residency Road, Bengaluru 560025"),
}
UNKNOWN = dict(name="Quickfix Facility Services", gstin=make_gstin("29", "ABMFQ3310D"), bank="Bank of Baroda",
               account="29870100012345", ifsc="BARB0RAJAJI", address="12, Magadi Road, Bengaluru 560023")

POS = [
    ("PO-2026-101", "V003", 48500, 18, "2026-11-10", "Catalogue printing and trade show banners"),
    ("PO-2026-102", "V001", 100000, 18, "2026-11-05", "Inbound freight and warehousing, November"),
    ("PO-2026-103", "V002", 200000, 18, "2026-10-01", "Managed cloud operations, Oct to Dec 2026"),
    ("PO-2026-104", "V004", 75000, 18, "2026-11-12", "Corrugated boxes and carton sleeves"),
    ("PO-2026-105", "V005", 50000, 18, "2026-11-15", "Electrical rewiring, 2nd floor production area"),
    ("PO-2026-106", "V006", 32000, 18, "2026-11-20", "Copier paper and chair mats"),
    ("PO-2026-107", "V005", 20000, 18, "2026-11-25", "Emergency lighting service"),
]


def write_reference_data():
    with open(DATA / "vendors.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["vendor_id", "legal_name", "aliases", "gstin", "bank_name", "account_number", "ifsc", "status"])
        for vid, v in V.items():
            w.writerow([vid, v["name"], v["aliases"], v["gstin"], v["bank"], v["account"], v["ifsc"], "active"])
    with open(DATA / "purchase_orders.csv", "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["po_number", "vendor_id", "po_amount", "gst_rate", "po_date", "description", "billed_to_date", "status"])
        for po, vid, amt, rate, d, desc in POS:
            w.writerow([po, vid, amt, rate, d, desc, 0, "open"])
    (DATA / "buyer.json").write_text(json.dumps(BUYER, indent=2), encoding="utf-8")


def inr(x: float) -> str:
    """Indian digit grouping: 1,20,000.00"""
    neg = x < 0
    x = abs(round(x, 2))
    whole, frac = f"{x:.2f}".split(".")
    if len(whole) > 3:
        head, tail = whole[:-3], whole[-3:]
        parts = []
        while len(head) > 2:
            parts.insert(0, head[-2:])
            head = head[:-2]
        if head:
            parts.insert(0, head)
        whole = ",".join(parts) + "," + tail
    return ("-" if neg else "") + whole + "." + frac


# ---------------------------------------------------------------- layouts
def style_a(path, vendor, display_name, inv_no, inv_date, po, items, taxes, bank_note=None, bank=None):
    """Corporate layout: TAX INVOICE, HSN column, totals box, bank block."""
    c = canvas.Canvas(str(path), pagesize=A4)
    W, H = A4
    accent = colors.HexColor("#1f3a5f")
    c.setFillColor(accent)
    c.setFont("Helvetica-Bold", 16)
    c.drawString(20 * mm, H - 25 * mm, display_name)
    c.setFillColor(colors.black)
    c.setFont("Helvetica", 9)
    c.drawString(20 * mm, H - 31 * mm, vendor["address"])
    c.drawString(20 * mm, H - 36 * mm, f"GSTIN: {vendor['gstin']}")
    c.setFont("Helvetica-Bold", 14)
    c.drawRightString(W - 20 * mm, H - 25 * mm, "TAX INVOICE")
    c.setFont("Helvetica", 10)
    y = H - 50 * mm
    for label, val in [("Invoice No", inv_no), ("Invoice Date", inv_date), ("PO Reference", po)]:
        if val:
            c.drawString(120 * mm, y, f"{label}: {val}")
            y -= 6 * mm
    c.setFont("Helvetica-Bold", 10)
    c.drawString(20 * mm, H - 50 * mm, "Bill To")
    c.setFont("Helvetica", 10)
    c.drawString(20 * mm, H - 56 * mm, BUYER["name"])
    c.drawString(20 * mm, H - 61 * mm, BUYER["address"].replace(", Karnataka", ""))
    c.drawString(20 * mm, H - 66 * mm, f"GSTIN: {BUYER['gstin']}")
    # table
    y = H - 82 * mm
    c.setFillColor(colors.HexColor("#e9eef5"))
    c.rect(20 * mm, y - 2 * mm, W - 40 * mm, 8 * mm, stroke=0, fill=1)
    c.setFillColor(colors.black)
    c.setFont("Helvetica-Bold", 9)
    cols = [22, 32, 120, 140, 160, 190]
    for x, h in zip(cols, ["#", "Description", "HSN/SAC", "Qty", "Rate", "Amount"]):
        if h in ("Rate", "Amount"):
            c.drawRightString((x + (10 if h == "Rate" else 0)) * mm, y, h)
        else:
            c.drawString(x * mm, y, h)
    c.setFont("Helvetica", 9)
    y -= 9 * mm
    sub = 0
    for i, (desc, hsn, qty, rate) in enumerate(items, 1):
        amt = qty * rate
        sub += amt
        c.drawString(22 * mm, y, str(i))
        c.drawString(32 * mm, y, desc)
        c.drawString(120 * mm, y, hsn)
        c.drawString(140 * mm, y, str(qty))
        c.drawRightString(170 * mm, y, inr(rate))
        c.drawRightString(190 * mm, y, inr(amt))
        y -= 7 * mm
    c.line(20 * mm, y + 3 * mm, W - 20 * mm, y + 3 * mm)
    y -= 4 * mm
    c.drawString(130 * mm, y, "Sub Total")
    c.drawRightString(190 * mm, y, inr(sub))
    total = sub
    for name, rate in taxes:
        y -= 6 * mm
        t = round(sub * rate / 100, 2)
        total += t
        c.drawString(130 * mm, y, f"{name} @ {rate}%")
        c.drawRightString(190 * mm, y, inr(t))
    y -= 8 * mm
    c.setFont("Helvetica-Bold", 10)
    c.drawString(130 * mm, y, "Grand Total (INR)")
    c.drawRightString(190 * mm, y, inr(total))
    # bank
    b = bank or vendor
    y -= 20 * mm
    c.setFont("Helvetica-Bold", 10)
    c.drawString(20 * mm, y, "Bank details for payment")
    c.setFont("Helvetica", 9)
    if bank_note:
        y -= 6 * mm
        c.setFillColor(colors.HexColor("#b42318"))
        c.drawString(20 * mm, y, bank_note)
        c.setFillColor(colors.black)
    y -= 6 * mm
    c.drawString(20 * mm, y, f"Bank: {b['bank']}")
    y -= 5 * mm
    c.drawString(20 * mm, y, f"Account Number: {b['account']}")
    y -= 5 * mm
    c.drawString(20 * mm, y, f"IFSC: {b['ifsc']}")
    c.setFont("Helvetica-Oblique", 8)
    c.drawString(20 * mm, 20 * mm, "This is a computer generated invoice. Payment due within 30 days.")
    c.save()
    return sub, total


def style_b(path, vendor, inv_no, inv_date, po, items, taxes):
    """Simpler services layout: INVOICE, Bill No., Your PO, Taxable Value."""
    c = canvas.Canvas(str(path), pagesize=A4)
    W, H = A4
    c.setFont("Helvetica-Bold", 15)
    c.drawString(20 * mm, H - 24 * mm, vendor["name"])
    c.setFont("Helvetica", 9)
    c.drawString(20 * mm, H - 30 * mm, vendor["address"])
    c.drawString(20 * mm, H - 35 * mm, f"GST No: {vendor['gstin']}")
    c.setStrokeColor(colors.HexColor("#0e7c66"))
    c.setLineWidth(2)
    c.line(20 * mm, H - 40 * mm, W - 20 * mm, H - 40 * mm)
    c.setFont("Helvetica-Bold", 13)
    c.drawString(20 * mm, H - 50 * mm, "INVOICE")
    c.setFont("Helvetica", 10)
    c.drawString(20 * mm, H - 58 * mm, f"Bill No.: {inv_no}")
    c.drawString(20 * mm, H - 64 * mm, f"Dated: {inv_date}")
    if po:
        c.drawString(20 * mm, H - 70 * mm, f"Your PO: {po}")
    c.drawString(110 * mm, H - 58 * mm, "Customer:")
    c.drawString(110 * mm, H - 64 * mm, BUYER["name"])
    c.drawString(110 * mm, H - 70 * mm, f"GSTIN {BUYER['gstin']}")
    y = H - 86 * mm
    c.setFont("Helvetica-Bold", 9)
    c.drawString(20 * mm, y, "Description")
    c.drawString(130 * mm, y, "Qty")
    c.drawRightString(165 * mm, y, "Unit Price")
    c.drawRightString(190 * mm, y, "Amount")
    c.setLineWidth(0.5)
    c.line(20 * mm, y - 2 * mm, W - 20 * mm, y - 2 * mm)
    c.setFont("Helvetica", 9)
    y -= 8 * mm
    sub = 0
    for desc, qty, rate in items:
        amt = qty * rate
        sub += amt
        c.drawString(20 * mm, y, desc)
        c.drawString(130 * mm, y, str(qty))
        c.drawRightString(165 * mm, y, inr(rate))
        c.drawRightString(190 * mm, y, inr(amt))
        y -= 7 * mm
    y -= 4 * mm
    c.drawString(120 * mm, y, "Taxable Value")
    c.drawRightString(190 * mm, y, inr(sub))
    total = sub
    for name, rate in taxes:
        y -= 6 * mm
        t = round(sub * rate / 100, 2)
        total += t
        c.drawString(120 * mm, y, f"{name} @ {rate}%")
        c.drawRightString(190 * mm, y, inr(t))
    y -= 8 * mm
    c.setFont("Helvetica-Bold", 10)
    c.drawString(120 * mm, y, "Total Amount Payable")
    c.drawRightString(190 * mm, y, inr(total))
    c.setFont("Helvetica", 9)
    y -= 22 * mm
    c.drawString(20 * mm, y, f"Please remit to {vendor['bank']}, A/c No {vendor['account']}, IFSC {vendor['ifsc']}")
    c.save()
    return sub, total


def style_c(path, vendor, bill_no, date, lines, amount_text, tax_text):
    """Small vendor, typed letter style. Used for the scanned case."""
    c = canvas.Canvas(str(path), pagesize=A4)
    W, H = A4
    c.setFont("Courier-Bold", 15)
    c.drawCentredString(W / 2, H - 25 * mm, vendor["name"].upper())
    c.setFont("Courier", 10)
    c.drawCentredString(W / 2, H - 31 * mm, vendor["address"])
    c.drawCentredString(W / 2, H - 37 * mm, f"GSTIN: {vendor['gstin']}")
    c.setFont("Courier-Bold", 13)
    c.drawCentredString(W / 2, H - 50 * mm, "INVOICE")
    c.setFont("Courier", 11)
    c.drawString(25 * mm, H - 62 * mm, f"Bill No: {bill_no}")
    c.drawRightString(W - 25 * mm, H - 62 * mm, f"Date: {date}")
    c.drawString(25 * mm, H - 74 * mm, "To,")
    c.drawString(25 * mm, H - 80 * mm, BUYER["name"])
    c.drawString(25 * mm, H - 86 * mm, "Peenya Industrial Area, Bengaluru")
    y = H - 102 * mm
    for ln in lines:
        c.drawString(25 * mm, y, ln)
        y -= 7 * mm
    y -= 6 * mm
    c.setFont("Courier-Bold", 12)
    c.drawString(25 * mm, y, amount_text)
    c.setFont("Courier", 11)
    y -= 7 * mm
    c.drawString(25 * mm, y, tax_text)
    y -= 18 * mm
    c.drawString(25 * mm, y, f"Bank: {vendor['bank']}  A/c No: {vendor['account']}  IFSC: {vendor['ifsc']}")
    y -= 25 * mm
    c.drawRightString(W - 25 * mm, y, "For " + vendor["name"])
    c.drawRightString(W - 25 * mm, y - 14 * mm, "Proprietor")
    c.save()


def make_scanned(src_pdf: Path, dst_pdf: Path, angle=0.7, seed=7):
    """Turns a digital PDF into an image-only 'phone scan' PDF (no text layer)."""
    rnd = random.Random(seed)
    page = pdfium.PdfDocument(str(src_pdf))[0]
    img = page.render(scale=200 / 72).to_pil().convert("L")
    img = img.rotate(angle, resample=Image.BICUBIC, expand=False, fillcolor=255)
    px = img.load()
    w, h = img.size
    for _ in range(w * h // 60):
        x, y = rnd.randrange(w), rnd.randrange(h)
        px[x, y] = max(0, min(255, px[x, y] + rnd.randint(-70, 40)))
    img = img.filter(ImageFilter.GaussianBlur(0.6))
    # slight paper tint
    img = Image.merge("RGB", (img, img.point(lambda v: int(v * 0.985)), img.point(lambda v: int(v * 0.95))))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=72)
    Image.open(buf).save(dst_pdf, "PDF", resolution=200)
    src_pdf.unlink()


def build_invoices():
    manifest = []

    def add(file, title, tests, expected):
        manifest.append(dict(file=file, title=title, tests=tests, expected=expected))

    v = V
    cgst_sgst = [("CGST", 9), ("SGST", 9)]
    igst = [("IGST", 18)]

    # 1 happy path
    style_a(SAMPLES / "01_brightline_happy_path.pdf", v["V003"], v["V003"]["name"], "INV/2026/0042", "02-Dec-2026",
            "PO-2026-101",
            [("Product catalogue printing, 500 copies", "998912", 1, 32500.0),
             ("Trade show banners, 3 x 6 ft", "998912", 4, 4000.0)], cgst_sgst)
    add("01_brightline_happy_path.pdf", "Clean invoice, PO quoted",
        "Happy path: every stage passes", "approve")

    # 2 within tolerance (and an ambiguous-looking date that only one reading fits)
    style_b(SAMPLES / "02_kaveri_within_tolerance.pdf", v["V001"], "KL/2026/0918", "04/12/2026", "PO-2026-102",
            [("Inbound freight, Chennai to Bengaluru (Nov)", 1, 62350.0),
             ("Warehouse handling charges", 1, 38000.0)], cgst_sgst)
    add("02_kaveri_within_tolerance.pdf", "₹350 over the PO (within tolerance)",
        "Small overrun is approved with a note; the 04/12 date is read correctly using the PO date", "approve")

    # 3 + 4 split invoices on one PO
    style_b(SAMPLES / "03_helix_split_part1.pdf", v["V002"], "INV-HL-1041", "31 Oct 2026", "PO-2026-103",
            [("Managed cloud operations, October 2026", 1, 80000.0),
             ("Cloud cost optimisation review", 1, 40000.0)], igst)
    add("03_helix_split_part1.pdf", "Split billing, invoice 1 of 2",
        "Partial billing: PO stays open with ₹80,000 left", "approve")
    style_b(SAMPLES / "04_helix_split_part2.pdf", v["V002"], "INV-HL-1057", "30 Nov 2026", "PO-2026-103",
            [("Managed cloud operations, November 2026", 1, 80000.0),
             ("Incident response retainer, November 2026", 1, 15000.0)], igst)
    add("04_helix_split_part2.pdf", "Split billing, invoice 2 of 2",
        "Edge case 1: together the two invoices overrun the PO", "review")

    # 5 duplicate re-sent as a scan with a reformatted number
    tmp = SAMPLES / "_tmp5.pdf"
    style_a(tmp, v["V003"], v["V003"]["name"], "INV-2026-42", "02-Dec-2026", "PO-2026-101",
            [("Product catalogue printing, 500 copies", "998912", 1, 32500.0),
             ("Trade show banners, 3 x 6 ft", "998912", 4, 4000.0)], cgst_sgst)
    make_scanned(tmp, SAMPLES / "05_brightline_resent_scan.pdf", angle=0.6, seed=5)
    add("05_brightline_resent_scan.pdf", "Invoice 1 re-sent as a phone scan",
        "Edge case 2: duplicate with a different file and number format (OCR path)", "reject")

    # 6 bank details changed
    new_bank = dict(bank="Yes Bank", account="023163700001234", ifsc="YESB0000231")
    style_a(SAMPLES / "06_ananta_bank_change.pdf", v["V004"], v["V004"]["name"], "AP/1187", "05-Dec-2026",
            "PO-2026-104",
            [("Corrugated shipper boxes, 5-ply", "481910", 2500, 24.0),
             ("Printed carton sleeves", "481920", 1500, 10.0)], igst,
            bank_note="Please note our updated bank details below.", bank=new_bank)
    add("06_ananta_bank_change.pdf", "Known vendor, new bank account",
        "Edge case 3: bank details differ from the vendor master", "review")

    # 7 scanned, no PO, tax inclusive
    tmp = SAMPLES / "_tmp7.pdf"
    style_c(tmp, v["V005"], "SGE/112", "28/11/2026",
            ["Being charges for electrical rewiring work", "at 2nd floor production area, as per", "work order discussed with Mr. Rao."],
            "Amount: Rs. 59,000/-", "(inclusive of GST @ 18%)")
    make_scanned(tmp, SAMPLES / "07_shreeganesh_scan_no_po.pdf", angle=-0.8, seed=7)
    add("07_shreeganesh_scan_no_po.pdf", "Scanned, no PO number, tax inclusive",
        "Edge case 4: OCR, tax backed out, PO inferred from open POs", "review")

    # 8 name variant + IGST on an intra-state supply
    style_a(SAMPLES / "08_nimbus_wrong_tax_type.pdf", v["V006"], "Nimbus Office Supplies Private Limited", "NOS-7781",
            "03/12/2026", "PO-2026-106",
            [("A4 copier paper, 75 GSM (box of 5 reams)", "4802", 40, 650.0),
             ("Ergonomic chair mats", "3918", 6, 1000.0)], igst)
    add("08_nimbus_wrong_tax_type.pdf", "Name written differently, IGST charged",
        "GSTIN matches despite the name; IGST on a Karnataka to Karnataka supply is caught", "review")

    # 9 unknown vendor
    style_b(SAMPLES / "09_quickfix_unknown_vendor.pdf", UNKNOWN, "QF-0311", "07 Dec 2026", "PO-2026-109",
            [("Deep cleaning, office floor 3", 1, 18000.0)], cgst_sgst)
    add("09_quickfix_unknown_vendor.pdf", "Vendor not in the master",
        "Unknown vendor is rejected", "reject")

    # 10 missing invoice number and date, one bundled line
    style_a(SAMPLES / "10_shreeganesh_missing_details.pdf", v["V005"], v["V005"]["name"], None, None, "PO-2026-107",
            [("Emergency lighting service, as per PO (all inclusive)", "995461", 1, 17500.0)], cgst_sgst)
    add("10_shreeganesh_missing_details.pdf", "No invoice number or date",
        "Can't be filed or checked for duplicates by number, so it goes to review and the vendor is asked for both",
        "review")

    # grouping used by the Demo invoices page
    meta = {"01": ("clean", None), "02": ("clean", None), "03": ("clean", None), "04": ("edge", "Edge case 1"),
            "05": ("edge", "Edge case 2"), "06": ("edge", "Edge case 3"), "07": ("edge", "Edge case 4"),
            "08": ("other", None), "09": ("other", None), "10": ("other", None)}
    for x in manifest:
        x["group"], x["kind"] = meta[x["file"][:2]]
        x["tests"] = re.sub(r"^Edge case \d: ", "", x["tests"])
        x["tests"] = x["tests"][0].upper() + x["tests"][1:]
    (SAMPLES / "manifest.json").write_text(json.dumps(manifest, indent=2, ensure_ascii=False), encoding="utf-8")


if __name__ == "__main__":
    write_reference_data()
    build_invoices()
    print("Reference data and samples written.")
