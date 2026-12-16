# Invoice Desk: backend API

FastAPI service that takes a vendor invoice PDF, runs it through nine stages and returns **Approve**, **Needs review** or **Reject** with the reason for every step. AI (Claude, optional) only reads the invoice; fixed Python rules make the decision.

Opening the service in a browser shows the Swagger docs (`/docs`). The React frontend is a separate repository ([invoice_desk_frontend](https://github.com/SandhikaG/invoice_desk_frontend)) that calls this API.

## Stack

| Part | Tool |
|---|---|
| API | Python 3.11+, FastAPI, Uvicorn |
| Database | MongoDB (pymongo); PDFs stored in GridFS |
| PDF text | pdfplumber |
| Scanned PDFs | Tesseract OCR via pytesseract, pages rendered with pypdfium2 |
| Field extraction | Claude via the Anthropic API (optional), rules parser as fallback |
| Vendor name matching | RapidFuzz |
| Live updates | Server-sent events |

## Folder structure

```
invoice_desk_backend/
  app/
    main.py        API routes and the live event stream
    pipeline.py    the 9 stages and the decision rules
    extract.py     PDF reading, OCR, Claude and rules-parser extraction
    gst.py         GSTIN checksum and state codes
    store.py       MongoDB: runs, vendors, purchase_orders, settings, GridFS
    config.py      all settings, read from environment variables or .env
  data/            seed data: vendors.csv, purchase_orders.csv, buyer.json (fictional)
  samples/         10 demo invoice PDFs + manifest.json
  tools/make_samples.py   regenerates the seed data and demo PDFs
  requirements.txt
  Dockerfile       container image (Python + Tesseract) for deployment
  render.yaml      Render blueprint
  .env.example     copy to .env and fill in; .env is never committed
```

## Run locally

**Prerequisites:** Python 3.11+. Tesseract OCR is needed only for scanned PDFs (Windows: the UB Mannheim installer; Mac: `brew install tesseract`; Linux: `sudo apt install tesseract-ocr`).

```bash
git clone https://github.com/SandhikaG/invoice_desk_backend.git
cd invoice_desk_backend
python -m venv .venv
# Windows:      .venv\Scripts\activate
# Mac / Linux:  source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env          # Windows: copy .env.example .env
uvicorn app.main:app --reload
```

Open http://localhost:8000 for the Swagger docs. On first start the app creates its MongoDB collections and loads the demo vendors and POs.

## Environment variables

Set these in `.env` locally, or in the hosting dashboard. All are optional.

| Variable | Default | What it does |
|---|---|---|
| `MONGODB_URI` | empty | Full MongoDB connection string. Leave empty to use the three below instead |
| `MONGODB_HOST` | empty | The part after `@` in the Atlas string, e.g. `cluster0.ab12cd.mongodb.net` |
| `MONGODB_USERNAME` | empty | Atlas database user |
| `MONGODB_PASSWORD` | empty | Its password (special characters are escaped automatically) |
| `MONGODB_DB` | `invoice_desk` | Database name |
| `ANTHROPIC_API_KEY` | empty | Turns on Claude extraction. Without it, the rules parser is used |
| `CLAUDE_MODEL` | `claude-sonnet-5-5` | Claude model used for extraction |
| `TESSERACT_CMD` | empty | Path to `tesseract.exe` on Windows if it is not on PATH |
| `CORS_ORIGINS` | `*` | Frontend URL(s) allowed to call the API, comma separated |
| `TOLERANCE_PCT` | `1.0` | Allowed overrun on the PO balance, % of PO value… |
| `TOLERANCE_ABS` | `5000` | …or this many rupees, whichever is lower |
| `MIN_CONFIDENCE` | `0.8` | Fields read with lower confidence go to review |
| `NEAR_DUP_DAYS` | `7` | Same vendor and amount within this many days is flagged |
| `STAGE_DELAY_MS` | `450` | Pacing of the live view; `0` runs at full speed |
| `RESET_PIN` | empty | If set, "Reset demo" (and `POST /api/reset`) asks for this PIN, so a shared link can't wipe your runs |
| `OCR_DPI` | `250` | Resolution scanned pages are rendered at for OCR; lower is faster, higher reads small print better |

If no database is set, or MongoDB cannot be reached, the app runs on an in-memory database (cleared on restart) and the frontend shows it. Never commit `.env`; it is in `.gitignore`.

## API

Full, interactive reference at `/docs`.

| Method | Path | Purpose |
|---|---|---|
| GET | `/api/health` | Active extractor and database |
| GET | `/api/about` | Stack, tools per stage, rules, collections |
| GET | `/api/samples` | The 10 demo invoices |
| GET | `/api/samples/{name}/file` | A demo invoice PDF, without processing it |
| POST | `/api/runs/sample` | Process a demo invoice. Body: `{"name": "01_brightline_happy_path.pdf"}` |
| POST | `/api/runs/upload` | Upload and process a PDF (multipart field `file`) |
| GET | `/api/runs` | Run history, newest first |
| GET | `/api/runs/{id}` | One run: stages, fields, findings, decision |
| GET | `/api/runs/{id}/file` | The run's PDF |
| GET | `/api/runs/{id}/events` | Live stage events (server-sent events) |
| POST | `/api/runs/{id}/override` | Reviewer decision. Body: `{"action": "approve" or "reject", "reason": "..."}` |
| GET | `/api/reference` | Vendors, POs with live balances, buyer, rules |
| PUT | `/api/vendors/{vendor_id}` | Add or update a vendor (GSTIN and IFSC validated) |
| PUT | `/api/pos/{po_number}` | Add or update a purchase order |
| GET | `/api/export/runs.csv?decision=approve` | Download invoices as CSV (`approve`, `review`, `reject` or `all`) |
| POST | `/api/reset` | Clear runs and restore the starting vendors and POs. Body `{"pin": "..."}` when `RESET_PIN` is set |

## How a run works

1. **Intake:** store the PDF in GridFS and take a SHA-256 fingerprint
2. **Read:** text layer for digital PDFs; OCR for scans (one pass, a second only if a key field is missing)
3. **Extract:** Claude, or the rules parser, returns fields with a confidence score each
4. **Validate:** invoice number and date normalised; line items, tax and total checked
5. **Vendor match:** GSTIN first (with OCR-misread correction), then name; bank details vs master
6. **PO match:** against the PO's remaining balance; suggests a PO when none is quoted
7. **Duplicate check:** same file, same vendor and invoice number, same vendor and amount within 7 days
8. **Tax check:** CGST + SGST vs IGST from state codes, rate vs PO, buyer GSTIN
9. **Decide:** the most serious finding wins (reject > review > approve)

Stages 6 to 9 run one invoice at a time, so two simultaneous submissions can't both pass the duplicate check. A PO's billed amount is always summed from approved runs, so it can't drift from the ledger.

## MongoDB collections

| Collection | Holds |
|---|---|
| `runs` | Every processed invoice: stage log, fields, findings, decision, reviewer override |
| `vendors` | Vendor master: GSTIN, other names, bank details, status |
| `purchase_orders` | PO register |
| `settings` | Buyer company and GSTIN |
| `invoices.files`, `invoices.chunks` | Uploaded PDFs (GridFS) |
| `counters` | Run numbers |

## Deploy on Render (with MongoDB Atlas)

1. **MongoDB Atlas:** create a free cluster and a database user. Under Network Access, allow `0.0.0.0/0`. Copy the host (`cluster0.xxxxx.mongodb.net`) from Connect > Drivers.
2. **Render:** New > Blueprint and pick this repository. `render.yaml` creates the `invoice-desk-api` web service from the `Dockerfile` (Python + Tesseract). Without the blueprint: New > Web Service > this repo > Language: Docker.
3. Under the service's Environment, set `MONGODB_HOST`, `MONGODB_USERNAME`, `MONGODB_PASSWORD`, a `RESET_PIN` and optionally `ANTHROPIC_API_KEY`.
4. After the frontend is deployed, set `CORS_ORIGINS` to its URL, for example `https://invoice-desk-web.onrender.com`.
5. Check `https://<your-api>.onrender.com/api/health`: `database` should say `MongoDB (...)`.

The free plan sleeps when idle; open the API a minute before a demo so it is awake.

## Regenerate the demo data

```bash
python tools/make_samples.py
```

This rewrites `data/` and `samples/`. Then call `POST /api/reset` so MongoDB picks up the new seed data.

## Troubleshooting

| Message | Fix |
|---|---|
| `The DNS query name does not exist` | The cluster address is a placeholder or a typo. Copy it from Atlas > Connect > Drivers |
| `Authentication failed` | Username or password wrong, or the user belongs to another Atlas project |
| Timeout connecting to MongoDB | Add `0.0.0.0/0` (or your IP) in Atlas > Network Access |
| Scanned invoice goes to review with "OCR is not available" | Install Tesseract or set `TESSERACT_CMD` |
| Frontend shows "Backend not reachable" | Backend not running, or `CORS_ORIGINS` / `VITE_API_BASE` don't match the deployed URLs |
