"""Stage 2 and 3: reading the PDF and turning its text into structured invoice fields.

Reading:   pdfplumber for digital PDFs; Tesseract OCR for scans (second pass only when needed).
Extracting (both return the same field shape):
  * Claude (Anthropic API, optional): handles any layout and scores its confidence per field.
  * Rules parser: label-based regular expressions. Used when no API key is set or the API fails,
    so the process always runs.
"""
import base64
import io
import json
import os
import re
import time

import httpx
import pdfplumber
import pypdfium2 as pdfium
from PIL import ImageFilter, ImageOps

from . import config, gst

# ------------------------------------------------------------------ reading

# Tesseract starts several threads per page by default. On a small cloud CPU share they fight each other
# and OCR becomes 10x slower, so one thread per call is faster there (and no slower on a laptop).
os.environ.setdefault("OMP_THREAD_LIMIT", "1")


def _needs_second_pass(text: str, buyer_gstin: str | None) -> bool:
    """A second OCR pass is only worth its time if the first one missed a field the decision depends on."""
    f = parse_rules(text, "", buyer_gstin or "", True)
    gstin_ok = bool(f.get("vendor_gstin")) and gst.validate(f["vendor_gstin"])[0]
    return not (gstin_ok and f.get("total") and f.get("invoice_number"))


def read_pdf(path, buyer_gstin: str | None = None) -> dict:
    """Returns text, method ('text' or 'ocr'), pages, OCR passes used and timing."""
    t0 = time.time()
    with pdfplumber.open(path) as pdf:
        pages = len(pdf.pages)
        text = "\n".join((p.extract_text() or "") for p in pdf.pages)
    if len(text.strip()) >= 40:
        return dict(text=text, method="text", pages=pages, ms=int((time.time() - t0) * 1000), alt_text="")
    # No usable text layer: a scan. Pass 1 reads the page as it is; pass 2 (a cleaned, high-contrast copy)
    # only runs when pass 1 missed the vendor GSTIN, the total or the invoice number.
    import pytesseract
    if config.TESSERACT_CMD:
        pytesseract.pytesseract.tesseract_cmd = config.TESSERACT_CMD
    try:
        pytesseract.get_tesseract_version()
    except Exception as e:  # noqa: BLE001
        raise RuntimeError("Tesseract OCR is not installed or not on PATH (set TESSERACT_CMD)") from e
    doc = pdfium.PdfDocument(str(path))
    images = [doc[i].render(scale=config.OCR_DPI / 72).to_pil().convert("L") for i in range(len(doc))]
    text = "\n".join(pytesseract.image_to_string(img, config="--psm 4") for img in images)
    alt, passes = "", 1
    if _needs_second_pass(text, buyer_gstin):
        clean = [ImageOps.autocontrast(img).filter(ImageFilter.MedianFilter(3)).point(lambda v: 255 if v > 150 else 0)
                 for img in images]
        alt, passes = "\n".join(pytesseract.image_to_string(c, config="--psm 4") for c in clean), 2
    return dict(text=text, alt_text=alt, method="ocr", pages=pages, passes=passes,
                ms=int((time.time() - t0) * 1000), images=images)


# ------------------------------------------------------------------ helpers

MONEY = r"(\d{1,3}(?:,\d{2,3})+(?:\.\d{1,2})?|\d+(?:\.\d{1,2})?)"


def money(s) -> float | None:
    if s is None:
        return None
    try:
        return round(float(str(s).replace(",", "").replace("/-", "").strip()), 2)
    except ValueError:
        return None


def _first(pattern, text, flags=re.I, group=1):
    m = re.search(pattern, text, flags)
    return m.group(group).strip() if m else None


def _gstin_tokens(text: str) -> list[str]:
    out = []
    for line in text.splitlines():
        if "GST" not in line.upper():
            continue
        for tok in re.findall(r"\b([0-9]{2}[A-Z0-9]{13})\b", line.upper()):
            out.append(tok)
    return out


OCR_CONFUSIONS = {"0": "OQD", "O": "0Q", "Q": "O0", "D": "0", "1": "IL", "I": "1", "L": "1",
                  "2": "Z", "Z": "2", "5": "S", "S": "5", "8": "B", "B": "8", "6": "G", "G": "6"}


