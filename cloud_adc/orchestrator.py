import argparse, asyncio, json, logging, os
from collections import defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any
import httpx
from dotenv import load_dotenv
from google import genai
from google.genai import types
from pydantic import BaseModel, Field
from tenacity import retry, stop_after_attempt, wait_exponential

from cloud_adc.agents.prompts import CLASSIFIER_PROMPT, COLLECTOR_PROMPT, LEGAL_ANALYST_PROMPT
from cloud_adc.agents.schemas import ClassifierOutput, CollectorOutput, LegalAnalystOutput
from cloud_adc.delivery import send_email_notification
from core.collectors import eu_lex, hungary, municipality
from core.filters import is_empty_effective_note, is_noise_document, trim_at_word
from core.state_store import infer_stage, init_state_db, mark_processed, should_process

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)
load_dotenv()

DB_PATH, OUTPUT_DIR, WATCHLIST_PATH = Path("db/processed.sqlite"), Path("output"), Path("watchlist.txt")
MODEL_FAST = os.getenv("GEMINI_MODEL_FAST", "gemini-3.5-flash-lite")
MODEL_MAIN = os.getenv("GEMINI_MODEL_MAIN", "gemini-3.8-flash")
OLLAMA_URL = os.getenv("OLLAMA_URL", "http://172.17.0.1:11434/api/chat")
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "mistral:latest")
MAX_CONCURRENCY = int(os.getenv("MAX_CONCURRENCY", "5"))

STATUS_LABELS = {
    "TERVEZET_EGYEZTETES": "TERVEZET – Egyeztetés alatt",
    "TORVENYJAVASLAT": "TÖRVÉNYJAVASLAT",
    "KIHIRDETVE": "KIHIRDETVE",
    "HATALYBA_LEPETT": "HATÁLYBA LÉPETT",
    "LEZAJLOTT": "LEZAJLOTT",
    "COMPLETED": "LEZAJLOTT",
    "UPCOMING": "TERVEZETT (Jövőbeni ülés)",
    "DRAFT": "TERVEZET – Egyeztetés alatt",
    "ENACTED": "KIHIRDETVE",
    "JUDGMENT": "BÍRÓSÁGI ÍTÉLET / VÉGZÉS",
    "PROCEEDING": "FOLYAMATBAN LÉVŐ ELJÁRÁS",
}

HIGHLIGHTS_PROMPT = (
    "Te egy jogi főszerkesztő vagy. A megadott tömörített tételek alapján írj 3-5 pontos, "
    "tényszerű magyar nyelvű 'Heti Kiemelt Összefoglalót' (executive_highlights) a legfontosabb változásokról és határidőkről."
)

class HighlightsOutput(BaseModel):
    executive_highlights: list[str] = Field(min_length=1, max_length=5)

def load_watchlist() -> list[str]:
    if not WATCHLIST_PATH.exists():
        return []
    return [line.strip().lower() for line in WATCHLIST_PATH.read_text(encoding="utf-8").splitlines() if line.strip() and not line.startswith("#")]

@retry(stop=stop_after_attempt(3), wait=wait_exponential(multiplier=2, min=2, max=16), reraise=True)
async def call_agent(client: genai.Client, model: str, system_prompt: str, user_content: str, response_schema: type) -> Any:
    response = await client.aio.models.generate_content(
        model=model, contents=user_content,
        config=types.GenerateContentConfig(system_instruction=system_prompt, response_mime_type="application/json", response_schema=response_schema, temperature=0.1),
    )
    return response_schema.model_validate_json(response.text)

async def ollama_collector_fallback(payload: str) -> CollectorOutput | None:
    try:
        logger.warning("Vertex AI hiba -> Ollama fallback (%s)...", OLLAMA_MODEL)
        async with httpx.AsyncClient(timeout=150.0) as http:
            r = await http.post(OLLAMA_URL, json={
                "model": OLLAMA_MODEL, "format": "json", "stream": False,
                "options": {"num_thread": int(os.getenv("OLLAMA_NUM_THREAD", "4"))},
                "messages": [{"role": "system", "content": COLLECTOR_PROMPT}, {"role": "user", "content": payload}],
            })
            r.raise_for_status()
            return CollectorOutput.model_validate_json(r.json()["message"]["content"])
    except Exception as exc:
        logger.error("Ollama fallback sikertelen: %s", exc)
        return None

