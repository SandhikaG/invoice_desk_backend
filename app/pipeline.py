"""The nine-stage invoice pipeline and the rules engine that makes the decision.

Each stage returns findings with a severity:
  reject  -> the invoice cannot be paid (certain failures only)
  review  -> a person must look; the finding says exactly what to check
  note    -> worth knowing, does not block
The decision is the most severe finding. No model output decides anything directly.
"""
import hashlib
import re
import threading
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from rapidfuzz import fuzz

from . import config, extract, gst, store

STAGES = [
    (1, "intake", "Intake"),
    (2, "read", "Read"),
    (3, "extract", "Extract fields"),
    (4, "validate", "Validate"),
    (5, "vendor", "Vendor match"),
    (6, "po", "PO match"),
    (7, "duplicates", "Duplicate check"),
    (8, "tax", "Tax check"),
    (9, "decide", "Decide and act"),
]
SEVERITY_ORDER = {"reject": 0, "review": 1, "note": 2}

# Stages 6 to 9 read the ledger (PO balances, earlier invoices) and then write to it. Two runs doing that at
# the same time could both pass the duplicate check or both bill the same PO balance, so this part runs one
# invoice at a time. Reading the PDF and extracting fields (stages 1 to 5) still run in parallel.
LEDGER_LOCK = threading.Lock()

# What actually runs at each stage. Shown in the UI so nothing is a black box.
STAGE_TOOLS = {
    "intake": "Python hashlib (SHA-256 fingerprint)",
    "read": "pdfplumber (text layer)",
    "extract": "Rules parser (Python regex)",
    "validate": "Python rules: date logic, arithmetic",
    "vendor": "GSTIN checksum + RapidFuzz name match",
    "po": "Rules engine + MongoDB purchase_orders",
    "duplicates": "SHA-256 + MongoDB runs ledger",
    "tax": "GST rules (state codes from GSTIN)",
    "decide": "Rules engine: most severe finding wins",
}


# ------------------------------------------------------------------ formatting
def inr(x) -> str:
    if x is None:
        return "?"
    neg = x < 0
    x = abs(round(float(x), 2))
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
    s = "₹" + whole + ("" if frac == "00" else "." + frac)
    return ("-" if neg else "") + s


def pct(x) -> str:
    return f"{x:.2f}".rstrip("0").rstrip(".") + "%"


def fmt_date(d: date | None) -> str:
    return d.strftime("%d %b %Y").lstrip("0") if d else "?"


def mask(acct: str | None) -> str:
    return f"a/c ending {acct[-4:]}" if acct else "no account"


def F(severity, code, message, action=None, vendor_ask=None):
    return dict(severity=severity, code=code, message=message, action=action, vendor_ask=vendor_ask)


# ------------------------------------------------------------------ normalisers
def normalise_invoice_number(s: str | None) -> str | None:
    """INV/2026/0042 and INV-2026-42 both become INV202642."""
    if not s:
        return None
    toks = re.findall(r"[A-Z]+|\d+", s.upper())
    return "".join(t.lstrip("0") or "0" if t.isdigit() else t for t in toks)


def normalise_name(s: str) -> str:
    s = (s or "").lower()
    s = re.sub(r"\bprivate\b", "pvt", s)
    s = re.sub(r"\blimited\b", "ltd", s)
    s = re.sub(r"[^a-z0-9 ]", " ", s)
    return re.sub(r"\s+", " ", s).strip()


MONTHS = {m: i for i, m in enumerate(["jan", "feb", "mar", "apr", "may", "jun", "jul", "aug", "sep", "oct", "nov", "dec"], 1)}


def resolve_date(raw: str | None, po_date: date | None, today: date):
    """Returns (date or None, kind, explanation). kind: clear | resolved | ambiguous | unreadable."""
    if not raw:
        return None, "unreadable", "No invoice date found"
    s = raw.strip()
    m = re.match(r"(\d{4})-(\d{2})-(\d{2})$", s)  # ISO 2026-11-21 is never ambiguous
    if m:
        try:
            return date(int(m.group(1)), int(m.group(2)), int(m.group(3))), "clear", ""
        except ValueError:
            return None, "unreadable", f"'{raw}' is not a valid date"
    m = re.match(r"(\d{1,2})[\-/. ]([A-Za-z]{3,9})[\-/. ,]*(\d{2,4})$", s)
    if m:
        mon = MONTHS.get(m.group(2)[:3].lower())
        y = int(m.group(3))
        y = y + 2000 if y < 100 else y
        try:
            return date(y, mon, int(m.group(1))), "clear", ""
        except (TypeError, ValueError):
            return None, "unreadable", f"'{raw}' is not a valid date"
    m = re.match(r"(\d{1,2})[\-/. ](\d{1,2})[\-/. ](\d{2,4})$", s)
    if not m:
        return None, "unreadable", f"Could not read the date '{raw}'"
    a, b, y = int(m.group(1)), int(m.group(2)), int(m.group(3))
    y = y + 2000 if y < 100 else y
    cands = []
    for d, mo, label in ((a, b, "day first"), (b, a, "month first")):
        try:
            cands.append((date(y, mo, d), label))
        except ValueError:
            pass
    cands = list(dict.fromkeys(cands))
    if len(cands) == 1 or a == b:
        return cands[0][0], "clear", ""
    lo = po_date or date(1900, 1, 1)
    fits = [(d, lbl) for d, lbl in cands if lo <= d <= today]
    if len(fits) == 1:
        other = [d for d, _ in cands if d != fits[0][0]][0]
        why = f"before the PO date of {fmt_date(po_date)}" if po_date and other < po_date else "in the future"
        return fits[0][0], "resolved", (f"'{raw}' read as {fmt_date(fits[0][0])}. The other reading, "
                                        f"{fmt_date(other)}, would be {why}.")
    # Both (or neither) readings fit: fall back to Indian day-first but flag it.
    return cands[0][0], "ambiguous", (f"'{raw}' could be {fmt_date(cands[0][0])} or {fmt_date(cands[1][0])} "
                                      f"and both are plausible")


