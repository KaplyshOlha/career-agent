"""Experience bank: load from private Volume (or public sample) and write to Delta.

Per-user banks uploaded through the app live in `user_banks` (user_email, bank JSON);
`read_bank(spark, user_email=...)` prefers that row and falls back to the shared table."""
import json
import os

from .config import REAL_BANK_PATH, SAMPLE_BANK_PATH, table

COLUMNS = [
    "id", "type", "title", "role", "company", "period", "domain",
    "context", "action", "result_metric", "skills", "raw_text", "source",
    "cv_bullet", "pin", "summary", "coursework",
]
LIST_COLUMNS = {"skills", "coursework"}
BOOL_COLUMNS = {"pin", "summary"}


def _default(c: str):
    return [] if c in LIST_COLUMNS else False if c in BOOL_COLUMNS else ""


def load_bank_json(prefer_real: bool = True) -> list[dict]:
    """Load the real bank from the private Volume; fall back to the public sample."""
    use_real = prefer_real and os.path.exists(REAL_BANK_PATH)
    path = REAL_BANK_PATH if use_real else SAMPLE_BANK_PATH
    with open(path, encoding="utf-8") as f:
        items = json.load(f)
    print(f"Loaded {len(items)} items from {'REAL' if use_real else 'SAMPLE'} bank: {path}")
    return normalize(items)


def _as_list(v) -> list:
    if v is None:
        return []
    if isinstance(v, str):
        return [x.strip() for x in v.split(",") if x.strip()]
    return [str(x) for x in list(v) if x is not None]


def normalize(items: list[dict]) -> list[dict]:
    """Keep known columns, fill defaults, coerce list/bool columns, strip whitespace from ids."""
    out = []
    for item in items:
        row = {c: item.get(c, _default(c)) for c in COLUMNS}
        for c in LIST_COLUMNS:
            row[c] = _as_list(row[c])
        for c in BOOL_COLUMNS:
            row[c] = bool(row[c])
        for c in set(COLUMNS) - LIST_COLUMNS - BOOL_COLUMNS:
            row[c] = "" if row[c] is None else str(row[c]).strip()
        out.append(row)
    return out


def problems(items: list[dict]) -> list[str]:
    """Human-readable validation errors (empty list = OK). Used by the app's upload page."""
    if not isinstance(items, list) or not items:
        return ["The bank must be a non-empty JSON array of items"]
    if not all(isinstance(i, dict) for i in items):
        return ["Every item must be a JSON object"]
    errs = []
    ids = [i.get("id") for i in items]
    if not all(ids):
        errs.append(f"{sum(1 for x in ids if not x)} item(s) without an id")
    dupes = sorted({x for x in ids if x and ids.count(x) > 1})
    if dupes:
        errs.append(f"Duplicate ids: {dupes}")
    missing = [i.get("id") for i in items if not i.get("action")]
    if missing:
        errs.append(f"Items without action: {missing}")
    # pin / summary items are inserted by code when the model skips them -> they need a ready bullet
    no_bullet = [i.get("id") for i in items if (i.get("pin") or i.get("summary")) and not i.get("cv_bullet")]
    if no_bullet:
        errs.append(f"pin/summary items need cv_bullet: {no_bullet}")
    too_long = [i.get("id") for i in items if len(i.get("cv_bullet") or "") > 90]
    if too_long:
        errs.append(f"cv_bullet longer than 90 chars (won't fit one line): {too_long}")
    no_cw = [i.get("id") for i in items if i.get("type") == "education" and not i.get("coursework")]
    if no_cw:
        errs.append(f"education items need a coursework list: {no_cw}")
    return errs


def validate(items: list[dict]) -> None:
    errs = problems(items)
    assert not errs, "; ".join(errs)


def write_bank_table(spark, items: list[dict], name: str = "experience_bank") -> str:
    """Overwrite the Delta table with the bank (CDF on, for a future vector index)."""
    validate(items)
    df = spark.createDataFrame(items)
    full = table(name)
    (df.write.mode("overwrite")
       .option("overwriteSchema", "true")
       .saveAsTable(full))
    spark.sql(f"ALTER TABLE {full} SET TBLPROPERTIES (delta.enableChangeDataFeed = true)")
    return full


def read_user_bank(spark, user_email: str) -> list[dict] | None:
    """The bank this user uploaded through the app, or None."""
    t = table("user_banks")
    if not user_email or not spark.catalog.tableExists(t):
        return None
    row = (spark.table(t).where(f"user_email = '{user_email.replace(chr(39), '')}'")
           .select("bank").first())
    return normalize(json.loads(row["bank"])) if row else None


def read_bank(spark, name: str = "experience_bank", user_email: str | None = None) -> list[dict]:
    """User's uploaded bank (if user_email given and uploaded) else the shared Delta table."""
    own = read_user_bank(spark, user_email) if user_email else None
    if own is not None:
        print(f"Using the bank uploaded via the app by {user_email}")
        return own
    return [r.asDict() for r in spark.table(table(name)).collect()]