async def process_single_document(client: genai.Client, sem: asyncio.Semaphore, raw_doc: dict, watchlist: list[str]) -> dict | None:
    noisy, reason = is_noise_document(raw_doc)
    if noisy:
        logger.info("Eloszurovel kiszurve (%s): %s", raw_doc.get("title", "")[:50], reason)
        return None
    async with sem:
        try:
            payload = json.dumps(raw_doc, ensure_ascii=False)
            try:
                collected: CollectorOutput = await call_agent(client, MODEL_FAST, COLLECTOR_PROMPT, payload, CollectorOutput)
            except Exception:
                collected = await ollama_collector_fallback(payload)
                if not collected:
                    raw_doc["_failed"] = True
                    return None
            if not collected.is_relevant and raw_doc.get("stage") not in ("COMPLETED", "UPCOMING", "JUDGMENT", "PROCEEDING"):
                logger.info("Kiszurve (%s): %s", collected.document_id, collected.exclusion_reason)
                return None
            collected.source_url = raw_doc["url"]

            classified: ClassifierOutput = await call_agent(client, MODEL_MAIN, CLASSIFIER_PROMPT, collected.model_dump_json(), ClassifierOutput)
            analyzed: LegalAnalystOutput = await call_agent(client, MODEL_MAIN, LEGAL_ANALYST_PROMPT, collected.model_dump_json(), LegalAnalystOutput)

            cls_dump = classified.model_dump()
            if raw_doc.get("stage") == "COMPLETED":
                cls_dump["status"] = "LEZAJLOTT"
            elif raw_doc.get("stage") == "UPCOMING":
                cls_dump["status"] = "UPCOMING"
            elif raw_doc.get("stage") in ("JUDGMENT", "PROCEEDING"):
                cls_dump["status"] = raw_doc["stage"]

            haystack = f"{collected.title} {analyzed.summary} {' '.join(classified.tags)}".lower()
            hits = [kw for kw in watchlist if kw in haystack]
            meta = collected.model_dump(exclude={"cleaned_text"})
            meta["issue_label"] = raw_doc.get("issue_label", "")
            meta["issue_date"] = raw_doc.get("issue_date", "")
            meta["issuer_hu"] = raw_doc.get("issuer_hu", "")
            meta["toc_section"] = raw_doc.get("toc_section", "")
            meta["event_date"] = raw_doc.get("event_date") or meta.get("published_date")
            meta["doc_hash"] = raw_doc["hash"]
            meta["status_changed"] = bool(raw_doc.get("status_changed", False))
            meta["agenda_items"] = raw_doc.get("agenda_items", [])
            return {
                "meta": meta,
                "classification": cls_dump,
                "analysis": analyzed.model_dump(),
                "watchlist_hits": hits,
            }
        except Exception as exc:
            raw_doc["_failed"] = True
            logger.error("Hiba a feldolgozaskor (%s): %s", raw_doc.get("url"), exc)
            return None

def _format_standard_item(item: dict) -> str:
    meta, cls, ana = item["meta"], item["classification"], item["analysis"]
    st = STATUS_LABELS.get(cls["status"], cls["status"])
    dt = meta.get("event_date") or meta.get("published_date") or meta.get("effective_date") or meta.get("consultation_deadline") or "Folyamatban"
    chg = " (STÁTUSZVÁLTÁS: korábban tervezet)" if meta.get("status_changed") else ""
    changes = "\n".join(f"  - {c}" for c in ana["key_changes"])
    parties = ", ".join(ana["affected_parties"])
    tags_md = f"- **Kulcsszavak:** {', '.join(cls.get('tags', []))}\n" if cls.get("tags") else ""
    label = meta.get("issue_label") or "Hivatalos dokumentum"
    agenda = meta.get("agenda_items") or []
    agenda_md = "- **Napirendi pontok:**\n" + "\n".join(f"  - {a}" for a in agenda) + "\n" if agenda else ""
    eff_note = ana.get("effective_note")
    eff_md = f"- **Hatály / Határidő:** {eff_note}\n" if not is_empty_effective_note(eff_note) else ""
    return (
        f"**[{st} – {dt}{chg}] {ana['short_title']}**\n"
        f"{tags_md}- **Kivonat:** {ana['summary']}\n"
        f"{agenda_md}"
        f"- **Főbb rendelkezések:**\n{changes}\n"
        f"- **Érintettek:** {parties}\n"
        f"{eff_md}"
        f"- **Forrás:** [{label}]({meta['source_url']})\n"
    )

