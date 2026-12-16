"""Backend API (FastAPI).

Runs:        start a run from a sample or an upload, stream its stages live (server-sent events),
             list history, fetch one run and its PDF, override a review decision.
Reference:   read and edit the vendor master and PO register (MongoDB).
About:       /api/about describes the whole stack with live versions.

This service is API only. Opening it in a browser shows the Swagger docs (/docs). The React frontend
(../frontend) runs as its own app and calls this API (dev: Vite proxy; deployed: VITE_API_BASE).
"""
import asyncio
import csv
import hmac
import io
import json
import re
from importlib.metadata import PackageNotFoundError, version

from fastapi import FastAPI, File, HTTPException, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import RedirectResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from . import config, gst, pipeline, store

app = FastAPI(
    title="Invoice Desk API",
    version="3.0",
    description=("Vendor invoice PDF in, explained decision out (Approve, Needs review or Reject).\n\n"
                 "**Try it:** `GET /api/samples`, then `POST /api/runs/sample` with a file name, then "
                 "`GET /api/runs/{run_id}` to see every stage, finding and the decision."),
)
app.add_middleware(CORSMiddleware, allow_origins=config.CORS_ORIGINS, allow_methods=["*"], allow_headers=["*"])


@app.on_event("startup")
def _startup():
    store.init()


# ------------------------------------------------------------------ status and stack
def _extractor_label():
    prov = config.llm_provider()
    return f"Claude {prov[1]}" if prov else "Rules parser"


@app.get("/api/health", tags=["Status"], summary="Health: active extractor and database")
def health():
    return {"ok": True, "extractor": _extractor_label(), "database": config.database_label(),
            "database_error": config.DB_FALLBACK["reason"], "reset_pin_required": bool(config.RESET_PIN)}


def _v(pkg):
    try:
        return version(pkg)
    except PackageNotFoundError:
        return "not installed"


@app.get("/api/about", tags=["Status"], summary="Stack, tools per stage, rules and collections")
def about():
    """Everything the process uses, with live versions, so the stack is fully visible."""
    try:
        import pytesseract
        if config.TESSERACT_CMD:
            pytesseract.pytesseract.tesseract_cmd = config.TESSERACT_CMD
        tess = str(pytesseract.get_tesseract_version())
    except Exception:  # noqa: BLE001
        tess = "not installed (scans go to review)"
    prov = config.llm_provider()
    return {
        "extractor": _extractor_label(),
        "database": config.database_label(),
        "llm": {"provider": prov[0] if prov else None, "model": prov[1] if prov else None,
                "role": "Reads the invoice text (and the page image for scans) and returns the fields as JSON with a "
                        "confidence score per field. It never makes the payment decision."},
        "stack": [
            {"layer": "Frontend", "tool": "React + Vite", "version": "React 18",
             "why": "Single-page app: live run view, dashboard, review queue, reference data"},
            {"layer": "Backend API", "tool": "Python + FastAPI", "version": _v("fastapi"),
             "why": "Typed API with interactive docs at /docs"},
            {"layer": "Web server", "tool": "Uvicorn", "version": _v("uvicorn"), "why": "Runs the FastAPI app"},
            {"layer": "Live updates", "tool": "Server-sent events", "version": "built in",
             "why": "Streams each stage to the browser as it finishes"},
            {"layer": "Database", "tool": "MongoDB (pymongo)", "version": _v("pymongo"),
             "why": "Runs, vendors, POs; billed amounts summed from approved runs; PDFs in GridFS"},
            {"layer": "PDF text", "tool": "pdfplumber", "version": _v("pdfplumber"), "why": "Reads text from digital PDFs"},
            {"layer": "PDF to image", "tool": "pypdfium2", "version": _v("pypdfium2"), "why": "Renders scanned pages for OCR"},
            {"layer": "OCR", "tool": "Tesseract via pytesseract", "version": tess,
             "why": "Free, local OCR; one pass, plus a second on a cleaned copy only if a key field is missing"},
            {"layer": "Field extraction", "tool": _extractor_label(), "version": "Anthropic API" if prov else "built in",
             "why": "Claude reads any layout; the rules parser is the fallback so the process always runs"},
            {"layer": "Name matching", "tool": "RapidFuzz", "version": _v("rapidfuzz"),
             "why": "Matches vendor name variants like Pvt Ltd vs Private Limited"},
            {"layer": "GSTIN validation", "tool": "Own code (mod-36 checksum)", "version": "built in",
             "why": "Catches typos, fake numbers and OCR misreads"},
            {"layer": "Hosting", "tool": "Docker on Render + MongoDB Atlas", "version": "",
             "why": "One live link; Tesseract is in the image"},
        ],
        "collections": [
            {"name": "runs", "holds": "Every processed invoice: stage log, extracted fields, findings, decision, override"},
            {"name": "vendors", "holds": "Vendor master: GSTIN, aliases, bank details, status"},
            {"name": "purchase_orders", "holds": "PO register (billed amount is summed from approved runs)"},
            {"name": "invoices (GridFS)", "holds": "The uploaded PDF files"},
            {"name": "settings", "holds": "Buyer company and GSTIN"},
        ],
        "not_used": "No Zapier, n8n, Make or Zamp tools. Everything is code in this repository.",
        "rules": {"tolerance_pct": config.TOLERANCE_PCT, "tolerance_abs": config.TOLERANCE_ABS,
                  "min_confidence": config.MIN_CONFIDENCE, "near_dup_days": config.NEAR_DUP_DAYS},
        "stages": [dict(stage=n, key=k, name=nm, tool=pipeline.STAGE_TOOLS[k]) for n, k, nm in pipeline.STAGES],
    }


