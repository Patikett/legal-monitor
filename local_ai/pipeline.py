import argparse, logging, os, re, smtplib
from datetime import datetime, timedelta
from email.message import EmailMessage
from pathlib import Path
import httpx
from dotenv import load_dotenv
from core.collectors import eu_lex, hungary, municipality
from core.collectors.hungary import detect_issuer
from core.filters import is_empty_effective_note, is_noise_document, trim_at_word
from core.state_store import infer_stage, init_state_db, mark_processed, should_process
from local_ai.rag_store import ingest_documents

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
logger = logging.getLogger(__name__)
load_dotenv()

LOCAL_DB = Path("db/local_processed.sqlite")
OLLAMA_URL = os.getenv("OLLAMA_URL", "http://172.17.0.1:11434/api/chat")
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "mistral:latest")
NUM_THREAD = int(os.getenv("OLLAMA_NUM_THREAD", "4"))
LOCAL_EMAIL_TO = os.getenv("LOCAL_NOTIFY_EMAIL", "")
OUTPUT_DIR = Path("output")

STAGE_HU = {
    "DRAFT": "Tervezet – Egyeztetés alatt",
    "UPCOMING": "Tervezett (Jövőbeni ülés)",
    "COMPLETED": "Lezajlott",
    "ENACTED": "Kihirdetve",
}

SYS_HU = (
    "Te egy precíz jogi elemző vagy, aki KIZÁRÓLAG MAGYARUL készít tömör, tényszerű összefoglalót. "
    "SZABÁLYOK:\n"
    "1. Ne ismételd meg szóról szóra a címet, és testületi ülésnél ne sorold fel egyenként a napirendi pontokat — 1-2 kerek magyar mondatban foglald össze a fő témákat!\n"
    "2. Ha STÁTUSZ = Lezajlott, múlt időben írj. SOHA ne írj URL-t, 'Forrás:' sort, zárójeles megjegyzéseket (pl. '(múlt időben)', '(nincs benne)') vagy angol kódszót.\n"
    "3. A 'Hatálybalépés / Határidő' sort CSAK akkor írd ki, ha a SZÖVEG a kihirdetés napjától eltérő konkrét hatálybalépési dátumot vagy beadási határidőt tartalmaz; különben hagyd el!\n"
    "Kimenet:\n"
    "- **Rövid tartalmi ismertető:** ...\n"
    "- **Hatálybalépés / Határidő:** ... (opcionális)"
)

SYS_HU_EU = (
    "Te egy precíz uniós jogi elemző vagy, aki KIZÁRÓLAG MAGYARUL készít tömör, kulcsszavakban gazdag ismertetőt. "
    "Szószedet: 'circular economy' = körforgásos gazdaság; 'repealing' = hatályon kívül helyezése; "
    "'waste electrical and electronic equipment' = elektronikai hulladék (WEEE); 'restrictive measures' = szankciók / korlátozó intézkedések. "
    "SZABÁLYOK:\n"
    "1. SOHA ne találj ki ország- vagy intézménynevet! Ha egy külföldi ország/szerv neve bizonytalan, hagyd meg eredeti alakban.\n"
    "2. Adj meg 4-6 konkrét, kereshető magyar kulcsszót a jogszabály tárgyáról (ágazat, érintett téma, eszköz).\n"
    "3. A tartalmi ismertető 1-2 tömör, kulcsszavakban gazdag, kerek magyar mondat legyen.\n"
    "4. SOHA ne írj URL-t, 'Forrás:' sort vagy '(nincs benne)' megjegyzést.\n"
    "Kimenet:\n"
    "- **Kulcsszavak:** kulcsszó1, kulcsszó2, kulcsszó3, kulcsszó4\n"
    "- **Rövid tartalmi ismertető:** ..."
)

def _detect_authority_hu(doc: dict) -> str:
    lvl, title = doc.get("source_level", ""), doc.get("title", "")
    if lvl == "LOCAL":
        return f"{os.getenv('MUNICIPALITY_NAME', 'Helyi')} Önkormányzat Képviselő-testülete"
    if lvl == "EU":
        if "COM-tervezet" in doc.get("issue_label", "") or re.search(r"CELEX:5\d{4}PC", title, re.I):
            return "Európai Bizottság"
        head = re.sub(r"^CELEX:[A-Z0-9()]+:\s*", "", title, flags=re.I)[:110].lower()
        if "parlament" in head and "tanács" in head:
            return "Európai Parlament és a Tanács"
        if "parlament" in head:
            return "Európai Parlament"
        if "bizottság" in head:
            return "Európai Bizottság"
        return "Az Európai Unió Tanácsa"
    return detect_issuer(title, "HU")