def ocr_close(a: str, b: str, max_diff: int = 2) -> bool:
    """True if a and b differ only by up to max_diff typical OCR confusions."""
    if len(a) != len(b):
        return False
    diffs = [(x, y) for x, y in zip(a, b) if x != y]
    return len(diffs) <= max_diff and all(y in OCR_CONFUSIONS.get(x, "") for x, y in diffs)


# ------------------------------------------------------------------ rules parser

LINE_ITEM = re.compile(
    r"^(?:\d{1,2}\s+)?(?P<desc>[A-Za-z].*?)\s+(?:(?P<hsn>\d{4,8})\s+)?(?P<qty>\d+(?:\.\d+)?)\s+"
    r"(?P<rate>" + MONEY + r")\s+(?P<amt>" + MONEY + r")$")


# Lines printed on every GST invoice that are never the vendor's name
BOILERPLATE = re.compile(r"^(tax\s+invoice|invoice|bill\s+of\s+supply|original|duplicate|triplicate|irn\b|ack|e-?invoice|page\b)"
                         r"|for\s+recipient|for\s+supplier|^[A-Za-z]{0,3}:?$|^\W*$", re.I)
ENTITY_SUFFIX = r"(?:Private\s+Limited|Pvt\.?\s*Ltd\.?|Limited|LLP|Ltd\.?)"
# Where the buyer's block starts; GSTINs after this belong to the buyer, not the vendor
BUYER_MARK = re.compile(r"\b(Bill(?:ed)?\s+To|Buyer|Customer\s*:|Details\s+of\s+Receiver|Consignee)\b", re.I)
NUMCOL = re.compile(r"\b(PRICE|RATE|TAXABLE(?:\s+VALUE)?|AMOUNT|VALUE|CGST|SGST(?:/UTGST)?|UTGST|IGST|CESS|TOTAL)\b", re.I)
TABLE_MONEY = re.compile(r"(?:₹|Rs\.?|INR)?\s?(-?\d{1,3}(?:,\d{2,3})*\.\d{2}|-?\d+\.\d{2})")


def parse_tax_table(text: str):
    """Invoices that show tax as table columns (e.g. PRICE | CGST | IGST | SGST | TOTAL) with a TOTAL row.
    Returns (line_items, subtotal, taxes, total) or None when the invoice has no such table."""
    lines = text.splitlines()
    header = None
    for line in lines:
        if re.search(r"\b(CGST|IGST)\b", line, re.I) and re.search(r"\bTOTAL\b", line, re.I) and not re.search(r"\d", line):
            header = [m.group(1).upper().replace("SGST/UTGST", "SGST") for m in NUMCOL.finditer(line)]
            break
    if not header or "TOTAL" not in header:
        return None
    price_i = next((i for i, h in enumerate(header) if h in ("PRICE", "RATE", "TAXABLE", "TAXABLE VALUE", "AMOUNT", "VALUE")), None)
    total_i = len(header) - 1 - header[::-1].index("TOTAL")
    items, total_row = [], None
    for line in lines:
        vals = [money(v) for v in TABLE_MONEY.findall(line)]
        if len(vals) != len(header):
            continue
        if re.match(r"\s*(GRAND\s+)?TOTAL\b", line, re.I):
            total_row = vals
            continue
        head = TABLE_MONEY.split(line)[0]
        desc = " ".join(w for w in head.split() if not re.search(r"\d", w)) or "Item"
        amt = vals[price_i] if price_i is not None else vals[total_i]
        items.append(dict(description=desc, quantity=1.0, rate=amt, amount=amt))
    if total_row is None and items:
        total_row = [round(sum(col), 2) for col in zip(*[[money(v) for v in TABLE_MONEY.findall(l)] for l in lines
                                                          if len(TABLE_MONEY.findall(l)) == len(header)])]
    if total_row is None:
        return None
    rates = re.findall(r"@\s*(\d+(?:\.\d+)?)\s*%", text)
    common = max(set(rates), key=rates.count) if rates else None
    subtotal = total_row[price_i] if price_i is not None else None
    taxes = []
    for i, h in enumerate(header):
        if h in ("CGST", "SGST", "UTGST", "IGST", "CESS") and total_row[i]:
            rate = float(common) if common else (round(total_row[i] / subtotal * 100, 2) if subtotal else 0)
            taxes.append(dict(type=h, rate=rate, amount=total_row[i]))
    return items, subtotal, taxes, total_row[total_i]


