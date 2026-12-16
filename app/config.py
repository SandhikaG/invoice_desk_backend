"""Every setting in one place. Values come from environment variables or a .env file in backend/.

Nothing here is required: without an API key the rules parser extracts fields, and without
MONGODB_URI an in-memory database is used.
"""
import os
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]          # backend/

try:  # optional .env support
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
except ImportError:
    pass

DATA_DIR = Path(os.getenv("DATA_DIR", ROOT / "data"))      # CSV seed for vendors and POs
SAMPLES_DIR = ROOT / "samples"
TMP_DIR = Path(os.getenv("TMP_DIR", ROOT / "tmp"))          # scratch copy of a PDF while it is processed

# ---------------------------------------------------------------- business rules
# PO tolerance: invoice may exceed the PO's remaining balance by up to
# TOLERANCE_PCT of the PO value or TOLERANCE_ABS rupees, whichever is lower.
TOLERANCE_PCT = float(os.getenv("TOLERANCE_PCT", "1.0"))
TOLERANCE_ABS = float(os.getenv("TOLERANCE_ABS", "5000"))
ROUNDING = 1.0                                       # INR allowed for rounding in maths checks
MIN_CONFIDENCE = float(os.getenv("MIN_CONFIDENCE", "0.8"))   # below this, a field never auto-approves
NEAR_DUP_DAYS = int(os.getenv("NEAR_DUP_DAYS", "7"))         # same vendor + amount within N days

# ---------------------------------------------------------------- display
STAGE_DELAY_MS = int(os.getenv("STAGE_DELAY_MS", "450"))     # pacing for the live view; 0 = full speed
OCR_DPI = int(os.getenv("OCR_DPI", "250"))  # page render resolution for OCR
RESET_PIN = os.getenv("RESET_PIN", "").strip()  # if set, "Reset demo" asks for this PIN

# ---------------------------------------------------------------- database
# Your MongoDB connection string, e.g. from MongoDB Atlas:
#   mongodb+srv://USER:PASSWORD@cluster0.xxxxx.mongodb.net/?retryWrites=true&w=majority
# Left empty, the app uses an in-memory database (fine for a quick try, cleared on restart).
# Either paste the full string as MONGODB_URI, or fill MONGODB_HOST + MONGODB_USERNAME + MONGODB_PASSWORD
# and the string is built for you (special characters in the password are escaped automatically).
from urllib.parse import quote_plus  # noqa: E402

MONGODB_HOST = os.getenv("MONGODB_HOST", "").strip().removeprefix("mongodb+srv://").strip("/")
MONGODB_USERNAME = os.getenv("MONGODB_USERNAME", "").strip()
MONGODB_PASSWORD = os.getenv("MONGODB_PASSWORD", "").strip()
_uri = os.getenv("MONGODB_URI", "").strip()
if not _uri and MONGODB_HOST and MONGODB_USERNAME:
    _uri = (f"mongodb+srv://{quote_plus(MONGODB_USERNAME)}:{quote_plus(MONGODB_PASSWORD)}@{MONGODB_HOST}"
            "/?retryWrites=true&w=majority")
MONGODB_URI = _uri or "mongomock://"
MONGODB_DB = os.getenv("MONGODB_DB", "invoice_desk")

# Set by store.py if MongoDB could not be reached at startup (the app then runs in memory instead of crashing).
DB_FALLBACK = {"reason": None}


def database_label() -> str:
    if DB_FALLBACK["reason"]:
        return "In-memory (MongoDB unreachable)"
    return "In-memory (set MONGODB_URI)" if MONGODB_URI.startswith("mongomock") else f"MongoDB ({MONGODB_DB})"


# ---------------------------------------------------------------- AI extraction (optional)
# With an Anthropic key, Claude reads the invoices. Without one, the built-in rules parser does.
ANTHROPIC_API_KEY = os.getenv("ANTHROPIC_API_KEY", "").strip()
CLAUDE_MODEL = os.getenv("CLAUDE_MODEL", "claude-sonnet-5-5")


def llm_provider() -> tuple[str, str] | None:
    return ("anthropic", CLAUDE_MODEL) if ANTHROPIC_API_KEY else None


# ---------------------------------------------------------------- OCR
# On Windows, point this at tesseract.exe if it is not on PATH,
# e.g. C:\Program Files\Tesseract-OCR\tesseract.exe
TESSERACT_CMD = os.getenv("TESSERACT_CMD", "")

# ---------------------------------------------------------------- API
# Only needed when the frontend is hosted on a different domain from the backend.
CORS_ORIGINS = [o.strip() for o in os.getenv("CORS_ORIGINS", "*").split(",") if o.strip()]
