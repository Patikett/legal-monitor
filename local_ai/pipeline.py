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
    "JUDGMENT": "Bírósági ítélet / végzés",
    "PROCEEDING": "Folyamatban lévő eljárás / indítvány",
}

SYS_HU = (
    "Te egy precíz jogi elemző vagy, aki KIZÁRÓLAG MAGYARUL készít tömör, tényszerű összefoglalót. "
    "SZABÁLYOK:\n"
    "1. Ne ismételd meg szóról szóra a címet, és testületi ülésnél ne sorold fel egyenként a napirendi pontokat — 1-2 rövid, kerek magyar mondatban foglald össze a fő témákat!\n"
    "2. SOHA ne találj ki számot, százalékot, dátumot vagy politikai kommentárt, ha nem szerepel szó szerint a SZÖVEG-ben!\n"
    "3. Ha STÁTUSZ = Lezajlott, múlt időben írj. SOHA ne írj URL-t, 'Forrás:' sort, zárójeles megjegyzéseket (pl. '(múlt időben)', '(nincs benne)') vagy angol kódszót.\n"
    "4. A 'Hatálybalépés / Határidő' sort CSAK akkor írd ki, ha a SZÖVEG-ben kifejezetten szerepel a 'lép hatályba', 'hatálybalépés', 'alkalmazandó' vagy 'határidő' kifejezés konkrét dátummal. Ne írd bele a kihirdetés napját, és ne keverj két eltérő dátumot!\n"
    "Kimenet:\n"
    "- **Rövid tartalmi ismertető:** ...\n"
    "- **Hatálybalépés / Határidő:** ... (opcionális)"
)

SYS_HU_EU = (
    "Te egy precíz uniós jogi elemző vagy, aki KIZÁRÓLAG MAGYARUL készít tömör, tényszerű ismertetőt. "
    "SZABÁLYOK:\n"
    "1. KIZÁRÓLAG a CÍM-ben és a SZÖVEG-ben ténylegesen szereplő tényekre, témákra és felekre támaszkodj! SOHA ne találj ki más jogterületet vagy olyan témát, amely nem szerepel a forrásban!\n"
    "2. Ha egy külföldi ország, vállalat vagy szerv neve bizonytalan, hagyd meg eredeti alakban.\n"
    "3. A 'Kulcsszavak' sorba 3-5 olyan magyar kulcsszót írj, amelyek közvetlenül a CÍM és a SZÖVEG tárgyából származnak.\n"
    "4. A 'Rövid tartalmi ismertető' 1-2 tömör, kerek magyar mondat legyen. Ügyelj a pontos döntéstípusra (rendelet, határozat, irányelv, végzés, ítélet, indítvány).\n"
    "5. SOHA ne írj URL-t, 'Forrás:' sort vagy '(nincs benne)' megjegyzést.\n"
    "Kimenet:\n"
    "- **Kulcsszavak:** ...\n"
    "- **Rövid tartalmi ismertető:** ..."
)

TERM_HINTS_EU = [
    (r"\bcircular economy\b", "circular economy = körforgásos gazdaság"),
    (r"\brepealing\b", "repealing = hatályon kívül helyezése"),
    (r"\bwaste electrical and electronic equipment\b|\bWEEE\b", "WEEE = elektromos és elektronikus berendezések hulladékai"),
    (r"\brestrictive measures\b", "restrictive measures = korlátozó intézkedések / szankciók"),
    (r"\bordonnance\b|\bbeschluss\b|\border\b", "Ordonnance / Beschluss / Order = végzés (nem ítélet)"),
    (r"\barrêt\b|\burteil\b|\bjudgment\b", "Arrêt / Urteil / Judgment = ítélet"),
    (r"\bréféré\b|\binterim measures?\b|vorläufigen rechtsschutz", "Référé / interim measures = ideiglenes intézkedés iránti eljárás"),
    (r"agence européenne des produits chimiques|european chemicals agency|europäische chemikalienagentur", "ECHA = Európai Vegyianyag-ügynökség"),
    (r"\beuipo\b|propriété intellectuelle|intellectual property office", "EUIPO = Európai Unió Szellemi Tulajdoni Hivatala"),
    (r"\bbiocid", "produits biocides / biocidal products = biocid termékek"),
    (r"\bpourvoi\b|\bappeal\b|\brechtsmittel\b", "Pourvoi / Appeal = fellebbezés"),
    (r"\bopinion\b|\bconclusions\b|\bschlussanträge\b", "Opinion / Conclusions = főtanácsnoki indítvány"),
    (r"\bpreliminary ruling\b", "preliminary ruling = előzetes döntéshozatal"),
    (r"\bbilateral safeguard clause\b", "bilateral safeguard clause = kétoldalú védzáradék"),
]