def parse_rules(text: str, alt_text: str, buyer_gstin: str, ocr: bool) -> dict:
    base_conf = 0.85 if ocr else 0.95
    f, conf, notes = {}, {}, []

    def put(key, val, c=base_conf):
        if val not in (None, "", []):
            f[key] = val
            conf[key] = c

    def find(pattern, flags=re.I):
        v = _first(pattern, text, flags)
        if v is None and alt_text:
            v = _first(pattern, alt_text, flags)
        return v

    # vendor name: a labelled seller ("Billing Entity", "Supplier", "Sold by"...), else the first real line
    # above the buyer's block, skipping standard GST print like "Original for recipient"
    buyer_at = BUYER_MARK.search(text)
    head = text[:buyer_at.start()] if buyer_at else text
    labelled = _first(r"(?:Billing\s+Entity|Supplier(?:\s+Name)?|Seller|Sold\s+By|Vendor(?:\s+Name)?)\s*:?\s*(?:Name\s*:?\s*)?"
                      r"([A-Z][^\n:]*?" + ENTITY_SUFFIX + r")", head, re.I)
    if labelled:
        put("vendor_name", re.sub(r"\s+", " ", labelled), base_conf - 0.05)
    else:
        for line in head.splitlines():
            clean = re.sub(r"\b(TAX\s+INVOICE|INVOICE)\b", "", line, flags=re.I).strip(" :-")
            if re.search(r"[A-Za-z]{3}", clean) and not BOILERPLATE.search(clean):
                put("vendor_name", clean.title() if clean.isupper() else clean, base_conf - 0.15)
                break

    # GSTINs: the vendor's is the one that is not ours
    toks = _gstin_tokens(text) + _gstin_tokens(alt_text or "")
    ours = lambda t: t == buyer_gstin or ocr_close(t, buyer_gstin)  # noqa: E731
    if any(ours(t) for t in toks):
        put("buyer_gstin", buyer_gstin)
    if buyer_at:  # GSTINs above the buyer's block are the vendor's; below it, the buyer's
        head_g = [t for t in _gstin_tokens(head) if not ours(t)]
        tail_g = [t for t in _gstin_tokens(text[buyer_at.start():]) if not ours(t) and t not in head_g]
        if tail_g and "buyer_gstin" not in f:
            put("buyer_gstin", tail_g[0])  # billed to someone else: the tax check will flag it
        toks = head_g + [t for t in toks if t not in tail_g]
    vendor_g = [t for t in toks if not ours(t)]
    if vendor_g:
        valid = [t for t in vendor_g if gst.validate(t)[0]]
        if valid:
            put("vendor_gstin", valid[0])
        else:
            put("vendor_gstin", vendor_g[0], 0.6)
            notes.append(f"GSTIN read as {vendor_g[0]} but it fails the checksum")

    put("invoice_number", find(r"(?:Invoice\s*(?:No\.?|Number|#)|Bill\s*No\.?)\s*[:#\-]?\s*([A-Z0-9][A-Z0-9/\-]{2,})", re.I))
    put("invoice_date", find(r"(?:Invoice\s*Date|Dated|Date)\s*[:\-]?\s*(\d{4}-\d{2}-\d{2}|\d{1,2}[\-/. ](?:[A-Za-z]{3,9}|\d{1,2})[\-/. ,]+\d{2,4})"))
    po = find(r"(?:PO\s*(?:Reference|Ref\.?|No\.?|Number)|Your\s*PO|Purchase\s*Order(?:\s*No\.?)?)\s*[:#\-]?\s*([A-Z0-9][A-Z0-9/\-]{3,})")
    if not po:
        po = _first(r"\b(PO-\d{4}-\d{3})\b", text, 0)
    put("po_number", po)

    # money
    put("subtotal", money(find(r"(?:Sub\s*Total|Subtotal|Taxable\s*Value)\s*(?:\(INR\))?\s*:?\s*(?:INR|Rs\.?|₹)?\s*" + MONEY)))
    taxes = []
    for m in re.finditer(r"\b(CGST|SGST|IGST|UTGST)\s*@?\s*(\d+(?:\.\d+)?)\s*%\s*" + MONEY, text, re.I):
        taxes.append(dict(type=m.group(1).upper(), rate=float(m.group(2)), amount=money(m.group(3))))
    put("taxes", taxes)
    total = find(r"(?:Grand\s*Total|Total\s*Amount\s*Payable|Amount\s*Payable|Invoice\s*Total|Total\s*Invoice\s*Amount|Total\s*Due)"
                 r"\s*(?:\(INR\))?\s*:?\s*(?:INR|Rs\.?|₹)?\s*" + MONEY)
    if total is None:
        total = find(r"\bAmount\s*:?\s*(?:Rs\.?|INR|₹)\s*" + MONEY)
    put("total", money(total))
    incl = find(r"inclusive\s+of\s+(?:GST|tax(?:es)?)\s*@?\s*(\d+(?:\.\d+)?)\s*%")
    if incl:
        f["tax_inclusive_rate"] = float(incl)

    table = parse_tax_table(text)
    if table:  # tax shown as table columns with a TOTAL row
        t_items, t_sub, t_taxes, t_total = table
        if "subtotal" not in f and t_sub is not None:
            put("subtotal", t_sub)
        if "taxes" not in f and t_taxes:
            put("taxes", t_taxes)
        if "total" not in f and t_total is not None:
            put("total", t_total)

    # line items
    items = []
    for line in text.splitlines():
        m = LINE_ITEM.match(line.strip())
        if not m or re.search(r"(Total|Value|CGST|SGST|IGST)", m.group("desc"), re.I):
            continue
        qty, rate, amt = float(m.group("qty")), money(m.group("rate")), money(m.group("amt"))
        if rate and amt and abs(qty * rate - amt) <= 1:
            desc = m.group("desc").strip(" ,")
            hsn = m.group("hsn")
            # "October 2026 1 80,000.00" : the year is part of the description, not an HSN code
            if hsn and re.fullmatch(r"(19|20)\d\d", hsn) and re.search(r"(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*$", desc):
                desc = f"{desc} {hsn}"
            items.append(dict(description=desc, quantity=qty, rate=rate, amount=amt))
    if not items and table:
        items = table[0]
    put("line_items", items)

    # bank
    put("bank_account", find(r"(?:A/c\s*No\.?|Account\s*(?:No\.?|Number))\s*:?\s*(\d{9,18})"))
    put("ifsc", _first(r"\b([A-Z]{4}0[A-Z0-9]{6})\b", text, 0) or _first(r"\b([A-Z]{4}0[A-Z0-9]{6})\b", alt_text or "", 0))
    put("bank_name", find(r"(?:Bank\s*:\s*|remit\s+to\s+)([A-Za-z .]*?Bank(?:\s+of\s+[A-Za-z]+)?)\b"))
    if re.search(r"\b(updated|new|changed)\s+bank", text, re.I):
        f["bank_change_notice"] = True

    f["confidence"] = conf
    f["extraction_notes"] = notes
    return f