def _clean_llm_body(raw_text: str, doc_date: str = "") -> str:
    summary_parts, kw_val, eff_val = [], "", ""
    norm_doc_date = re.sub(r"[\s.-]+", "", doc_date.lower())
    for ln in raw_text.splitlines():
        s = ln.strip()
        if not s:
            continue
        if re.match(r"^(?:[-*]\s*)?(?:\*\*)?(?:Forrás|Source|URL|Státusz|Benyújtó)\b.*:", s, re.I):
            continue
        if re.match(r"^(?:[-*]\s*)?\*\*Hatálybalép[^:]*$", s, re.I):
            continue
        s = re.sub(r"\s*\[[^\]]*\]\(https?://[^\s)]*\)?", "", s)
        s = re.sub(r"\s*\((?:URL|Forrás|Source|Link):\s*https?://[^\s)]+\)", "", s, flags=re.I)
        s = re.sub(r"\s*\((?:múlt időben|Kihirdetve)\)", "", s, flags=re.I)
        kw_m = re.match(r"^(?:[-*]\s*)?(?:\*\*)?Kulcsszavak\s*:?\s*(?:\*\*)?\s*:?\s*(.*)$", s, re.I)
        if kw_m:
            val = kw_m.group(1).strip().strip("*").strip()
            if len(val) >= 4:
                kw_val = val
            continue
        eff_m = re.match(r"^(?:[-*]\s*)?(?:\*\*)?Hatálybalépés(?:\s*/\s*Határidő)?\s*:?\s*(?:\*\*)?\s*:?\s*(.*)$", s, re.I)
        if eff_m:
            cand = eff_m.group(1).strip().strip("*").strip()
            norm_cand = re.sub(r"[\s.-]+", "", cand.lower())
            if len(cand) >= 6 and not is_empty_effective_note(cand) and norm_cand != norm_doc_date:
                eff_val = cand
            continue
        sum_m = re.match(r"^(?:[-*]\s*)?(?:\*\*)?Rövid tartalmi ismertető\s*:?\s*(?:\*\*)?\s*:?\s*(.*)$", s, re.I)
        if sum_m:
            val = sum_m.group(1).strip().strip("*").strip()
            if val:
                summary_parts.append(val)
        else:
            summary_parts.append(s.lstrip("-* ").strip())
    summary = " ".join(summary_parts).strip()
    summary = re.sub(r"^(?:\*\*)?Rövid tartalmi ismertető:?(?:\*\*)?\s*", "", summary, flags=re.I).strip()
    lines_out = []
    if kw_val:
        lines_out.append(f"- **Kulcsszavak:** {kw_val}")
    lines_out.append(f"- **Rövid tartalmi ismertető:** {summary}")
    if eff_val:
        lines_out.append(f"- **Hatálybalépés / Határidő:** {eff_val}")
    return "\n".join(lines_out)

def _extract_focus_text(doc: dict) -> str:
    agenda = doc.get("agenda_items") or []
    if agenda:
        return f"Összesen {len(agenda)} napirendi pont. Kiemelt pontok:\n" + "\n".join(agenda[:6])[:850]
    raw_text = doc.get("raw_text", "")
    m = re.search(r"(?:Valós szövegkivonat:|Tartalom:|Leírás:)", raw_text)
    focus = raw_text[m.start():] if m else raw_text
    return focus[:1050]

