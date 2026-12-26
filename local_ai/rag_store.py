import hashlib, json, logging, math, os, re, sqlite3, sys
from contextlib import closing
from datetime import datetime
from pathlib import Path
import httpx
from pypdf import PdfReader
from core.state_store import infer_stage

logger = logging.getLogger(__name__)
RAG_DB = Path("RAG/legal_rag.sqlite")
ARCHIVE_DIR = Path("RAG/archive")
OLLAMA_BASE = os.getenv("OLLAMA_URL", "http://172.17.0.1:11434/api/chat").split("/api/")[0].rstrip("/")
EMBED_MODEL = os.getenv("OLLAMA_EMBED_MODEL", "nomic-embed-text:latest")

def _init_rag() -> sqlite3.Connection:
    RAG_DB.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(RAG_DB)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS legal_chunks ("
        "chunk_id TEXT PRIMARY KEY, doc_hash TEXT, source_level TEXT, title TEXT, "
        "url TEXT, chunk_text TEXT, embedding TEXT, ingested_at TEXT, status TEXT DEFAULT 'UNKNOWN')"
    )
    cols = {r[1] for r in conn.execute("PRAGMA table_info(legal_chunks)").fetchall()}
    if "status" not in cols:
        conn.execute("ALTER TABLE legal_chunks ADD COLUMN status TEXT DEFAULT 'UNKNOWN'")
    conn.commit()
    return conn

def _archive_doc(doc: dict, status: str) -> None:
    day_dir = ARCHIVE_DIR / datetime.now().strftime("%Y-%m-%d")
    day_dir.mkdir(parents=True, exist_ok=True)
    slug = re.sub(r"[^a-zA-Z0-9_-]+", "_", doc.get("title", "doc"))[:55].strip("_")
    fname = f"{doc.get('source_level', 'DOC')}_{status}_{slug}_{doc['hash'][:8]}.txt"
    content = (
        f"TITLE: {doc.get('title', '')}\n"
        f"LEVEL: {doc.get('source_level', '')} | STATUS: {status}\n"
        f"ISSUE: {doc.get('issue_label', '')} | SECTION: {doc.get('toc_section', '')}\n"
        f"URL: {doc.get('url', '')}\n"
        f"SAVED_AT: {datetime.now().isoformat()}\n\n"
        f"{doc.get('raw_text', '')}\n"
    )
    (day_dir / fname).write_text(content, encoding="utf-8")

def _chunk_text(text: str, size: int = 550, overlap: int = 80) -> list[str]:
    clean = " ".join(text.split())
    if not clean:
        return []
    chunks, start = [], 0
    while start < len(clean):
        chunks.append(clean[start:start + size])
        start += size - overlap
    return chunks[:25]

def _get_embedding(client: httpx.Client, text: str) -> list[float] | None:
    try:
        r = client.post(f"{OLLAMA_BASE}/api/embed", json={"model": EMBED_MODEL, "input": text[:1500]})
        if r.status_code == 200:
            embs = r.json().get("embeddings")
            return embs[0] if embs else None
    except Exception as exc:
        logger.debug("Embedding hiba (%s): %s", EMBED_MODEL, exc)
    return None

def ingest_documents(docs: list[dict]) -> int:
    added_chunks = 0
    with closing(_init_rag()) as conn, httpx.Client(timeout=25.0) as client:
        for d in docs:
            status = d.get("stage") or infer_stage(d)
            existing = conn.execute("SELECT status FROM legal_chunks WHERE doc_hash=? LIMIT 1", (d["hash"],)).fetchone()
            if existing and existing[0] == status:
                continue
            if existing and existing[0] != status:
                conn.execute("DELETE FROM legal_chunks WHERE doc_hash=?", (d["hash"],))
            _archive_doc(d, status)
            chunks = _chunk_text(d["raw_text"]) or [d["title"]]
            for idx, ch in enumerate(chunks):
                cid = f"{d['hash']}_{idx}"
                emb = _get_embedding(client, f"{d['title']}\n{ch}")
                conn.execute(
                    "INSERT OR REPLACE INTO legal_chunks (chunk_id, doc_hash, source_level, title, url, chunk_text, embedding, ingested_at, status) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (cid, d["hash"], d["source_level"], d["title"], d["url"], ch, json.dumps(emb) if emb else None, datetime.now().isoformat(), status),
                )
                added_chunks += 1
        conn.commit()
    logger.info("Chunked RAG & archivum frissitve: +%d uj szelet (%s)", added_chunks, RAG_DB)
    return added_chunks

def ingest_file(filepath: str, source_level: str = "CUSTOM") -> int:
    p = Path(filepath)
    if not p.exists():
        raise FileNotFoundError(f"Nem talalhato fajl: {p}")
    text = (
        "\n".join((page.extract_text() or "") for page in PdfReader(p).pages)
        if p.suffix.lower() == ".pdf"
        else p.read_text(encoding="utf-8", errors="ignore")
    )
    doc_hash = hashlib.sha256(p.read_bytes()).hexdigest()
    return ingest_documents([{"hash": doc_hash, "source_level": source_level, "title": p.name, "url": f"file://{p.name}", "raw_text": text}])

def _cosine(a: list[float], b: list[float]) -> float:
    dot = sum(x * y for x, y in zip(a, b))
    na, nb = math.sqrt(sum(x * x for x in a)), math.sqrt(sum(y * y for y in b))
    return dot / (na * nb) if na and nb else 0.0

def query_rag(query_text: str, top_k: int = 3) -> list[dict]:
    with closing(_init_rag()) as conn, httpx.Client(timeout=25.0) as client:
        q_emb = _get_embedding(client, query_text)
        rows = conn.execute("SELECT source_level, title, url, chunk_text, embedding, status FROM legal_chunks").fetchall()
    if q_emb:
        scored = [(_cosine(q_emb, json.loads(r[4])), r) for r in rows if r[4]]
        scored.sort(key=lambda x: x[0], reverse=True)
        return [{"source_level": r[0], "title": r[1], "url": r[2], "snippet": r[3], "status": r[5], "score": round(sc, 3)} for sc, r in scored[:top_k]]
    return [{"source_level": r[0], "title": r[1], "url": r[2], "snippet": r[3], "status": r[5], "score": 0.0} for r in rows[-top_k:]]

if __name__ == "__main__":
    if len(sys.argv) < 2:
        print("Hasznalat: python -m local_ai.rag_store <fajl_utvonal> [FORRAS_SZINT]")
        sys.exit(1)
    n = ingest_file(sys.argv[1], sys.argv[2] if len(sys.argv) > 2 else "CUSTOM")
    print(f"Kesz! Beindexelt szeletek szama: {n}")