# ------------------------------------------------------------------ samples
@app.get("/api/samples", tags=["Demo"], summary="List the 9 demo invoices")
def samples():
    return json.loads((config.SAMPLES_DIR / "manifest.json").read_text(encoding="utf-8"))


@app.get("/api/samples/{name}/file", tags=["Demo"], summary="View a demo invoice PDF without processing it")
def sample_file(name: str):
    p = config.SAMPLES_DIR / name.split("/")[-1].split("\\")[-1]
    if not p.exists() or p.suffix != ".pdf":
        raise HTTPException(404, "Unknown sample")
    return Response(p.read_bytes(), media_type="application/pdf", headers={"Content-Disposition": "inline"})


# ------------------------------------------------------------------ runs
def _begin(data: bytes, filename: str) -> dict:
    name = re.sub(r"[^A-Za-z0-9._ -]", "_", filename)[-100:] or "invoice.pdf"
    run_id = store.create_run(name, data)
    pipeline.start(run_id, data, name)
    return {"run_id": run_id}


class SampleReq(BaseModel):
    name: str


@app.post("/api/runs/sample", tags=["Runs"], summary="Process a demo invoice")
def run_sample(req: SampleReq):
    p = config.SAMPLES_DIR / req.name.split("/")[-1].split("\\")[-1]
    if not p.exists() or p.suffix != ".pdf":
        raise HTTPException(404, "Unknown sample")
    return _begin(p.read_bytes(), p.name)


@app.post("/api/runs/upload", tags=["Runs"], summary="Upload and process an invoice PDF")
async def run_upload(file: UploadFile = File(...)):
    data = await file.read()
    if len(data) > 15 * 1024 * 1024:
        raise HTTPException(413, "File is larger than 15 MB")
    return _begin(data, file.filename or "upload.pdf")


LIST_FIELDS = ("id", "created_at", "filename", "status", "decision", "vendor_name", "invoice_number", "total",
               "subtotal", "po_number", "po_inferred", "headline", "next_action", "duration_ms", "extraction_method",
               "override")


EXPORT_COLS = [("Run", "id"), ("Processed at (UTC)", "created_at"), ("Decision", "decision"),
               ("Vendor", "vendor_name"), ("Vendor GSTIN", "vendor_gstin"), ("Invoice number", "invoice_number"),
               ("Invoice date", "invoice_date"), ("PO", "po_number"), ("Pre-tax value", "subtotal"),
               ("Tax", "tax"), ("Total", "total"), ("Reason", "headline"), ("Next action", "next_action"),
               ("Reviewer decision", "override_action"), ("Reviewer reason", "override_reason"), ("File", "filename")]