def render_local_markdown(period: str, sections: dict[str, list[str]], kozlony_groups: dict[str, dict], model_name: str = OLLAMA_MODEL) -> str:
    loc = sections.get("LOCAL", [])
    other_hu = sections.get("HUNGARY_OTHER", [])
    eu_draft = sections.get("EU_DRAFT", [])
    eu_enacted = sections.get("EU_ENACTED", [])

    kozlony_blocks = []
    kozlony_item_count = 0
    for issue_label, grp in kozlony_groups.items():
        items_md = grp["items"]
        kozlony_item_count += len(items_md)
        issue_date = grp.get("issue_date") or ""
        date_suffix = f" ({issue_date})" if issue_date else ""
        url = grp.get("url") or ""
        affected = grp.get("affected") or "Érintett hatóságok, vállalkozások és állampolgárok"
        kozlony_blocks.append(
            f"### {issue_label}{date_suffix}\n"
            f"- **Érintett kör / Kibocsátók:** {affected}\n"
            f"- **Forrás:** [{issue_label}]({url})\n\n"
            f"**Tartalomjegyzék szerinti tételek:**\n\n"
            + "\n".join(items_md) + "\n---\n"
        )

    hu_total = kozlony_item_count + len(other_hu)
    eu_total = len(eu_draft) + len(eu_enacted)
    total = len(loc) + hu_total + eu_total
    hu_body = ("\n".join(kozlony_blocks) + ("\n" + "\n".join(other_hu) if other_hu else "")).strip() or "Nincs új tétel."

    eu_parts = []
    if eu_draft:
        eu_parts.append("### Egyeztetés / Tárgyalás alatt (COM-tervezetek)\n" + "\n".join(eu_draft))
    if eu_enacted:
        eu_parts.append("### Kihirdetett jogszabályok (EU Hivatalos Lap L)\n" + "\n".join(eu_enacted))
    eu_body = "\n\n".join(eu_parts) if eu_parts else "Nincs új tétel.\n"

    return (
        f"# HETI JOGSZABÁLY- ÉS TERVEZETFIGYELŐ RIPORT (LOKÁLIS AI + RAG)\n"
        f"**Időszak:** {period} | **Modell:** `{model_name}` | **Összes tétel:** {total} "
        f"(Helyi: {len(loc)}, Magyarország: {hu_total}, EU: {eu_total})\n\n"
        f"## I. Helyi Önkormányzat\n" + ("\n".join(loc) or "Nincs új tétel.\n")
        + f"\n## II. Magyarország (Magyar Közlöny lapszám és tartalomjegyzék szerint)\n{hu_body}\n"
        + f"\n## III. Európai Unió (Kihirdetett szabályozások és tervezetek)\n{eu_body}\n"
    )

def _ask_ollama(client: httpx.Client, prompt: str, sys_prompt: str = SYS_HU) -> str:
    r = client.post(
        OLLAMA_URL,
        json={
            "model": OLLAMA_MODEL, "stream": False, "keep_alive": "10m",
            "options": {"temperature": 0.05, "num_ctx": 2048, "num_predict": 240, "num_thread": NUM_THREAD},
            "messages": [{"role": "system", "content": sys_prompt}, {"role": "user", "content": prompt}],
        },
    )
    r.raise_for_status()
    return r.json()["message"]["content"].strip()

def _send_local_email(subject: str, md_content: str, md_path: Path, dry_run: bool = False) -> None:
    if dry_run:
        logger.info("[DRY-RUN] Lokalis e-mail szimulalva | Targy: %s (%d karakter)", subject, len(md_content))
        return
    host, user, pwd = os.getenv("SMTP_HOST"), os.getenv("SMTP_USER"), os.getenv("SMTP_PASS")
    if not all([host, user, pwd, LOCAL_EMAIL_TO]):
        logger.warning("Hianyzo SMTP vagy LOCAL_NOTIFY_EMAIL beallitas -> lokalis e-mail kihagyva.")
        return
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, user, LOCAL_EMAIL_TO
    msg.set_content(md_content)
    msg.add_attachment(md_path.read_bytes(), maintype="text", subtype="markdown", filename=md_path.name)
    with smtplib.SMTP(host, int(os.getenv("SMTP_PORT", "587"))) as s:
        s.starttls()
        s.login(user, pwd)
        s.send_message(msg)
    logger.info("Lokalis magyar riport elkuldve e-mailben.")