# ------------------------------------------------------------------ LLM extraction

SCHEMA_HINT = {
    "vendor_name": "string", "vendor_gstin": "string, 15 chars", "buyer_gstin": "string or null",
    "invoice_number": "string exactly as printed", "invoice_date": "string exactly as printed",
    "po_number": "string or null", "line_items": [{"description": "str", "quantity": 0, "rate": 0, "amount": 0}],
    "subtotal": "number before tax or null", "taxes": [{"type": "CGST|SGST|IGST", "rate": 0, "amount": 0}],
    "total": "number", "tax_inclusive_rate": "number if the invoice says the amount includes GST, else null",
    "bank_name": "string or null", "bank_account": "digits or null", "ifsc": "string or null",
    "bank_change_notice": "true if the invoice says bank details changed",
    "confidence": {"<each field above>": "0 to 1, how sure you are it was read correctly"},
}

SYSTEM_PROMPT = ("You extract fields from Indian GST vendor invoices for an accounts payable team. "
                 "You only read and report what is printed. You never decide whether to pay.")

USER_PROMPT = """Return ONLY a JSON object with these keys (null when a field is not on the invoice; never guess or compute a value that is not printed):
{schema}
Rules: copy invoice_number and invoice_date exactly as printed. Amounts are plain numbers without commas.
The buyer (bill-to) GSTIN is {buyer}; vendor_gstin is the other one.
Give low confidence to anything blurry, handwritten or ambiguous.

Invoice text{ocr_note}:
---
{text}
---"""


