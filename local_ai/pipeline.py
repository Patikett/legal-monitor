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

def _schedule_and_manual_footer() -> str:
    return (
        "
---
"
        "## Kézi futtatás és időzítő-átállítás (igény szerint)

"
        "### 1. Kézi ADC-riport (felhős ág, egyedi futtatás)
"
        "```bash
"
        "cd ~/Legal-monitor && ./run.sh
"
        "```

"
        "### 2. Local AI időzítő átállítása (`legal-monitor-local.timer` – heti automatikus futás)
"
        "```bash
"
        "sed -i 's|^OnCalendar=.*|OnCalendar=Sun *-*-* 09:30:00|' ~/.config/systemd/user/legal-monitor-local.timer && systemctl --user daemon-reload && systemctl --user restart legal-monitor-local.timer
"
        "```

"
        "### 3. ADC időzítő átállítása / engedélyezése (`legal-monitor.timer` – alapból kikapcsolva)
"
        "```bash
"
        "sed -i 's|^OnCalendar=.*|OnCalendar=Sun *-*-* 18:00:00|' ~/.config/systemd/user/legal-monitor.timer && systemctl --user daemon-reload && systemctl --user enable --now legal-monitor.timer
"
        "```
"
    )