def run_local(limit: int = 0, dry_run: bool = False) -> None:
    conn = init_state_db(LOCAL_DB)
    now = datetime.now()
    since = now - timedelta(days=7)
    sz_lim = limit if limit > 0 else 12
    hu_lim = max(limit * 2, 8) if limit > 0 else 55
    eu_lim = limit if limit > 0 else 20

    sz = municipality.fetch_recent(since, limit=sz_lim, ref_now=now)
    hu = hungary.fetch_recent(since, limit=hu_lim, max_issues=16)
    eu = eu_lex.fetch_recent(since, limit=eu_lim, lang="HU")
    all_docs = [d for d in (sz + hu + eu) if not is_noise_document(d)[0]]
    for d in all_docs:
        d["stage"] = infer_stage(d)
    ingest_documents(all_docs)

    if dry_run:
        target_docs = all_docs
    else:
        target_docs = []
        for d in all_docs:
            proc, changed = should_process(conn, d["hash"], d["stage"])
            if proc:
                d["status_changed"] = changed
                target_docs.append(d)

    if not target_docs:
        logger.info("Nincs uj vagy statuszvaltozott tetel a lokalis riporthoz.")
        conn.close()
        return

    sections = {"LOCAL": [], "HUNGARY_OTHER": [], "EU_DRAFT": [], "EU_ENACTED": []}
    kozlony_groups: dict[str, dict] = {}
    completed_docs = []

    with httpx.Client(timeout=300.0) as ollama_client:
        for doc in target_docs:
            authority = _detect_authority_hu(doc)
            stage_hu = STAGE_HU.get(doc["stage"], doc["stage"])
            doc_date = doc.get("issue_date") or doc.get("event_date") or "Folyamatban"
            badge = " [STÁTUSZVÁLTÁS: tervezet -> kihirdetve]" if doc.get("status_changed") else ""
            logger.info("Lokalis AI (%s | %s | %s): %s", OLLAMA_MODEL, doc["source_level"], stage_hu, doc["title"][:60])
            prompt = (
                f"STÁTUSZ: {stage_hu} | DÁTUM: {doc_date}\n"
                f"CÍM: {doc['title'][:220]}\n"
                f"SZÖVEG:\n{_extract_focus_text(doc)}"
            )
            try:
                sys_p = SYS_HU_EU if doc["source_level"] == "EU" else SYS_HU
                llm_body = _clean_llm_body(_ask_ollama(ollama_client, prompt, sys_p), doc_date=doc_date)
                full_body = (
                    f"- **Státusz és dátum:** {stage_hu} – {doc_date}\n"
                    f"- **Benyújtó / Hatóság:** {authority}\n"
                    f"{llm_body}"
                )
                label = doc.get("issue_label") or "Hivatalos dokumentum"
                title_clean = trim_at_word(doc["title"], 200)
                agenda = doc.get("agenda_items") or []
                agenda_md = ("\n- **Napirendi pontok:**\n" + "\n".join(f"  - {a}" for a in agenda)) if agenda else ""

                if doc["source_level"] == "HUNGARY" and "magyarkozlony.hu" in doc["url"]:
                    grp = kozlony_groups.setdefault(label, {"issue_date": doc.get("issue_date", ""), "url": doc["url"], "items": [], "issuers": []})
                    if authority not in grp["issuers"]:
                        grp["issuers"].append(authority)
                    grp["affected"] = ", ".join(grp["issuers"])
                    idx = len(grp["items"]) + 1
                    grp["items"].append(f"{idx}. **{title_clean}**{badge}\n{full_body}\n")
                elif doc["source_level"] == "LOCAL":
                    sections["LOCAL"].append(f"### {title_clean}{badge}\n{full_body}{agenda_md}\n- **Forrás:** [{label}]({doc['url']})\n")
                elif doc["source_level"] == "EU":
                    eu_key = "EU_DRAFT" if doc["stage"] == "DRAFT" else "EU_ENACTED"
                    sections[eu_key].append(f"#### {title_clean}{badge}\n{full_body}\n- **Forrás:** [{label}]({doc['url']})\n")
                else:
                    sections["HUNGARY_OTHER"].append(f"### {title_clean}{badge}\n{full_body}\n- **Forrás:** [{label}]({doc['url']})\n")
                completed_docs.append(doc)
            except Exception as exc:
                logger.error("Ollama hiba (%s): %s", doc["title"][:40], exc)

    period = f"{since.strftime('%Y.%m.%d.')} – {now.strftime('%Y.%m.%d.')}"
    md = render_local_markdown(period, sections, kozlony_groups, OLLAMA_MODEL)
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
    prefix = "dry_run_local_AI_" if dry_run else "riport_local_AI_"
    out = OUTPUT_DIR / f"{prefix}{now.strftime('%Y-%m-%d')}.md"
    out.write_text(md, encoding="utf-8")
    logger.info("Magyar lokalis riport elkeszult: %s (Tetelek: %d)", out, len(completed_docs))

    if not dry_run:
        for doc in completed_docs:
            mark_processed(conn, doc["hash"], doc["source_level"], doc["stage"], doc["title"], doc["url"])

    _send_local_email(f"Heti Jogszabályfigyelő [Local AI] ({period})", md, out, dry_run=dry_run)
    conn.close()

if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--limit", type=int, default=0)
    p.add_argument("--dry-run", action="store_true")
    args = p.parse_args()
    run_local(args.limit, dry_run=args.dry_run)