TERM_HINTS_HU = [
    (r"\bNEAK\b", "NEAK = Nemzeti Egészségbiztosítási Alapkezelő"),
]

def _build_term_hints(text: str, is_eu: bool) -> str:
    table = TERM_HINTS_EU if is_eu else TERM_HINTS_HU
    hits = [hint for pat, hint in table if re.search(pat, text, re.I)]
    return ("\nRELEVÁNS FORDÍTÁSI / MOZAISZÓ-TÁMPONT:\n- " + "\n- ".join(hits) + "\n") if hits else ""

def _detect_authority_hu(doc: dict) -> str:
    lvl, title, url = doc.get("source_level", ""), doc.get("title", ""), doc.get("url", "")
    if lvl == "LOCAL":
        return f"{os.getenv('MUNICIPALITY_NAME', 'Helyi')} Önkormányzat Képviselő-testülete"
    if lvl == "EU":
        cm = re.search(r"CELEX:6\d{4}([A-Z]{1,2})\d+", f"{url} {title}", re.I)
        head = re.sub(r"^CELEX:[A-Z0-9()_]+:\s*", "", title, flags=re.I)[:110].lower()
        if cm or doc.get("stage") in ("JUDGMENT", "PROCEEDING"):
            code = cm.group(1).upper() if cm else ""
            if code.startswith("T") or "törvényszék" in head:
                return "Európai Unió Törvényszéke"
            if code == "CC" or "főtanácsnok" in head:
                return "Európai Unió Bírósága (Főtanácsnok)"
            return "Európai Unió Bírósága (EUB)"
        if "COM-tervezet" in doc.get("issue_label", "") or re.search(r"CELEX:5\d{4}PC", title, re.I):
            return "Európai Bizottság"
        if "parlament" in head and "tanács" in head:
            return "Európai Parlament és a Tanács"
        if "parlament" in head:
            return "Európai Parlament"
        if "bizottság" in head:
            return "Európai Bizottság"
        return "Az Európai Unió Tanácsa"
    return detect_issuer(title, "HU")

def _clean_llm_body(raw_text: str, doc_date: str = "", source_text: str = "") -> str:
    summary_parts, kw_val, eff_val = [], "", ""
    norm_doc_date = re.sub(r"[\s.-]+", "", doc_date.lower())
    allow_eff = True if not source_text else bool(
        re.search(r"hatályba|hatályos|alkalmazandó|határid[őo]|vélemény\w*", source_text, re.I)
    )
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
            if not allow_eff:
                continue
            cand = eff_m.group(1).strip().strip("*").strip()
            cand = re.sub(
                r"\s*\((?:a\s+kihirdetés[^)]*|kihirdetés[^)]*|a\s+törvény[^)]*|a\s+rendelet[^)]*|az\s+utasítás[^)]*)\)",
                "",
                cand,
                flags=re.I,
            ).strip(" :-")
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
    if eff_val and summary.endswith(eff_val) and len(summary) > len(eff_val) + 15:
        summary = summary[:-len(eff_val)].strip()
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
        return f"Összesen {len(agenda)} napirendi pont. Kiemelt pontok:\n" + "\n".join(agenda[:6])[:900]
    raw_text = doc.get("raw_text", "")
    m = re.search(r"(?:Valós szövegkivonat:|Tartalom:|Leírás:)", raw_text)
    focus = raw_text[m.start():] if m else raw_text
    return focus[:1400]

def _schedule_and_manual_footer() -> str:
    return (
        "\n---\n"
        "## Kézi futtatás és időzítő-átállítás (igény szerint)\n\n"
        "### 1. Kézi ADC-riport (felhős ág, egyedi futtatás)\n"
        "```bash\n"
        "cd ~/Legal-monitor && ./run.sh\n"
        "```\n\n"
        "### 2. Local AI időzítő átállítása (`legal-monitor-local.timer` – heti automatikus futás)\n"
        "```bash\n"
        "sed -i 's|^OnCalendar=.*|OnCalendar=Sun *-*-* 09:30:00|' ~/.config/systemd/user/legal-monitor-local.timer && systemctl --user daemon-reload && systemctl --user restart legal-monitor-local.timer\n"
        "```\n\n"
        "### 3. ADC időzítő átállítása / engedélyezése (`legal-monitor.timer` – alapból kikapcsolva)\n"
        "```bash\n"
        "sed -i 's|^OnCalendar=.*|OnCalendar=Sun *-*-* 18:00:00|' ~/.config/systemd/user/legal-monitor.timer && systemctl --user daemon-reload && systemctl --user enable --now legal-monitor.timer\n"
        "```\n"
    )

