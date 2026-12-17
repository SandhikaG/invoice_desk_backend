"""MongoDB data layer.

Collections
  vendors          vendor master (seeded from data/vendors.csv on first start; editable in the UI)
  purchase_orders  PO register (seeded from data/purchase_orders.csv). The amount billed is NOT stored here:
                   it is always summed from the approved runs, so it can never drift from the ledger
  settings         buyer company details
  runs             one document per processed invoice: stages, fields, findings, decision, override
  counters         sequence for readable run numbers (#1, #2, ...)
  invoices.files / invoices.chunks   GridFS bucket holding the uploaded PDFs

Set MONGODB_URI to your database (e.g. MongoDB Atlas). For a quick local try-out without a
database, MONGODB_URI=mongomock:// keeps everything in memory (lost on restart).
"""
import csv
import json
import logging
import threading
from datetime import datetime, timezone

import gridfs
from pymongo import ASCENDING, DESCENDING, MongoClient, ReturnDocument

from . import config

log = logging.getLogger("uvicorn.error")
_lock = threading.RLock()
_db = None
_fs = None

NO_ID = {"_id": 0}


def db():
    global _db, _fs
    if _db is None:
        uri = config.MONGODB_URI
        client = None
        if not uri.startswith("mongomock"):
            try:
                client = MongoClient(uri, serverSelectionTimeoutMS=8000)
                client.admin.command("ping")  # fail fast if the URI, password or network access is wrong
            except Exception as e:  # noqa: BLE001 - never let a database problem take the app down
                reason = f"{type(e).__name__}: {str(e)[:300]}"
                config.DB_FALLBACK["reason"] = reason
                log.warning("MongoDB unreachable, running in memory instead. %s", reason)
                client = None
        if client is None:
            import mongomock
            import mongomock.gridfs
            mongomock.gridfs.enable_gridfs_integration()
            client = mongomock.MongoClient()
        _db = client[config.MONGODB_DB]
        _fs = gridfs.GridFS(_db, collection="invoices")
    return _db


def fs():
    db()
    return _fs


# ------------------------------------------------------------------ seeding
def _csv_vendors():
    with open(config.DATA_DIR / "vendors.csv", newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            r["aliases"] = [a.strip() for a in (r.get("aliases") or "").split("|") if a.strip()]
            yield r


def _csv_pos():
    with open(config.DATA_DIR / "purchase_orders.csv", newline="", encoding="utf-8") as f:
        for r in csv.DictReader(f):
            yield dict(po_number=r["po_number"], vendor_id=r["vendor_id"], po_amount=float(r["po_amount"]),
                       gst_rate=float(r["gst_rate"]), po_date=r["po_date"], description=r["description"],
                       opening_billed=float(r.get("billed_to_date") or 0), status=r["status"])


def _seed_reference(d):
    d.vendors.delete_many({})
    d.vendors.insert_many(list(_csv_vendors()))
    d.purchase_orders.delete_many({})
    d.purchase_orders.insert_many(list(_csv_pos()))
    d.settings.replace_one({"_id": "buyer"}, {"_id": "buyer", **json.loads((config.DATA_DIR / "buyer.json").read_text(encoding="utf-8"))},
                           upsert=True)


def init():
    with _lock:
        d = db()
        if d.vendors.count_documents({}) == 0:
            _seed_reference(d)
        d.runs.create_index([("id", ASCENDING)], unique=True)
        d.runs.create_index([("vendor_id", ASCENDING), ("invoice_number_norm", ASCENDING)])
        d.vendors.create_index([("vendor_id", ASCENDING)], unique=True)
        d.purchase_orders.create_index([("po_number", ASCENDING)], unique=True)


def reset():
    """Demo reset: clears runs and files, restores vendors and POs from the CSV seed."""
    with _lock:
        d = db()
        d.runs.delete_many({})
        d["invoices.files"].delete_many({})   # GridFS bucket
        d["invoices.chunks"].delete_many({})
        d.counters.delete_many({})
        _seed_reference(d)


# ------------------------------------------------------------------ reference data
def load_vendors() -> dict:
    return {v["vendor_id"]: v for v in db().vendors.find({}, NO_ID).sort("vendor_id", ASCENDING)}


def load_pos() -> dict:
    return {p["po_number"]: p for p in db().purchase_orders.find({}, NO_ID).sort("po_number", ASCENDING)}


def load_buyer() -> dict:
    b = db().settings.find_one({"_id": "buyer"}) or {}
    b.pop("_id", None)
    return b


def po_billed() -> dict:
    """Billed so far per PO = amount billed before this system (opening_billed) + every approved invoice in
    the runs ledger. Computed on every read, so deleting or overriding a run can never leave a stale balance."""
    out = {p["po_number"]: float(p.get("opening_billed") or 0)
           for p in db().purchase_orders.find({}, {"po_number": 1, "opening_billed": 1})}
    for g in db().runs.aggregate([{"$match": {"billed": 1, "po_number": {"$ne": None}}},
                                  {"$group": {"_id": "$po_number", "amount": {"$sum": "$subtotal"}}}]):
        out[g["_id"]] = round(out.get(g["_id"], 0) + float(g["amount"] or 0), 2)
    return out


def upsert_vendor(v: dict):
    db().vendors.replace_one({"vendor_id": v["vendor_id"]}, v, upsert=True)


def upsert_po(p: dict):
    existing = db().purchase_orders.find_one({"po_number": p["po_number"]}, NO_ID) or {}
    p = {**p, "opening_billed": existing.get("opening_billed", 0)}
    db().purchase_orders.replace_one({"po_number": p["po_number"]}, p, upsert=True)


# ------------------------------------------------------------------ runs
def _next_run_id() -> int:
    c = db().counters.find_one_and_update({"_id": "runs"}, {"$inc": {"seq": 1}}, upsert=True,
                                          return_document=ReturnDocument.AFTER)
    return int(c["seq"])


def create_run(filename: str, data: bytes) -> int:
    with _lock:
        run_id = _next_run_id()
        file_id = fs().put(data, filename=filename, run_id=run_id, content_type="application/pdf")
        db().runs.insert_one(dict(id=run_id, created_at=datetime.now(timezone.utc).isoformat(timespec="seconds"), filename=filename,
                                  file_id=str(file_id), status="running", billed=0))
        return run_id


def get_file(run_id: int) -> bytes | None:
    r = db().runs.find_one({"id": run_id}, {"file_id": 1})
    if not r:
        return None
    from bson import ObjectId
    return fs().get(ObjectId(r["file_id"])).read()


def update_run(run_id: int, **kw):
    if kw:
        # round-trip through JSON so dates and other objects are stored as plain values
        kw = json.loads(json.dumps(kw, default=str))
        db().runs.update_one({"id": run_id}, {"$set": kw})


def _clean(doc):
    # the in-memory fallback (mongomock) can let _id through while another thread writes; never return it
    if doc is not None:
        doc.pop("_id", None)
    return doc


def get_run(run_id: int) -> dict | None:
    return _clean(db().runs.find_one({"id": run_id}, NO_ID))


def list_runs() -> list[dict]:
    return [_clean(r) for r in db().runs.find({}, NO_ID).sort("id", DESCENDING)]


def prior_runs(exclude_id: int) -> list[dict]:
    """Runs that count as 'in the ledger' for duplicate checks: approved or waiting for review."""
    return list(db().runs.find({"id": {"$ne": exclude_id}, "status": "done", "decision": {"$in": ["approve", "review"]}},
                               NO_ID))
