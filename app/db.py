"""SQL access for the Databricks App (runs as the app's service principal via a SQL warehouse)."""
import json
import os
import sys

from databricks import sql
from databricks.sdk.core import Config

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "src"))
from career_agent.bank import normalize  # noqa: E402
from career_agent.config import default_prefs as config_default_prefs, table  # noqa: E402

BANK_TABLE = table("experience_bank")
USER_BANKS_TABLE = table("user_banks")
PREFS_TABLE = table("preferences")
MATCHES_TABLE = table("matches")
VACANCIES_TABLE = table("vacancies")


def _connect():
    cfg = Config()  # picks up the app's service-principal credentials from env
    warehouse_id = os.environ["DATABRICKS_WAREHOUSE_ID"]
    return sql.connect(
        server_hostname=cfg.host,
        http_path=f"/sql/1.0/warehouses/{warehouse_id}",
        credentials_provider=lambda: cfg.authenticate,
    )


def query(statement: str, params: dict | None = None) -> list[dict]:
    with _connect() as conn, conn.cursor() as cur:
        cur.execute(statement, params or {})
        if cur.description is None:
            return []
        cols = [c[0] for c in cur.description]
        return [dict(zip(cols, row)) for row in cur.fetchall()]


def as_list(v) -> list:
    """ARRAY columns arrive as numpy arrays (or JSON strings): never use `v or []` on them."""
    if v is None:
        return []
    if isinstance(v, str):
        try:
            v = json.loads(v)
        except Exception:
            return [v]
    return [str(x) for x in list(v) if x is not None]


def load_shared_bank() -> list[dict]:
    rows = query(f"SELECT * FROM {BANK_TABLE}")
    for r in rows:
        r["skills"] = as_list(r.get("skills"))
        if "coursework" in r:
            r["coursework"] = as_list(r.get("coursework"))
    return rows


def get_user_bank(user_email: str) -> dict | None:
    """{'items': [...], 'updated_at': ...} if this user uploaded a bank, else None
    (also None if the user_banks table doesn't exist yet)."""
    try:
        rows = query(f"SELECT bank, updated_at FROM {USER_BANKS_TABLE} WHERE user_email = :email",
                     {"email": user_email})
    except Exception:
        return None
    if not rows:
        return None
    return {"items": normalize(json.loads(rows[0]["bank"])), "updated_at": rows[0]["updated_at"]}


def load_bank(user_email: str) -> tuple[list[dict], str]:
    """(items, source): the user's own uploaded bank, else the shared experience_bank table."""
    own = get_user_bank(user_email)
    if own:
        return own["items"], "uploaded"
    return load_shared_bank(), "shared"


def save_user_bank(user_email: str, items: list[dict]) -> None:
    query(
        f"""MERGE INTO {USER_BANKS_TABLE} t
            USING (SELECT :email AS user_email, :bank AS bank) s
            ON t.user_email = s.user_email
            WHEN MATCHED THEN UPDATE SET bank = s.bank, updated_at = current_timestamp()
            WHEN NOT MATCHED THEN INSERT (user_email, bank, updated_at)
                                  VALUES (s.user_email, s.bank, current_timestamp())""",
        {"email": user_email, "bank": json.dumps(items, ensure_ascii=False)},
    )


def delete_user_bank(user_email: str) -> None:
    query(f"DELETE FROM {USER_BANKS_TABLE} WHERE user_email = :email", {"email": user_email})


# ---------------------------------------------------------------- preferences --
DEFAULT_PREFS = {
    "target_roles": [], "level": [], "remote": True, "cities": [], "min_salary_usd": None,
    "stop_words": [], "excluded_industries": [], "languages": [],
    "telegram_chat_id": "", "llm_provider": "databricks", "llm_model": "",
}


def default_prefs() -> dict:
    return {**DEFAULT_PREFS, **config_default_prefs()}


def get_prefs(user_email: str) -> dict:
    rows = query(f"SELECT prefs FROM {PREFS_TABLE} WHERE user_email = :email", {"email": user_email})
    if not rows:
        return default_prefs()
    return {**DEFAULT_PREFS, **json.loads(rows[0]["prefs"])}


def save_prefs(user_email: str, prefs: dict) -> None:
    query(
        f"""MERGE INTO {PREFS_TABLE} t
            USING (SELECT :email AS user_email, :prefs AS prefs) s
            ON t.user_email = s.user_email
            WHEN MATCHED THEN UPDATE SET prefs = s.prefs, updated_at = current_timestamp()
            WHEN NOT MATCHED THEN INSERT (user_email, prefs, updated_at)
                                  VALUES (s.user_email, s.prefs, current_timestamp())""",
        {"email": user_email, "prefs": json.dumps(prefs, ensure_ascii=False)},
    )


# -------------------------------------------------------------------- matches --
def load_matches(user_email: str, limit: int = 100) -> list[dict] | None:
    """Scored vacancies for this user (written by notebooks/04_find_vacancies).
    None if the table doesn't exist yet / no access."""
    try:
        rows = query(
            f"""SELECT m.score, m.title, m.company, m.location, m.source, m.reason, m.matched, m.gaps,
                       m.url, m.published, m.scored_at, v.description
                FROM {MATCHES_TABLE} m LEFT JOIN {VACANCIES_TABLE} v ON v.url = m.url
                WHERE m.user_email = :email
                ORDER BY m.scored_at DESC, m.score DESC LIMIT {int(limit)}""",
            {"email": user_email})
    except Exception:
        try:  # vacancies table missing -> matches still work, just without the full text
            rows = query(
                f"""SELECT score, title, company, location, source, reason, matched, gaps, url, published, scored_at
                    FROM {MATCHES_TABLE} WHERE user_email = :email
                    ORDER BY scored_at DESC, score DESC LIMIT {int(limit)}""",
                {"email": user_email})
        except Exception:
            return None
    for r in rows:
        r["matched"], r["gaps"] = as_list(r.get("matched")), as_list(r.get("gaps"))
        r["score"] = int(r.get("score") or 0)
    return rows