def _png_b64(img) -> str:
    im = img.copy()
    im.thumbnail((1600, 1600))
    buf = io.BytesIO()
    im.save(buf, format="PNG")
    return base64.b64encode(buf.getvalue()).decode()


def _build_prompt(text, alt_text, buyer_gstin, has_images):
    joined = text if not alt_text else text + "\n--- second OCR pass ---\n" + alt_text
    return USER_PROMPT.format(
        schema=json.dumps(SCHEMA_HINT, indent=1), buyer=buyer_gstin, text=joined[:12000],
        ocr_note=" (from OCR of a scan; the page image is attached, trust the image where they disagree)" if has_images else "")


def _call_anthropic(model, prompt, images):
    content = [{"type": "image", "source": {"type": "base64", "media_type": "image/png", "data": _png_b64(img)}}
               for img in (images or [])[:2]]
    content.append({"type": "text", "text": prompt})
    r = httpx.post("https://api.anthropic.com/v1/messages", timeout=90,
                   headers={"x-api-key": config.ANTHROPIC_API_KEY, "anthropic-version": "2023-06-01",
                            "content-type": "application/json"},
                   json={"model": model, "max_tokens": 3000, "system": SYSTEM_PROMPT,
                         "messages": [{"role": "user", "content": content}]})
    if r.status_code >= 400:
        raise RuntimeError(f"Anthropic API {r.status_code}: {r.text[:200]}")
    j = r.json()
    u = j.get("usage", {})
    return "".join(b.get("text", "") for b in j.get("content", [])), u.get("input_tokens"), u.get("output_tokens")


def _normalise_llm_json(out: str) -> dict:
    m = re.search(r"\{.*\}", out, re.S)
    if not m:
        raise ValueError("Model did not return JSON")
    data = json.loads(m.group(0))
    for k in ("subtotal", "total", "tax_inclusive_rate"):
        data[k] = money(data.get(k)) if data.get(k) is not None else None
    data["taxes"] = [dict(type=str(t.get("type", "")).upper(), rate=float(t.get("rate") or 0), amount=money(t.get("amount")))
                     for t in (data.get("taxes") or [])]
    data["line_items"] = [dict(description=i.get("description"), quantity=float(i["quantity"]) if i.get("quantity") is not None else None,
                               rate=money(i.get("rate")), amount=money(i.get("amount"))) for i in (data.get("line_items") or [])]
    for k in ("vendor_gstin", "buyer_gstin", "ifsc"):
        if data.get(k):
            data[k] = str(data[k]).replace(" ", "").upper()
    if data.get("bank_account"):
        data["bank_account"] = re.sub(r"\D", "", str(data["bank_account"]))
    data = {k: v for k, v in data.items() if v not in (None, "", [])}
    conf = data.get("confidence") or {}
    data["confidence"] = {k: float(v) for k, v in conf.items() if isinstance(v, (int, float))}
    data["extraction_notes"] = []
    return data


def parse_llm(provider, model, text, alt_text, buyer_gstin, images=None) -> dict:
    prompt = _build_prompt(text, alt_text, buyer_gstin, bool(images))
    t0 = time.time()
    raw, tin, tout = _call_anthropic(model, prompt, images)
    data = _normalise_llm_json(raw)
    # kept for the transparency panel: exactly what was sent and what came back
    data["_llm"] = dict(provider=provider, model=model, latency_ms=int((time.time() - t0) * 1000),
                        input_tokens=tin, output_tokens=tout, images_sent=len((images or [])[:2]),
                        system_prompt=SYSTEM_PROMPT, prompt=prompt, raw_response=raw)
    return data


PROVIDER_LABEL = {"anthropic": "Claude"}


def extract_fields(read: dict, buyer_gstin: str) -> tuple[dict, str, str | None]:
    """Returns (fields, method label, error if the LLM call failed)."""
    err = None
    prov = config.llm_provider()
    if prov:
        provider, model = prov
        try:
            return (parse_llm(provider, model, read["text"], read.get("alt_text", ""), buyer_gstin, read.get("images")),
                    f"{PROVIDER_LABEL[provider]} ({model})", None)
        except Exception as e:  # noqa: BLE001 - any API problem falls back to the parser
            err = f"{type(e).__name__}: {str(e)[:200]}"
    fields = parse_rules(read["text"], read.get("alt_text", ""), buyer_gstin, read["method"] == "ocr")
    return fields, "Rules parser" + (" (AI call failed)" if err else ""), err