@app.get("/api/export/runs.csv", tags=["Runs"], summary="Download processed invoices as CSV (for the ERP or finance)",
         response_class=Response)
def export_csv(decision: str = "approve"):
    """`decision` is approve, review, reject or all. Approved invoices are the hand-off to the payment run."""
    if decision not in ("approve", "review", "reject", "all"):
        raise HTTPException(400, "decision must be approve, review, reject or all")
    rows = [r for r in store.list_runs() if r.get("status") == "done" and decision in ("all", r.get("decision"))]
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow([c for c, _ in EXPORT_COLS])
    for r in sorted(rows, key=lambda x: x["id"]):
        o = r.get("override") or {}
        tax = round(r["total"] - r["subtotal"], 2) if r.get("total") is not None and r.get("subtotal") is not None else None
        vals = dict(r, tax=tax, decision={"approve": "Approved", "review": "Needs review", "reject": "Rejected"}.get(
            r.get("decision"), r.get("decision")), override_action=o.get("action"), override_reason=o.get("reason"))
        w.writerow(["" if vals.get(k) is None else vals.get(k) for _, k in EXPORT_COLS])
    name = {"all": "all", "approve": "approved", "review": "needs-review", "reject": "rejected"}[decision]
    # utf-8-sig so Excel shows the rupee sign and names correctly
    return Response(buf.getvalue().encode("utf-8-sig"), media_type="text/csv",
                    headers={"Content-Disposition": f'attachment; filename="invoices-{name}.csv"'})


@app.get("/api/runs", tags=["Runs"], summary="Run history (newest first)")
def runs():
    return [{k: r.get(k) for k in LIST_FIELDS} for r in store.list_runs()]


@app.get("/api/runs/{run_id}", tags=["Runs"], summary="One run: stages, fields, findings, decision")
def run_detail(run_id: int):
    r = store.get_run(run_id)
    if not r:
        raise HTTPException(404)
    return r


@app.get("/api/runs/{run_id}/file", tags=["Runs"], summary="The invoice PDF of a run (from GridFS)")
def run_file(run_id: int):
    data = store.get_file(run_id)
    if data is None:
        raise HTTPException(404)
    return Response(data, media_type="application/pdf", headers={"Content-Disposition": "inline"})


@app.get("/api/runs/{run_id}/events", tags=["Runs"], summary="Live stage events (server-sent events)")
async def run_events(run_id: int):
    bus = pipeline.BUSES.get(run_id)

    async def gen():
        if bus is None:  # run finished before a restart: replay what MongoDB stored
            r = store.get_run(run_id)
            if not r:
                return
            for s in r.get("stages") or []:
                yield f"data: {json.dumps(dict(type='stage_end', **s), default=str)}\n\n"
            yield f"data: {json.dumps(dict(type='fields', fields=r.get('fields') or {}, method=r.get('extraction_method')))}\n\n"
            if r.get("status") == "done":
                yield "data: " + json.dumps(dict(type="decision", run_id=run_id, decision=r["decision"],
                                                 headline=r.get("headline"), next_action=r.get("next_action"),
                                                 vendor_note=r.get("vendor_note"), reasons=r.get("findings") or [],
                                                 duration_ms=r.get("duration_ms"), override=r.get("override")),
                                            default=str) + "\n\n"
            return
        i = 0
        while True:
            def wait():
                with bus.cond:
                    if i >= len(bus.events) and not bus.done:
                        bus.cond.wait(timeout=15)
                    return list(bus.events[i:]), bus.done
            new, done = await asyncio.to_thread(wait)
            for ev in new:
                yield f"data: {json.dumps(ev, default=str)}\n\n"
            i += len(new)
            if done and i >= len(bus.events):
                break
            if not new:
                yield ": keep-alive\n\n"

    return StreamingResponse(gen(), media_type="text/event-stream",
                             headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})


class OverrideReq(BaseModel):
    action: str
    reason: str