def _render_kozlony_issue_group(issue_label: str, items: list[dict]) -> str:
    first_meta = items[0]["meta"]
    issue_date = first_meta.get("issue_date") or first_meta.get("published_date") or ""
    date_suffix = f" ({issue_date})" if issue_date else ""
    url = first_meta["source_url"]
    all_parties = []
    for it in items:
        for p in it["analysis"]["affected_parties"]:
            if p and p != "N/A" and p not in all_parties:
                all_parties.append(p)
    parties_str = ", ".join(all_parties[:10]) if all_parties else "Lásd az egyes pontoknál"

    lines = [
        f"### {issue_label}{date_suffix}\n",
        f"- **Érintettek (lapszám szintjén):** {parties_str}",
        f"- **Forrás:** [{issue_label}]({url})\n",
        "**Tartalomjegyzék szerinti tételek:**\n",
    ]
    for idx, it in enumerate(items, 1):
        meta, cls, ana = it["meta"], it["classification"], it["analysis"]
        st = STATUS_LABELS.get(cls["status"], cls["status"])
        submitter = meta.get("issuer_hu") or cls["ministry_category"]
        eff_note = ana.get("effective_note")
        eff_line = f"\n   - **Hatálybalépés:** {eff_note}" if not is_empty_effective_note(eff_note) else ""
        lines.append(
            f"{idx}. **[{st}] {ana['short_title']}**\n"
            f"   - **Benyújtó / Kibocsátó minisztérium:** {submitter}\n"
            f"   - **Rövid tartalmi ismertető:** {ana['summary']}{eff_line}"
        )
    return "\n".join(lines) + "\n"

def render_deterministic_body(valid_items: list[dict]) -> str:
    loc = [i for i in valid_items if i["meta"]["source_level"] == "LOCAL"]
    hu = [i for i in valid_items if i["meta"]["source_level"] == "HUNGARY"]
    eu = [i for i in valid_items if i["meta"]["source_level"] == "EU"]

    parts = ["## I. HELYI ÖNKORMÁNYZATI SZABÁLYOZÁSOK ÉS NAPIRENDEK\n"]
    parts.append("\n".join(_format_standard_item(i) for i in loc) if loc else "Az elmúlt héten nem jelent meg releváns szabályozás vagy tervezet.\n")

    parts.append("\n## II. MAGYARORSZÁG KORMÁNYA ÉS ORSZÁGGYŰLÉS (Lapszám és tartalomjegyzék szerint)\n")
    if not hu:
        parts.append("Az elmúlt héten nem jelent meg releváns szabályozás vagy tervezet.\n")
    else:
        kozlony_by_issue = defaultdict(list)
        other_hu = []
        for it in hu:
            if "magyarkozlony.hu" in it["meta"]["source_url"]:
                kozlony_by_issue[it["meta"].get("issue_label") or "Magyar Közlöny"].append(it)
            else:
                other_hu.append(it)
        for issue_label, group in kozlony_by_issue.items():
            parts.append(_render_kozlony_issue_group(issue_label, group))
        if other_hu:
            parts.append("### Kormányzati társadalmi egyeztetések és tervezetek\n")
            parts.append("\n".join(_format_standard_item(i) for i in other_hu))

    parts.append("\n## III. EURÓPAI UNIÓ (Magyarországra is érvényes szabályozások és tervezetek)\n")
    if not eu:
        parts.append("Az elmúlt héten nem jelent meg releváns szabályozás vagy tervezet.\n")
    else:
        by_min = defaultdict(list)
        for it in eu:
            by_min[it["classification"]["ministry_category"]].append(it)
        for ministry, items in by_min.items():
            parts.append(f"### {ministry}\n")
            parts.append("\n".join(_format_standard_item(i) for i in items))

    return "\n".join(parts).strip()

