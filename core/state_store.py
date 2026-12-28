import re, sqlite3
from datetime import datetime
from pathlib import Path

DRAFT_STATES = {"DRAFT", "TERVEZET_EGYEZTETES", "TORVENYJAVASLAT", "UPCOMING", "PROCEEDING"}
ENACTED_STATES = {"ENACTED", "KIHIRDETVE", "HATALYBA_LEPETT", "COMPLETED", "LEZAJLOTT", "JUDGMENT"}

def infer_stage(doc: dict) -> str:
    explicit = (doc.get("stage") or "").strip().upper()
    if explicit:
        return explicit
    url = (doc.get("url") or "").lower()
    title = (doc.get("title") or "").lower()
    sec = (doc.get("toc_section") or "").lower()
    issue = (doc.get("issue_label") or "").lower()
    if "egyeztetes.kormany.hu" in url:
        return "DRAFT"
    cm = re.search(r"celex:6\d{4}([a-z]{1,2})\d+", f"{url} {title}", re.I)
    if cm:
        code = cm.group(1).upper()
        if code in {"CC", "CN", "CP", "TN", "TP", "CV", "CB", "C"}:
            return "PROCEEDING"
        return "JUDGMENT"
    if any(k in (title + " " + sec + " " + issue) for k in ("tervezet", "proposal", "com-tervezet", "egyeztetés", "jövőbeni")):
        return "DRAFT"
    return "ENACTED"

def init_state_db(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS processed_docs ("
        "doc_hash TEXT PRIMARY KEY, source_level TEXT, processed_at TEXT, "
        "status TEXT DEFAULT 'UNKNOWN', title TEXT DEFAULT '', url TEXT DEFAULT '')"
    )
    cols = {r[1] for r in conn.execute("PRAGMA table_info(processed_docs)").fetchall()}
    for col, col_def in (("status", "TEXT DEFAULT 'UNKNOWN'"), ("title", "TEXT DEFAULT ''"), ("url", "TEXT DEFAULT ''")):
        if col not in cols:
            conn.execute(f"ALTER TABLE processed_docs ADD COLUMN {col} {col_def}")
    conn.commit()
    return conn

def should_process(conn: sqlite3.Connection, doc_hash: str, current_status: str) -> tuple[bool, bool]:
    row = conn.execute("SELECT status FROM processed_docs WHERE doc_hash=?", (doc_hash,)).fetchone()
    if not row:
        return True, False
    prev = (row[0] or "UNKNOWN").upper()
    curr = current_status.upper()
    if prev in DRAFT_STATES and curr in ENACTED_STATES:
        return True, True
    if prev == "UNKNOWN" and curr in ENACTED_STATES:
        return True, False
    return False, False

def mark_processed(conn: sqlite3.Connection, doc_hash: str, source_level: str, status: str, title: str, url: str) -> None:
    conn.execute(
        "INSERT OR REPLACE INTO processed_docs (doc_hash, source_level, processed_at, status, title, url) VALUES (?, ?, ?, ?, ?, ?)",
        (doc_hash, source_level, datetime.now().isoformat(), status.upper(), title[:180], url),
    )
    conn.commit()