@app.post("/api/runs/{run_id}/override", tags=["Review"], summary="Approve or reject an invoice in review")
def run_override(run_id: int, req: OverrideReq):
    if req.action not in ("approve", "reject") or len(req.reason.strip()) < 3:
        raise HTTPException(400, "Choose approve or reject and give a reason")
    try:
        return pipeline.override(run_id, req.action, req.reason.strip())
    except ValueError as e:
        raise HTTPException(400, str(e)) from e


# ------------------------------------------------------------------ reference data
@app.get("/api/reference", tags=["Reference data"], summary="Vendors, POs with live balances, buyer, rules")
def reference():
    vendors = store.load_vendors()
    billed = store.po_billed()
    pos = []
    for p in store.load_pos().values():
        b = billed.get(p["po_number"], 0)
        pos.append(dict(p, billed=b, remaining=p["po_amount"] - b,
                        vendor_name=vendors.get(p["vendor_id"], {}).get("legal_name", p["vendor_id"])))
    return {"vendors": list(vendors.values()), "pos": pos, "buyer": store.load_buyer(),
            "rules": {"tolerance_pct": config.TOLERANCE_PCT, "tolerance_abs": config.TOLERANCE_ABS,
                      "min_confidence": config.MIN_CONFIDENCE, "near_dup_days": config.NEAR_DUP_DAYS}}


class VendorIn(BaseModel):
    vendor_id: str = Field(min_length=2, max_length=12)
    legal_name: str = Field(min_length=2)
    aliases: list[str] = []
    gstin: str
    bank_name: str = ""
    account_number: str = ""
    ifsc: str = ""
    status: str = "active"


@app.put("/api/vendors/{vendor_id}", tags=["Reference data"], summary="Add or update a vendor (GSTIN validated)")
def save_vendor(vendor_id: str, v: VendorIn):
    v.gstin = v.gstin.strip().upper()
    ok, why = gst.validate(v.gstin)
    if not ok:
        raise HTTPException(400, why)
    if v.status not in ("active", "blocked"):
        raise HTTPException(400, "Status must be active or blocked")
    if v.ifsc and not re.fullmatch(r"[A-Z]{4}0[A-Z0-9]{6}", v.ifsc.strip().upper()):
        raise HTTPException(400, "IFSC must look like ABCD0123456")
    doc = v.model_dump()
    doc.update(vendor_id=vendor_id, ifsc=v.ifsc.strip().upper(), aliases=[a.strip() for a in v.aliases if a.strip()])
    store.upsert_vendor(doc)
    return doc


class POIn(BaseModel):
    po_number: str = Field(min_length=3)
    vendor_id: str
    po_amount: float = Field(gt=0)
    gst_rate: float = Field(ge=0, le=28)
    po_date: str
    description: str = ""
    status: str = "open"


@app.put("/api/pos/{po_number}", tags=["Reference data"], summary="Add or update a purchase order")
def save_po(po_number: str, p: POIn):
    if p.vendor_id not in store.load_vendors():
        raise HTTPException(400, f"Vendor {p.vendor_id} is not in the vendor master")
    if p.status not in ("open", "closed"):
        raise HTTPException(400, "Status must be open or closed")
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", p.po_date):
        raise HTTPException(400, "PO date must be YYYY-MM-DD")
    doc = p.model_dump()
    doc["po_number"] = po_number.strip().upper()
    store.upsert_po(doc)
    return doc


class ResetReq(BaseModel):
    pin: str | None = Field(None, description="Required only when the server sets RESET_PIN")


@app.post("/api/reset", tags=["Demo"], summary="Clear runs and restore the starting vendors and POs")
def reset(req: ResetReq | None = None):
    if config.RESET_PIN and not hmac.compare_digest((req.pin if req and req.pin else "").strip(), config.RESET_PIN):
        raise HTTPException(403, "Wrong PIN. Reset needs the PIN set on the server (RESET_PIN).")
    store.reset()
    pipeline.BUSES.clear()
    return {"ok": True}


# ------------------------------------------------------------------ root: the API docs
@app.get("/", include_in_schema=False)
def root():
    return RedirectResponse("/docs")  # Swagger UI, generated by FastAPI from the routes above