async def generate_highlights(client: genai.Client, valid_items: list[dict]) -> list[str]:
    compact = [
        {"title": i["analysis"]["short_title"], "impact": i["classification"]["impact_level"], "summary": i["analysis"]["summary"][:220]}
        for i in valid_items
    ]
    try:
        res: HighlightsOutput = await call_agent(client, MODEL_FAST, HIGHLIGHTS_PROMPT, json.dumps(compact, ensure_ascii=False), HighlightsOutput)
        return res.executive_highlights
    except Exception as exc:
        logger.warning("Highlights fallback (%s)", exc)
        return [f"{i['analysis']['short_title']}: {i['analysis']['summary']}" for i in valid_items[:4]]

def build_full_markdown(period_str: str, highlights: list[str], body_md: str, valid_items: list[dict], watchlist_alerts: list[str]) -> str:
    loc_c = sum(1 for i in valid_items if i["meta"]["source_level"] == "LOCAL")
    hu_c = sum(1 for i in valid_items if i["meta"]["source_level"] == "HUNGARY")
    eu_c = sum(1 for i in valid_items if i["meta"]["source_level"] == "EU")
    highlights_md = "\n".join(f"- {h}" for h in highlights)
    wl_md = "## Kiemelt figyelőlista találatok\n" + "\n".join(f"- {a}" for a in watchlist_alerts) + "\n\n" if watchlist_alerts else ""
    header = (
        f"# HETI JOGSZABÁLY- ÉS TERVEZETFIGYELŐ RIPORT\n"
        f"**Időszak:** {period_str} | **Összes tétel:** {len(valid_items)} "
        f"(Helyi: {loc_c}, Magyarország: {hu_c}, EU: {eu_c})\n\n"
        f"{wl_md}## Kiemelt heti összefoglaló\n{highlights_md}\n\n---\n\n"
    )
    return header + body_md + "\n"