def render_local_markdown(period: str, sections: dict[str, list[str]], kozlony_groups: dict[str, dict], model_name: str = OLLAMA_MODEL) -> str:
    loc = sections.get("LOCAL", [])
    other_hu = sections.get("HUNGARY_OTHER", [])
    eu_draft = sections.get("EU_DRAFT", [])
    eu_enacted = sections.get("EU_ENACTED", [])
    eu_judgment = sections.get("EU_JUDGMENT", [])
    eu_proceeding = sections.get("EU_PROCEEDING", [])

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
    eu_total = len(eu_draft) + len(eu_enacted) + len(eu_judgment) + len(eu_proceeding)
    total = len(loc) + hu_total + eu_total
    hu_body = ("\n".join(kozlony_blocks) + ("\n" + "\n".join(other_hu) if other_hu else "")).strip() or "Nincs új tétel."

    eu_parts = []
    if eu_draft:
        eu_parts.append("### Egyeztetés / Tárgyalás alatt (COM-tervezetek)\n" + "\n".join(eu_draft))
    if eu_enacted:
        eu_parts.append("### Kihirdetett jogszabályok (EU Hivatalos Lap L)\n" + "\n".join(eu_enacted))
    if eu_judgment:
        eu_parts.append("### Bírósági ítéletek és végzések (Európai Unió Bírósága)\n" + "\n".join(eu_judgment))
    if eu_proceeding:
        eu_parts.append("### Folyamatban lévő eljárások és főtanácsnoki indítványok\n" + "\n".join(eu_proceeding))
    eu_body = "\n\n".join(eu_parts) if eu_parts else "Nincs új tétel.\n"

    return (
        f"# HETI JOGSZABÁLY- ÉS TERVEZETFIGYELŐ RIPORT (LOKÁLIS AI + RAG)\n"
        f"**Időszak:** {period} | **Modell:** `{model_name}` | **Összes tétel:** {total} "
        f"(Helyi: {len(loc)}, Magyarország: {hu_total}, EU: {eu_total})\n\n"
        f"## I. Helyi Önkormányzat\n" + ("\n".join(loc) or "Nincs új tétel.\n")
        + f"\n## II. Magyarország (Magyar Közlöny lapszám és tartalomjegyzék szerint)\n{hu_body}\n"
        + f"\n## III. Európai Unió (Jogszabályok, tervezetek, ítéletek és eljárások)\n{eu_body}\n"
        + _schedule_and_manual_footer()
    )

def _ask_ollama(client: httpx.Client, prompt: str, sys_prompt: str = SYS_HU) -> str:
    r = client.post(
        OLLAMA_URL,
        json={
            "model": OLLAMA_MODEL, "stream": False, "keep_alive": "10m",
            "options": {"temperature": 0.05, "num_ctx": 2048, "num_predict": 340, "num_thread": NUM_THREAD},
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
    with smtplib.SMTP(host, int(os.getenv("SMTP_PORT", "587")), timeout=30) as s:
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
    eu_lim = limit if limit > 0 else 24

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

    sections = {
        "LOCAL": [], "HUNGARY_OTHER": [],
        "EU_DRAFT": [], "EU_ENACTED": [], "EU_JUDGMENT": [], "EU_PROCEEDING": [],
    }
    kozlony_groups: dict[str, dict] = {}
    completed_docs = []

    with httpx.Client(timeout=300.0) as ollama_client:
        for doc in target_docs:
            authority = _detect_authority_hu(doc)
            stage_hu = STAGE_HU.get(doc["stage"], doc["stage"])
            doc_date = doc.get("issue_date") or doc.get("event_date") or "Folyamatban"
            badge = " [STÁTUSZVÁLTÁS: tervezet/eljárás -> elfogadva]" if doc.get("status_changed") else ""
            focus_text = _extract_focus_text(doc)
            logger.info("Lokalis AI (%s | %s | %s): %s", OLLAMA_MODEL, doc["source_level"], stage_hu, doc["title"][:60])
            hints = _build_term_hints(f"{doc['title']} {focus_text}", is_eu=(doc["source_level"] == "EU"))
            prompt = (
                f"STÁTUSZ: {stage_hu} | DÁTUM: {doc_date}\n"
                f"CÍM: {doc['title'][:220]}\n"
                f"SZÖVEG:\n{focus_text}"
                f"{hints}"
            )
            try:
                sys_p = SYS_HU_EU if doc["source_level"] == "EU" else SYS_HU
                llm_body = _clean_llm_body(
                    _ask_ollama(ollama_client, prompt, sys_p),
                    doc_date=doc_date,
                    source_text=focus_text,
                )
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
                    eu_key = {
                        "DRAFT": "EU_DRAFT",
                        "JUDGMENT": "EU_JUDGMENT",
                        "PROCEEDING": "EU_PROCEEDING",
                    }.get(doc["stage"], "EU_ENACTED")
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