# ------------------------------------------------------------------ event bus
class Bus:
    def __init__(self):
        self.events, self.done, self.cond = [], False, threading.Condition()

    def emit(self, ev: dict):
        with self.cond:
            self.events.append(ev)
            self.cond.notify_all()

    def finish(self):
        with self.cond:
            self.done = True
            self.cond.notify_all()


BUSES: dict[int, Bus] = {}


# ------------------------------------------------------------------ the run
class Run:
    def __init__(self, run_id: int, path: Path, filename: str):
        self.id, self.path, self.filename = run_id, path, filename
        self.bus = BUSES.setdefault(run_id, Bus())
        self.buyer = store.load_buyer()
        self.today = date.today()
        self.fields: dict = {}
        self.read: dict = {}
        self.vendor = None
        self.po = None
        self.po_inferred = False
        self.subtotal = self.total = self.tax_total = None
        self.inv_date = None
        self.inv_norm = None
        self.file_hash = None
        self.abort = False
        self.stage_results = []
        self.findings = []
        self.method = None

    # ---------------------------------------------------------------- stages
    def s_intake(self):
        data = self.path.read_bytes()
        self.file_hash = hashlib.sha256(data).hexdigest()
        store.update_run(self.id, file_hash=self.file_hash)
        det = [("File", self.filename), ("Size", f"{len(data) / 1024:.0f} KB"), ("Fingerprint", self.file_hash[:16])]
        if not data.startswith(b"%PDF"):
            self.abort = True
            return dict(summary="Not a PDF file", details=det, findings=[F(
                "reject", "not_pdf", "The file is not a PDF, so it cannot be processed.",
                "Ask the vendor for a PDF invoice.", "Please send your invoice as a PDF.")])
        return dict(summary=f"Received {self.filename} ({len(data) / 1024:.0f} KB) and fingerprinted it", details=det)

    def s_read(self):
        try:
            self.read = extract.read_pdf(self.path, self.buyer["gstin"])
        except RuntimeError as e:  # OCR engine missing: a set-up problem, not the vendor's fault
            self.abort = True
            return dict(summary="Scanned invoice, but OCR is not available on this server", tool="Tesseract OCR (missing)",
                        findings=[F("review", "ocr_missing", f"This is a scan and the OCR engine could not run ({e}).",
                                    "Install Tesseract or process this invoice manually.")])
        except Exception as e:  # noqa: BLE001
            self.abort = True
            return dict(summary="The PDF could not be opened", findings=[F(
                "reject", "unreadable", f"The PDF could not be opened ({type(e).__name__}).",
                "Ask the vendor to resend the invoice.", "The PDF you sent could not be opened. Please resend it.")])
        r = self.read
        n = len(r["text"].strip())
        det = [("Pages", r["pages"]), ("Method", "Text layer" if r["method"] == "text" else "OCR (no text layer)"),
               ("Characters read", n), ("Time", f"{r['ms']} ms")]
        if r["method"] == "ocr":
            det.append(("OCR passes", "2 (the first missed a key field)" if r.get("passes") == 2 else "1 (all key fields found)"))
        if r["method"] == "text":
            return dict(summary=f"Digital PDF: read the text layer directly ({n} characters)", details=det)
        tool = f"Tesseract OCR, {r.get('passes', 1)} pass{'es' if r.get('passes') == 2 else ''} (pytesseract + pypdfium2)"
        fs = []
        if n < 80:
            fs.append(F("review", "poor_scan", "The scan is too poor to read reliably.",
                        "Check the PDF by eye or request a clearer copy.",
                        "The copy we received is not legible. Please send the original PDF or a clearer scan."))
        return dict(summary=f"No text layer, so this is a scan. OCR read {n} characters in {r['ms'] / 1000:.1f} s",
                    details=det, findings=fs, tool=tool)

    def s_extract(self):
        fields, method, err = extract.extract_fields(self.read, self.buyer["gstin"])
        self.fields, self.method = fields, method
        conf = fields.get("confidence", {})
        fs = []
        if err:
            fs.append(F("note", "llm_fallback", f"The LLM call failed ({err}); the rules parser was used instead."))
        for n in fields.get("extraction_notes", []):
            fs.append(F("note", "extract_note", n))
        labels = {"invoice_number": "invoice number", "invoice_date": "invoice date", "total": "invoice total"}
        if not fields.get("invoice_number"):
            fs.append(F("review", "missing_invoice_number",
                        "No invoice number on the invoice, so it cannot be safely checked for duplicates.",
                        "Get the invoice number from the vendor before paying.",
                        "Please share the invoice number; it is missing from the document."))
        if not fields.get("invoice_date"):
            fs.append(F("review", "missing_date", "No invoice date found.", "Confirm the invoice date.",
                        "Please share the invoice date; it is missing from the document."))
        if fields.get("total") is None and fields.get("subtotal") is None:
            fs.append(F("review", "missing_total", "No invoice total found.", "Read the amount from the PDF.",
                        "Please confirm the total amount due; it is not clear on the invoice."))
        if not fields.get("vendor_gstin") and not fields.get("vendor_name"):
            fs.append(F("review", "missing_vendor", "Could not identify who sent the invoice.",
                        "Identify the vendor from the PDF."))
        for k, lbl in labels.items():
            c = conf.get(k)
            if fields.get(k) is not None and c is not None and c < config.MIN_CONFIDENCE:
                fs.append(F("review", "low_confidence", f"The {lbl} was read with only {c:.0%} confidence.",
                            f"Check the {lbl} against the PDF."))
        f = fields
        tax = sum((t.get("amount") or 0) for t in f.get("taxes", []))
        det = [("Extracted by", method),
               ("Vendor", f.get("vendor_name", "not found")),
               ("Vendor GSTIN", f.get("vendor_gstin", "not found")),
               ("Invoice no.", f.get("invoice_number", "not found")),
               ("Invoice date", f.get("invoice_date", "not found")),
               ("PO reference", f.get("po_number", "not on invoice")),
               ("Line items", len(f.get("line_items", []))),
               ("Subtotal", inr(f["subtotal"]) if f.get("subtotal") is not None else "not shown"),
               ("Tax", inr(tax) if f.get("taxes") else ("included in amount" if f.get("tax_inclusive_rate") else "not shown")),
               ("Total", inr(f.get("total")))]
        llm = fields.get("_llm")
        if llm:
            det += [("Model latency", f"{llm['latency_ms']} ms"),
                    ("Tokens in / out", f"{llm.get('input_tokens')} / {llm.get('output_tokens')}"),
                    ("Page images sent", llm["images_sent"])]
        self.bus.emit(dict(type="fields", fields=fields, method=method))
        found = sum(1 for k in ("vendor_gstin", "invoice_number", "invoice_date", "po_number", "total", "subtotal",
                                "bank_account") if f.get(k) is not None)
        tool = (f"{method} via API, JSON output" if llm else "Rules parser (Python regex)")
        return dict(summary=f"{method}: {found} key fields found", details=det, findings=fs, tool=tool)

    def s_validate(self):
        f, fs, det = self.fields, [], []
        self.inv_norm = normalise_invoice_number(f.get("invoice_number"))
        if self.inv_norm:
            det.append(("Invoice no. normalised", f"{f.get('invoice_number')} → {self.inv_norm}"))
        # date, using the quoted PO's date (if any) to settle day/month ambiguity
        po_peek = store.load_pos().get((f.get("po_number") or "").strip().upper())
        po_date = date.fromisoformat(po_peek["po_date"]) if po_peek else None
        d, kind, why = resolve_date(f.get("invoice_date"), po_date, self.today)
        self.inv_date = d
        det.append(("Invoice date", fmt_date(d) if d else "unreadable"))
        if kind == "resolved":
            fs.append(F("note", "date_resolved", why))
        elif kind == "ambiguous":
            fs.append(F("review", "date_ambiguous", why + ".", "Confirm the invoice date with the vendor."))
        elif kind == "unreadable" and f.get("invoice_date"):
            fs.append(F("review", "date_unreadable", why + ".", "Read the date from the PDF."))
        if d and d > self.today:
            fs.append(F("review", "future_date", f"The invoice is dated {fmt_date(d)}, which is in the future.",
                        "Confirm the date with the vendor.", "The invoice date appears to be in the future. Please check it."))

        sub, total = f.get("subtotal"), f.get("total")
        taxes = f.get("taxes", [])
        tax = round(sum((t.get("amount") or 0) for t in taxes), 2)
        rate_incl = f.get("tax_inclusive_rate")
        if sub is None and rate_incl and total:
            sub = round(total / (1 + rate_incl / 100), 2)
            tax = round(total - sub, 2)
            fs.append(F("note", "tax_backed_out",
                        f"Amount is tax-inclusive: {inr(total)} includes {inr(tax)} GST at {pct(rate_incl)}, "
                        f"so the pre-tax value is {inr(sub)}."))
        elif sub is None and total is not None and taxes:
            sub = round(total - tax, 2)
            fs.append(F("note", "subtotal_derived", f"No subtotal printed; derived {inr(sub)} from total minus tax."))
        elif sub is None and total is not None:
            sub = total
            fs.append(F("note", "no_tax_shown", "No tax shown; the full amount is treated as the pre-tax value."))
        if total is None and sub is not None:
            total = round(sub + tax, 2)
            fs.append(F("note", "total_derived", f"No total printed; computed {inr(total)}."))
        self.subtotal, self.total, self.tax_total = sub, total, tax

        items = f.get("line_items", [])
        if items and sub is not None:
            s = round(sum(i.get("amount") or 0 for i in items), 2)
            # On a tax-inclusive invoice the line amounts include GST, so they add up to the total, not the pre-tax value
            incl_ok = bool(rate_incl) and total is not None and abs(s - total) <= config.ROUNDING
            if incl_ok:
                det.append(("Line items", f"{len(items)} line(s) add up to {inr(s)}, GST included"))
            elif abs(s - sub) > config.ROUNDING:
                fs.append(F("review", "lines_mismatch",
                            f"Line items add up to {inr(s)} but the subtotal says {inr(sub)} (gap {inr(abs(s - sub))}).",
                            "Find which figure is wrong before paying.",
                            f"The line items on the invoice add up to {inr(s)}, not {inr(sub)}. Please send a corrected invoice."))
            else:
                det.append(("Line items", f"{len(items)} lines add up to {inr(s)}"))
        for t in taxes:
            if sub and t.get("rate") and t.get("amount") is not None:
                exp = round(sub * t["rate"] / 100, 2)
                if abs(exp - t["amount"]) > config.ROUNDING:
                    fs.append(F("review", "tax_maths", f"{t['type']} at {pct(t['rate'])} of {inr(sub)} should be "
                                f"{inr(exp)}, but the invoice shows {inr(t['amount'])}.", "Check the tax calculation.",
                                f"{t['type']} on the invoice is miscalculated ({inr(t['amount'])} instead of {inr(exp)})."))
        if sub is not None and total is not None and taxes:
            if abs(sub + tax - total) > config.ROUNDING:
                fs.append(F("review", "total_mismatch",
                            f"Subtotal {inr(sub)} plus tax {inr(tax)} is {inr(sub + tax)}, but the total says {inr(total)}.",
                            "Find which figure is wrong before paying.",
                            "The invoice total does not equal the subtotal plus tax. Please send a corrected invoice."))
        det += [("Pre-tax value", inr(sub)), ("Tax", inr(tax)), ("Total", inr(total))]
        bad = [x for x in fs if x["severity"] == "review"]
        summary = (f"Maths checks out: {inr(sub)} + {inr(tax)} tax = {inr(total)}" if not bad and sub is not None
                   else f"{len(bad)} problem(s) found in the figures or dates" if bad else "Figures checked")
        return dict(summary=summary, details=det, findings=fs)

    def s_vendor(self):
        f, fs, det = self.fields, [], []
        vendors = store.load_vendors()
        g = (f.get("vendor_gstin") or "").upper()
        match, how = None, None
        if g:
            exact = [v for v in vendors.values() if v["gstin"] == g]
            if exact:
                match, how = exact[0], "GSTIN"
            elif not gst.validate(g)[0]:
                near = [v for v in vendors.values() if extract.ocr_close(g, v["gstin"])]
                if len(near) == 1:
                    match, how = near[0], "GSTIN, corrected for an OCR misread"
                    fs.append(F("note", "gstin_ocr_fixed",
                                f"GSTIN read as {g} fails the checksum; it differs from {near[0]['gstin']} in the "
                                f"vendor master only by a typical OCR confusion, so it was corrected."))
                    f["vendor_gstin"] = g = near[0]["gstin"]
        if not match and f.get("vendor_name"):
            n = normalise_name(f["vendor_name"])
            best, score = None, 0
            for v in vendors.values():
                for cand in [v["legal_name"], *v["aliases"]]:
                    s = fuzz.token_sort_ratio(n, normalise_name(cand))
                    if s > score:
                        best, score = v, s
            if best and score >= 88:
                match, how = best, f"name ({score:.0f}% similar)"
                if g and gst.validate(g)[0]:
                    fs.append(F("review", "gstin_mismatch",
                                f"The name matches {best['legal_name']}, but the GSTIN on the invoice ({g}) is not "
                                f"the one on file ({best['gstin']}).",
                                "Check whether this is a second registration of the same vendor or a different entity.",
                                f"The GSTIN on your invoice ({g}) does not match the one we have on file. Please confirm it."))
                elif not g:
                    fs.append(F("review", "no_gstin", "Matched on the vendor name only; the invoice shows no GSTIN.",
                                "Confirm the vendor identity.", "Please reissue the invoice with your GSTIN on it."))
        if not match:
            who = f.get("vendor_name") or "The sender"
            return dict(summary=f"{who} is not an approved vendor", details=[("Vendor on invoice", who), ("GSTIN", g or "none")],
                        findings=[F("reject", "unknown_vendor",
                                    f"{who} (GSTIN {g or 'not shown'}) is not in the vendor master.",
                                    "If this is a new supplier, send it through vendor onboarding first. Do not pay from this invoice.",
                                    "We could not find you in our approved vendor list. Please complete vendor registration "
                                    "with our procurement team; we will process the invoice after that.")])
        self.vendor = match
        if match["status"] != "active":
            fs.append(F("reject", "vendor_blocked", f"{match['legal_name']} is marked '{match['status']}' in the vendor master.",
                        "Do not pay. Check with procurement why the vendor is blocked."))
        det += [("Matched vendor", f"{match['vendor_id']} · {match['legal_name']}"), ("Matched on", how)]
        if f.get("vendor_name") and normalise_name(f["vendor_name"]) != normalise_name(match["legal_name"]) and how == "GSTIN":
            fs.append(F("note", "name_variant",
                        f"Name on invoice '{f['vendor_name']}' differs from the master '{match['legal_name']}'; matched on GSTIN."))
        # bank details: the vendor master is the only account we pay
        acct, ifsc = f.get("bank_account"), (f.get("ifsc") or "").upper()
        if acct or ifsc:
            same = (not acct or acct == match["account_number"]) and (not ifsc or ifsc == match["ifsc"])
            if same:
                det.append(("Bank details", f"Match the master ({match['bank_name']}, {mask(match['account_number'])})"))
            else:
                notice = " The invoice says the bank details were updated." if f.get("bank_change_notice") else ""
                fs.append(F("review", "bank_mismatch",
                            f"Bank details on the invoice ({f.get('bank_name') or 'bank'}, {mask(acct)}, IFSC {ifsc or '?'}) "
                            f"differ from the vendor master ({match['bank_name']}, {mask(match['account_number'])}, "
                            f"IFSC {match['ifsc']}).{notice} Payment is blocked.",
                            "Confirm the change by phone with the vendor contact on file, not through the email that "
                            "sent this invoice. Update the master only after that call.",
                            "Your invoice lists new bank details. For your security, we will confirm this change by phone "
                            "with your registered contact before releasing any payment."))
                det.append(("Bank details", "DIFFERENT from the master"))
        else:
            fs.append(F("note", "no_bank", "No bank details on the invoice; payment would go to the account on file."))
        summary = f"Matched {match['legal_name']} on {how}"
        if any(x["code"] == "bank_mismatch" for x in fs):
            summary += ", but the bank details differ from the master"
        return dict(summary=summary, details=det, findings=fs)

    def s_po(self):
        if not self.vendor:
            return dict(summary="Skipped: no approved vendor to match POs against", skip=True)
        f, fs = self.fields, []
        pos, billed = store.load_pos(), store.po_billed()
        v = self.vendor
        ref = (f.get("po_number") or "").replace(" ", "").upper() or None
        po = pos.get(ref) if ref else None
        sub = self.subtotal or 0

        def tol(p):
            return min(config.TOLERANCE_PCT / 100 * p["po_amount"], config.TOLERANCE_ABS)

        def remaining(p):
            return round(p["po_amount"] - billed.get(p["po_number"], 0), 2)

        if po and po["vendor_id"] != v["vendor_id"]:
            other = store.load_vendors().get(po["vendor_id"], {}).get("legal_name", po["vendor_id"])
            return dict(summary=f"{ref} belongs to another vendor", details=[("PO", ref), ("PO vendor", other)],
                        findings=[F("reject", "po_other_vendor", f"{ref} belongs to {other}, not {v['legal_name']}.",
                                    "Do not pay. Ask the vendor which PO this invoice is for.",
                                    f"{ref} is not a purchase order issued to you. Please check the PO number.")])
        if po and po["status"] != "open":
            return dict(summary=f"{ref} is {po['status']}", details=[("PO", ref)],
                        findings=[F("reject", "po_closed", f"{ref} is {po['status']} and cannot be billed against.",
                                    "Do not pay. Check with the buyer whether a new PO is needed.",
                                    f"{ref} is closed. Please contact our buyer for a valid PO.")])
        if not po:
            open_pos = [p for p in pos.values() if p["vendor_id"] == v["vendor_id"] and p["status"] == "open"]
            cands = [p for p in open_pos if abs(sub - remaining(p)) <= max(tol(p), config.ROUNDING)]
            lead = f"PO {ref} is not in the PO register." if ref else "No PO number on the invoice."
            if len(cands) == 1:
                po, self.po_inferred = cands[0], True
                fs.append(F("review", "po_inferred",
                            f"{lead} Only one open PO for this vendor matches the amount: {po['po_number']} "
                            f"({inr(remaining(po))} left, '{po['description']}').",
                            f"Confirm {po['po_number']} is the right PO, then approve.",
                            "Please quote our PO number on future invoices."))
            else:
                listing = ", ".join(f"{p['po_number']} ({inr(remaining(p))} left)" for p in open_pos) or "none"
                return dict(summary="No PO could be matched", details=[("Open POs for vendor", listing)],
                            findings=[F("review", "po_missing",
                                        f"{lead} No single open PO matches {inr(sub)}. Open POs: {listing}.",
                                        "Ask the requester which PO this invoice belongs to.",
                                        "Please share the PO number this invoice is billed against.")])
        self.po = po
        rem = remaining(po)
        variance = round(sub - rem, 2)
        t = tol(po)
        prior = [r for r in store.list_runs() if r.get("po_number") == po["po_number"] and r.get("billed")]
        det = [("PO", po["po_number"] + (" (inferred)" if self.po_inferred else "")), ("PO value", inr(po["po_amount"])),
               ("Billed before", inr(billed.get(po["po_number"], 0))), ("Remaining", inr(rem)),
               ("This invoice (pre-tax)", inr(sub)), ("Tolerance", inr(t))]
        verb = "Inferred" if self.po_inferred else "Matched"
        if variance <= config.ROUNDING:
            left = rem - sub
            summary = (f"{verb} {po['po_number']}: {inr(sub)} against {inr(rem)} left"
                       + (f", {inr(left)} stays open" if left > config.ROUNDING else ", PO fully billed"))
        elif variance <= t:
            summary = f"{verb} {po['po_number']}: {inr(variance)} over, inside tolerance"
            fs.append(F("note", "within_tolerance",
                        f"{inr(variance)} over the PO balance ({pct(variance / rem * 100)}), inside the "
                        f"tolerance of {inr(t)}."))
        else:
            hist = ""
            if prior:
                hist = (f" {po['po_number']} was already billed {inr(billed.get(po['po_number'], 0))} on "
                        + ", ".join((r["invoice_number"] or f"run #{r['id']}") for r in prior) + ".")
            summary = f"{inr(variance)} over the remaining balance of {po['po_number']}"
            over_txt = (f"Invoice exceeds the remaining PO balance by {inr(variance)} "
                        f"({pct(variance / rem * 100)} over the {inr(rem)} left).") if rem > config.ROUNDING else \
                       (f"{po['po_number']} is already fully billed, so nothing is left for this {inr(sub)}.")
            fs.append(F("review", "over_po", over_txt + hist,
                        f"Ask the buyer who raised {po['po_number']} whether the extra {inr(variance)} was agreed. "
                        "Approve only with a PO amendment.",
                        (f"The invoice exceeds the open balance on {po['po_number']} by {inr(variance)}. Please send a "
                         f"revised invoice for {inr(rem)} or share the approved PO amendment.") if rem > config.ROUNDING else
                        (f"{po['po_number']} has already been fully billed, so this invoice cannot be paid against it. "
                         "Please share the approved PO amendment or the correct PO number.")))
        po_date = date.fromisoformat(po["po_date"])
        if self.inv_date and self.inv_date < po_date:
            fs.append(F("review", "before_po", f"Invoice dated {fmt_date(self.inv_date)}, before {po['po_number']} "
                        f"was raised on {fmt_date(po_date)}.", "Check whether work started before the PO was issued."))
        if prior:
            det.append(("Earlier invoices", ", ".join((r["invoice_number"] or f"run #{r['id']}") for r in prior)))
        return dict(summary=summary, details=det, findings=fs)

    def s_duplicates(self):
        priors = store.prior_runs(self.id)
        key_v = self.vendor["vendor_id"] if self.vendor else None
        g = self.fields.get("vendor_gstin")
        fs = []

        def same_vendor(r):
            return (key_v and r.get("vendor_id") == key_v) or (g and r.get("vendor_gstin") == g)

        for r in priors:
            if r.get("file_hash") == self.file_hash:
                return dict(summary=f"Same file as run #{r['id']}", details=[("Original run", f"#{r['id']}")], findings=[F(
                    "reject", "dup_file", f"This exact file was already processed in run #{r['id']} ({r['decision']}).",
                    "Do not pay twice. No action needed beyond filing.",
                    "We already received this invoice and it is being processed.")])
        for r in priors:
            if self.inv_norm and same_vendor(r) and r.get("invoice_number_norm") == self.inv_norm:
                differs = r["invoice_number"] != self.fields.get("invoice_number")
                extra = (f" The number is written differently ('{self.fields.get('invoice_number')}' vs "
                         f"'{r['invoice_number']}') and the file is different, but it is the same invoice.") if differs else ""
                return dict(summary=f"Duplicate of {r['invoice_number']} (run #{r['id']})",
                            details=[("Original", f"{r['invoice_number']} · run #{r['id']} · {r['decision']}"),
                                     ("Matched on", f"vendor + normalised number {self.inv_norm}")],
                            findings=[F("reject", "dup_number",
                                        f"Duplicate of invoice {r['invoice_number']}, already processed in run #{r['id']} "
                                        f"on {r['created_at'][:10]} ({r['decision']}).{extra}",
                                        f"Do not pay. The original is run #{r['id']}.",
                                        f"This invoice was already received as {r['invoice_number']} and is being "
                                        "processed. No action is needed.")])
        for r in priors:
            if not (same_vendor(r) and self.total is not None and r.get("total") is not None
                    and abs(r["total"] - self.total) <= config.ROUNDING):
                continue
            ref = r.get("invoice_number") or f"run #{r['id']}"
            if r.get("invoice_date") and self.inv_date:
                gap = abs((date.fromisoformat(r["invoice_date"]) - self.inv_date).days)
                if gap <= config.NEAR_DUP_DAYS:
                    fs.append(F("review", "near_dup",
                                f"Same vendor and same amount ({inr(self.total)}) as {ref} (run #{r['id']}), "
                                f"dated {gap} day(s) apart, under a different invoice number.",
                                "Check whether these are two genuine invoices or the same one renumbered."))
            else:  # a date is missing, so nothing can tell the two apart: flag rather than assume
                fs.append(F("review", "near_dup_undated",
                            f"Same vendor and same amount ({inr(self.total)}) as {ref} (run #{r['id']}), and one of "
                            "them has no date, so they cannot be told apart.",
                            "Check whether this is the same invoice sent again."))
        det = [("Checked against", f"{len(priors)} invoice(s)"),
               ("Layers", "file fingerprint, vendor + number, vendor + amount + date")]
        if not self.inv_norm:
            det.append(("Skipped", "vendor + number check (no invoice number on the invoice)"))
        if not self.inv_date:
            det.append(("Widened", "vendor + amount matched without a date window (no invoice date)"))
        summary = ("Possible duplicate found" if fs
                   else f"No match among {len(priors)} invoice(s); number check skipped (no number)" if not self.inv_norm
                   else f"No match among {len(priors)} invoice(s) in the ledger")
        return dict(summary=summary, details=det, findings=fs)

    def s_tax(self):
        f, fs, det = self.fields, [], []
        ours = self.buyer["gstin"]
        g = self.vendor["gstin"] if self.vendor else f.get("vendor_gstin")
        if f.get("vendor_gstin") and not self.vendor:
            ok, why = gst.validate(f["vendor_gstin"])
            det.append(("Vendor GSTIN", "valid" if ok else why))
        vs, bs = gst.state_of(g), gst.state_of(ours)
        intra = vs == bs
        det.append(("Supply", f"{gst.state_name(vs)} to {gst.state_name(bs)} ({'intra' if intra else 'inter'}-state)"))
        det.append(("Expected tax", "CGST + SGST" if intra else "IGST"))
        bg = f.get("buyer_gstin")
        if bg and bg != ours and not extract.ocr_close(bg, ours):
            fs.append(F("review", "wrong_buyer_gstin", f"The invoice is billed to GSTIN {bg}, not ours ({ours}).",
                        "Input tax credit cannot be claimed; ask for a corrected invoice.",
                        f"Please reissue the invoice to our GSTIN {ours}."))
        taxes = f.get("taxes", [])
        types = {t["type"] for t in taxes}
        po_rate = self.po["gst_rate"] if self.po else None
        if taxes:
            det.append(("Charged", " + ".join(f"{t['type']} {pct(t['rate'])}" for t in taxes)))
            if intra and "IGST" in types:
                fs.append(F("review", "wrong_tax_type",
                            f"IGST charged, but the vendor and Northwind are both in {gst.state_name(vs)}, so this supply "
                            "attracts CGST + SGST. Credit for wrongly charged IGST is at risk.",
                            "Do not pay until the vendor reissues the invoice with CGST + SGST.",
                            f"Please reissue the invoice with CGST {pct((po_rate or 18) / 2)} + SGST {pct((po_rate or 18) / 2)} "
                            f"instead of IGST, as this is an intra-state supply."))
            if not intra and types & {"CGST", "SGST"}:
                fs.append(F("review", "wrong_tax_type",
                            f"CGST/SGST charged on an inter-state supply ({gst.state_name(vs)} to {gst.state_name(bs)}); "
                            "it should be IGST.", "Do not pay until the vendor reissues the invoice with IGST.",
                            "Please reissue the invoice with IGST, as this is an inter-state supply."))
            c = [t for t in taxes if t["type"] == "CGST"]
            s = [t for t in taxes if t["type"] == "SGST"]
            if c and s and abs((c[0]["amount"] or 0) - (s[0]["amount"] or 0)) > config.ROUNDING:
                fs.append(F("review", "cgst_sgst_unequal", "CGST and SGST amounts should be equal but are not.",
                            "Check the tax lines.", "CGST and SGST on the invoice should be equal. Please correct it."))
            if self.subtotal and po_rate is not None:
                eff = round((self.tax_total or 0) / self.subtotal * 100, 2)
                det.append(("Effective rate", f"{pct(eff)} (PO says {pct(po_rate)})"))
                if abs(eff - po_rate) > 0.1:
                    fs.append(F("review", "rate_mismatch", f"GST charged at {pct(eff)}, but the PO rate is {pct(po_rate)}.",
                                "Check the HSN/SAC code and rate with the buyer.",
                                f"The GST rate on the invoice ({pct(eff)}) differs from the agreed {pct(po_rate)}. Please confirm."))
        elif f.get("tax_inclusive_rate"):
            gaps = "has no CGST/SGST breakup" + (" and does not show our GSTIN" if not bg else "")
            fs.append(F("review", "not_tax_invoice",
                        f"GST is only mentioned as included in the price: the invoice {gaps}. "
                        "Input tax credit cannot be claimed on this document.",
                        "Request a proper tax invoice before paying, or pay and forgo the credit only with finance approval.",
                        f"Please send a tax invoice showing the CGST and SGST amounts separately and our GSTIN {ours}."))
        else:
            fs.append(F("review", "no_tax", "No GST shown on the invoice.", "Check whether the vendor is GST-registered.",
                        "Please confirm whether GST applies and, if so, reissue the invoice with the tax shown."))
        bad = [x for x in fs if x["severity"] == "review"]
        if bad:
            summary = bad[0]["message"].split(".")[0]
        else:
            summary = f"{'CGST + SGST' if intra else 'IGST'} charged correctly for a{'n intra' if intra else 'n inter'}-state supply"
        return dict(summary=summary, details=det, findings=fs)

    def s_decide(self):
        fs = sorted(self.findings, key=lambda x: (SEVERITY_ORDER[x["severity"]], not x["code"].startswith(("dup_", "near_dup"))))
        sev = {x["severity"] for x in fs}
        decision = "reject" if "reject" in sev else "review" if "review" in sev else "approve"
        f, v = self.fields, self.vendor
        blocking = [x for x in fs if x["severity"] == decision] if decision != "approve" else []
        if decision == "approve":
            headline = "All checks passed"
            notes = [x for x in fs if x["severity"] == "note"]
            next_action = (f"Ready for payment: {inr(self.total)} to {v['legal_name']} ({v['bank_name']}, "
                           f"{mask(v['account_number'])}) against {self.po['po_number']}.")
            if notes:
                headline = "Approved with notes"
        else:
            headline = blocking[0]["message"]
            acts = list(dict.fromkeys(x["action"] for x in blocking if x.get("action")))
            next_action = " ".join(f"{i}. {a}" for i, a in enumerate(acts, 1)) if len(acts) > 1 else (acts[0] if acts else "")
        asks = list(dict.fromkeys(x["vendor_ask"] for x in blocking if x.get("vendor_ask")))
        vendor_note = None
        dup = next((x for x in blocking if x["code"].startswith("dup_")), None)
        if dup:
            name = (v or {}).get("legal_name") or f.get("vendor_name") or "Sir/Madam"
            inv = f.get("invoice_number") or "your invoice"
            vendor_note = (f"Subject: Invoice {inv}: already received\n\nHello {name},\n\n{dup['vendor_ask']} "
                           f"This copy will not be paid separately.\n\nRegards,\nAccounts Payable\n{self.buyer['name']}")
        elif asks:
            name = (v or {}).get("legal_name") or f.get("vendor_name") or "Sir/Madam"
            inv = f.get("invoice_number")
            lines = "\n".join(f"{i}. {a}" for i, a in enumerate(asks, 1)) if len(asks) > 1 else asks[0]
            subject = f"Invoice {inv}" if inv else "Your invoice"
            thanks = (f"Thank you for invoice {inv}" if inv else "Thank you for your invoice") + \
                (f" dated {fmt_date(self.inv_date)}" if self.inv_date else "") + \
                (f" for {inr(self.total)}" if self.total is not None else "")
            vendor_note = (f"Subject: {subject}: action needed\n\nHello {name},\n\n{thanks}. "
                           f"Before we can process it:\n\n{lines}\n\nRegards,\nAccounts Payable\n{self.buyer['name']}")
        billed = 1 if decision == "approve" and self.po else 0  # billed runs make up the PO balance
        self.decision = dict(decision=decision, headline=headline, next_action=next_action, vendor_note=vendor_note,
                             reasons=fs)
        label = {"approve": "Approve", "review": "Needs review", "reject": "Reject"}[decision]
        act = ("PO balance updated, invoice added to the ledger" if billed else
               "Sent to the review queue" if decision == "review" else "Logged, vendor note drafted" if vendor_note else "Logged")
        store.update_run(self.id, billed=billed, po_number=(self.po or {}).get("po_number"), subtotal=self.subtotal)
        return dict(summary=f"{label}. {act}.", details=[("Decision", label), ("Reject issues", sum(1 for x in fs if x['severity'] == 'reject')),
                                                         ("Review issues", sum(1 for x in fs if x['severity'] == 'review')),
                                                         ("Notes", sum(1 for x in fs if x['severity'] == 'note'))])

    # ---------------------------------------------------------------- runner
    def execute(self):
        self._locked = False
        try:
            self._execute()
        finally:
            if self._locked:
                self._locked = False
                LEDGER_LOCK.release()

    def _execute(self):
        t_start = time.time()
        fns = {"intake": self.s_intake, "read": self.s_read, "extract": self.s_extract, "validate": self.s_validate,
               "vendor": self.s_vendor, "po": self.s_po, "duplicates": self.s_duplicates, "tax": self.s_tax,
               "decide": self.s_decide}
        for num, key, name in STAGES:
            self.bus.emit(dict(type="stage_start", stage=num, key=key, name=name))
            if key == "po" and not self._locked:
                LEDGER_LOCK.acquire()  # wait for any other run to finish its ledger checks and writes
                self._locked = True
            t0 = time.time()
            if self.abort and key != "decide":
                res = dict(summary="Skipped", skip=True)
            else:
                try:
                    res = fns[key]()
                except Exception as e:  # noqa: BLE001 - a stage crash must never approve an invoice
                    res = dict(summary=f"Stage error: {type(e).__name__}", findings=[F(
                        "review", "stage_error", f"The {name} stage failed ({type(e).__name__}: {str(e)[:120]}).",
                        "Process this invoice manually.")])
            ms = int((time.time() - t0) * 1000)
            fs = res.get("findings", [])
            for x in fs:
                x["stage"] = num
            self.findings += fs
            sev = {x["severity"] for x in fs}
            status = ("skip" if res.get("skip") else "fail" if "reject" in sev else "warn" if "review" in sev
                      else "pass")
            if key == "decide":
                status = {"approve": "pass", "review": "warn", "reject": "fail"}[self.decision["decision"]]
            result = dict(stage=num, key=key, name=name, status=status, summary=res.get("summary", ""),
                          tool=res.get("tool") or STAGE_TOOLS[key],
                          details=[dict(label=a, value=str(b)) for a, b in res.get("details", [])],
                          findings=fs, ms=ms)
            self.stage_results.append(result)
            wait = config.STAGE_DELAY_MS / 1000 - (time.time() - t0)
            if wait > 0:
                time.sleep(wait)
            self.bus.emit(dict(type="stage_end", **result))
        d = self.decision
        # real processing time, excluding the display pacing
        total_ms = sum(r["ms"] for r in self.stage_results)
        f = self.fields
        store.update_run(
            self.id, status="done", decision=d["decision"], headline=d["headline"], next_action=d["next_action"],
            vendor_note=d["vendor_note"], findings=d["reasons"], stages=self.stage_results, fields=f,
            vendor_id=(self.vendor or {}).get("vendor_id"),
            vendor_name=(self.vendor or {}).get("legal_name") or f.get("vendor_name"),
            vendor_gstin=f.get("vendor_gstin"), invoice_number=f.get("invoice_number"),
            invoice_number_norm=self.inv_norm, invoice_date=self.inv_date.isoformat() if self.inv_date else None,
            subtotal=self.subtotal, total=self.total, po_number=(self.po or {}).get("po_number"),
            po_inferred=int(self.po_inferred), extraction_method=self.method, duration_ms=total_ms)
        if self._locked:  # the run is now in the ledger, so the next one can check against it
            self._locked = False
            LEDGER_LOCK.release()
        self.bus.emit(dict(type="decision", run_id=self.id, duration_ms=total_ms, **d))
        self.bus.finish()
        if self.path.parent == config.TMP_DIR:
            self.path.unlink(missing_ok=True)  # the original stays in MongoDB GridFS


def start(run_id: int, data: bytes, filename: str):
    config.TMP_DIR.mkdir(parents=True, exist_ok=True)
    path = config.TMP_DIR / f"run_{run_id}.pdf"
    path.write_bytes(data)
    run = Run(run_id, path, filename)
    threading.Thread(target=run.execute, daemon=True).start()
    return run


def override(run_id: int, action: str, reason: str):
    with LEDGER_LOCK:
        return _override(run_id, action, reason)


def _override(run_id: int, action: str, reason: str):
    r = store.get_run(run_id)
    if not r or r["decision"] != "review":
        raise ValueError("Only invoices in review can be overridden")
    billed = r["billed"]
    if action == "approve" and r.get("po_number"):
        billed = 1      # now counts towards the PO balance
    elif action == "reject":
        billed = 0
    store.update_run(run_id, decision="approve" if action == "approve" else "reject", billed=billed,
                     override=dict(action=action, reason=reason, at=datetime.now(timezone.utc).isoformat(timespec="seconds"),
                                   previous="review"))
    return store.get_run(run_id)