async def run_pipeline(dry_run: bool = False, no_ai: bool = False, limit: int | None = None) -> None:
    conn, watchlist = init_state_db(DB_PATH), load_watchlist()
    now = datetime.now()
    since_date = now - timedelta(days=7)

    loc_lim = min(12, limit) if limit else 12
    hu_lim = min(55, limit * 2) if limit else 55
    eu_lim = min(24, limit * 2) if limit else 24

    logger.info("ADC adatgyujtes inditasa (%s ota, no_ai=%s, limit=%s)...", since_date.strftime("%Y-%m-%d"), no_ai, limit)
    loc_docs = municipality.fetch_recent(since_date, limit=loc_lim, ref_now=now)
    hu_docs = hungary.fetch_recent(since_date, limit=hu_lim, max_issues=16)
    eu_docs = eu_lex.fetch_recent(since_date, limit=eu_lim, lang="HU")
    logger.info("Begyujtve -> Helyi: %d | Magyarorszag: %d | EU: %d", len(loc_docs), len(hu_docs), len(eu_docs))

    raw_docs = loc_docs + hu_docs + eu_docs
    for d in raw_docs:
        d["stage"] = infer_stage(d)
    try:
        from local_ai.rag_store import ingest_documents
        ingest_documents(raw_docs)
    except Exception as exc:
        logger.debug("Optionalis RAG mentes kihagyva: %s", exc)

    if dry_run or no_ai:
        new_docs = raw_docs
    else:
        new_docs = []
        for d in raw_docs:
            proc, changed = should_process(conn, d["hash"], d["stage"])
            if proc:
                d["status_changed"] = changed
                new_docs.append(d)

    if not new_docs:
        logger.info("Nincs uj vagy statuszvaltozott tetel. Kilepes.")
        conn.close()
        return

    period_str = f"{since_date.strftime('%Y.%m.%d.')} – {now.strftime('%Y.%m.%d.')}"
    if no_ai:
        valid_items = []
        for d in new_docs:
            if is_noise_document(d)[0]:
                continue
            valid_items.append({
                "meta": {
                    "source_level": d["source_level"], "source_url": d["url"],
                    "issue_label": d.get("issue_label", ""), "issue_date": d.get("issue_date", ""),
                    "issuer_hu": d.get("issuer_hu", ""), "event_date": d.get("event_date"),
                    "published_date": None, "status_changed": False,
                    "doc_hash": d["hash"], "agenda_items": d.get("agenda_items", []),
                },
                "classification": {"status": d["stage"], "ministry_category": d.get("toc_section") or "Egyéb", "impact_level": "KOZEPES"},
                "analysis": {"short_title": trim_at_word(d["title"], 150), "summary": "[NO-AI DRY RUN] " + d["raw_text"][:160].replace("\n", " "), "key_changes": [d.get("toc_section", "Ellenőrzés")], "affected_parties": ["Érintett szereplők"], "effective_note": ""},
                "watchlist_hits": [],
            })
        highlights = [f"[NO-AI 0 Ft TESZT] Összesen {len(valid_items)} validált tétel begyűjtve és ellenőrizve."]
        body_md = render_deterministic_body(valid_items)
        OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
        out_file = OUTPUT_DIR / f"dry_run_ADC_noai_{now.strftime('%Y-%m-%d')}.md"
        out_file.write_text(build_full_markdown(period_str, highlights, body_md, valid_items, []), encoding="utf-8")
        logger.info("0 Ft-os NO-AI riport mentve: %s (Tetelek: %d)", out_file, len(valid_items))
        conn.close()
        return

    client = genai.Client()
    sem = asyncio.Semaphore(MAX_CONCURRENCY)
    results = await asyncio.gather(*(process_single_document(client, sem, doc, watchlist) for doc in new_docs))
    valid_items = [i for i in results if i is not None]

    if not valid_items:
        logger.info("Minden tetel ki lett szurve vagy hiba tortent.")
        conn.close()
        return

    watchlist_alerts = [f"**{i['analysis']['short_title']}** ({', '.join(i['watchlist_hits'])})" for i in valid_items if i.get("watchlist_hits")]
    highlights = await generate_highlights(client, valid_items)
    body_md = render_deterministic_body(valid_items)
    full_md = build_full_markdown(period_str, highlights, body_md, valid_items, watchlist_alerts)

    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    out_file = OUTPUT_DIR / f"{'dry_run_ADC_' if dry_run else 'riport_ADC_'}{now.strftime('%Y-%m-%d')}.md"
    out_file.write_text(full_md, encoding="utf-8")
    logger.info("ADC riport mentve: %s (Tetelek: %d, Watchlist: %d)", out_file, len(valid_items), len(watchlist_alerts))

    prefix = "[KIEMELT] " if watchlist_alerts else ""
    doc_title = f"{prefix}Heti Jogszabályfigyelő [ADC] ({period_str})"
    send_email_notification(doc_title, full_md, out_file, dry_run=dry_run)

    if not dry_run:
        valid_by_hash = {i["meta"]["doc_hash"]: i["classification"]["status"] for i in valid_items}
        for d in new_docs:
            if d.get("_failed"):
                logger.warning("Sikertelen tetel kimaradt az allapotbol (ujraproba legkozelebb): %s", d.get("url"))
                continue
            final_status = valid_by_hash.get(d["hash"], d["stage"])
            mark_processed(conn, d["hash"], d["source_level"], final_status, d["title"], d["url"])
    conn.close()

if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--no-ai", action="store_true")
    p.add_argument("--limit", type=int, default=None)
    args = p.parse_args()
    asyncio.run(run_pipeline(dry_run=args.dry_run, no_ai=args.no_ai, limit=args.limit))
