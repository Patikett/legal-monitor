import hashlib, io, logging, os, re
from datetime import datetime, timedelta
from urllib.parse import urljoin
import httpx
from bs4 import BeautifulSoup
from pypdf import PdfReader
from core.collectors.hungary import parse_hu_date
from core.filters import trim_at_word
from core.link_validator import HEADERS, is_allowed_url, validate_url

logger = logging.getLogger(__name__)

def _extract_pdf_snippet(client: httpx.Client, url: str) -> str:
    if not is_allowed_url(url):
        return ""
    try:
        r = client.get(url, timeout=15.0)
        r.raise_for_status()
        if "pdf" not in r.headers.get("content-type", "").lower() and not r.content.startswith(b"%PDF"):
            return ""
        reader = PdfReader(io.BytesIO(r.content))
        return "\n".join((p.extract_text() or "") for p in reader.pages[:2])[:2500].strip()
    except Exception:
        return ""

def _is_doc_link(href: str) -> bool:
    h = href.lower()
    return any(k in h for k in [".pdf", "wp-content/uploads", "njt.hu", "eloterjesztes", "letoltes"])

def _extract_area_text(area: BeautifulSoup, max_chars: int = 14000) -> str:
    raw = area.get_text("\n", strip=True)
    lines = [" ".join(l.split()) for l in raw.splitlines() if l.strip()]
    return "\n".join(lines)[:max_chars].strip()

def extract_consultation_deadline(text: str) -> datetime | None:
    m = re.search(r"(?:határid[őo]|vélemény\w*|beküld\w*)[^.\n]{0,90}", text, re.I)
    if m:
        dt = parse_hu_date(m.group(0))
        if dt:
            return dt
    return parse_hu_date(text)

def extract_agenda_items(text: str) -> list[str]:
    marker = re.search(r"napirendje", text, re.I)
    body = text[marker.end():] if marker else text
    lines = [" ".join(l.split()) for l in body.splitlines() if l.strip()]
    items, seen, i, prev_num, urgent_mode = [], set(), 0, None, False
    while i < len(lines):
        line = lines[i]
        if re.search(r"sürgősségi\s+indítványok", line, re.I):
            urgent_mode = True
            i += 1
            continue
        if re.match(r"^(Típusa|Előterjesztő|Előkészítő|Megnézem|Letöltés|Meghívó)\b", line, re.I):
            i += 1
            continue
        if re.match(r"^\d{1,2}\.$", line) and i + 1 < len(lines):
            cand = f"{line} {lines[i + 1]}"
            i += 2
        elif re.match(r"^\d{1,2}\.\s+.+", line):
            cand = line
            i += 1
        else:
            i += 1
            continue
        cand = re.sub(r"\s*(?:Típusa|Előterjesztő|Előkészítő):.*$", "", cand).strip(" -–")
        if len(cand) >= 12 and not re.match(r"^\d{1,2}\.\s*(?:§|bek\.|pont)", cand):
            num_m = re.match(r"^(\d{1,2})\.", cand)
            if num_m:
                num = int(num_m.group(1))
                if prev_num is not None and num < prev_num and num <= 5:
                    urgent_mode = True
                prev_num = num
            if urgent_mode and not re.search(r"sürgősségi", cand, re.I):
                cand = f"Sürgősségi: {cand}"
            key = cand[:45].lower()
            if key not in seen:
                seen.add(key)
                items.append(cand[:450])
    return items[:30]

def classify_meeting_window(meeting_dt: datetime, ref_now: datetime) -> tuple[bool, str]:
    today = ref_now.replace(hour=0, minute=0, second=0, microsecond=0)
    win_start = today - timedelta(days=7)
    win_end = today + timedelta(days=7)
    m_day = meeting_dt.replace(hour=0, minute=0, second=0, microsecond=0)
    if m_day < win_start or m_day > win_end:
        return False, ""
    if m_day < today:
        return True, "COMPLETED"
    return True, "UPCOMING"

def fetch_recent(since_date: datetime, limit: int = 12, ref_now: datetime | None = None) -> list[dict]:
    now = ref_now or datetime.now()
    today = now.replace(hour=0, minute=0, second=0, microsecond=0)
    name = os.getenv("MUNICIPALITY_NAME", "Helyi Önkormányzat").strip()
    consult_url = os.getenv("MUNICIPALITY_CONSULT_URL", "").strip()
    decrees_tpl = os.getenv("MUNICIPALITY_DECREES_URL_TEMPLATE", "").strip()
    meetings_url = os.getenv("MUNICIPALITY_MEETINGS_URL", "").strip()
    if not any([consult_url, decrees_tpl, meetings_url]):
        return []

    year = now.year
    rendelet_url = decrees_tpl.format(year=year) if decrees_tpl else ""
    docs, seen = [], set()

    with httpx.Client(timeout=20.0, follow_redirects=True, headers=HEADERS) as client:
        # 1. Tarsadalmi egyeztetesek (hatarido-tudatos statusz)
        if consult_url and is_allowed_url(consult_url):
            try:
                resp = client.get(consult_url)
                if resp.status_code == 200:
                    soup = BeautifulSoup(resp.text, "html.parser")
                    area = soup.select_one("main, article, .entry-content") or soup
                    ctext = _extract_area_text(area, 4000)
                    cm = re.search(r"társadalmi\s+vitára\s+bocsátott\s+rendelettervezet", ctext, re.I)
                    if cm:
                        ctext = ctext[cm.start():]
                    dl_dt = extract_consultation_deadline(ctext)
                    dl_iso = dl_dt.strftime("%Y-%m-%d") if dl_dt else None
                    is_expired = bool(dl_dt and dl_dt.replace(hour=0, minute=0, second=0, microsecond=0) < today)
                    too_old = bool(dl_dt and (today - dl_dt.replace(hour=0, minute=0, second=0, microsecond=0)).days > 7)
                    if too_old:
                        logger.info("Lejart onkormanyzati egyeztetes kihagyva (>7 nap): %s", dl_iso)
                    elif any(k in ctext.lower() for k in ("rendelettervezet", "véleményez", "egyeztetés", "határidő")):
                        seen.add(consult_url)
                        status_tag = "LEJÁRT HATÁRIDŐ" if is_expired else "AKTÍV"
                        stage = "COMPLETED" if is_expired else "DRAFT"
                        docs.append({
                            "hash": hashlib.sha256(f"{consult_url}#{ctext[:180]}#{stage}".encode()).hexdigest(),
                            "source_level": "LOCAL",
                            "stage": stage,
                            "event_date": dl_iso,
                            "issue_label": f"{name} – Társadalmi egyeztetés ({status_tag})",
                            "toc_section": "Társadalmi vitára bocsátott rendelettervezetek",
                            "url": consult_url,
                            "title": f"{name}: Társadalmi vitára bocsátott rendelettervezetek",
                            "raw_text": f"Önkormányzati társadalmi egyeztetés ({status_tag}, {name})\nVéleményezési határidő: {dl_iso or 'lásd a szövegben'}\nLink: {consult_url}\nTartalom:\n{ctext}",
                        })
            except Exception as exc:
                logger.warning("Onkormanyzati tarsadalmi egyeztetes hiba: %s", exc)

        # 2. Aktualis evi rendeletek
        if rendelet_url and is_allowed_url(rendelet_url):
            try:
                resp = client.get(rendelet_url)
                if resp.status_code == 200:
                    soup = BeautifulSoup(resp.text, "html.parser")
                    container = soup.select_one("main, article, .entry-content") or soup
                    added = 0
                    for a in container.select("a[href]"):
                        href, title = a.get("href", ""), a.get_text(" ", strip=True)
                        if not href or len(title) < 6 or not _is_doc_link(href):
                            continue
                        url = urljoin(rendelet_url, href)
                        valid_url, ok = validate_url(url, client=client)
                        if not ok or not valid_url or valid_url in seen:
                            continue
                        seen.add(valid_url)
                        snippet = _extract_pdf_snippet(client, valid_url) if ".pdf" in valid_url.lower() else ""
                        docs.append({
                            "hash": hashlib.sha256(valid_url.encode()).hexdigest(),
                            "source_level": "LOCAL",
                            "stage": "ENACTED",
                            "issue_label": f"{name} {year}. évi rendelet",
                            "toc_section": "Önkormányzati rendeletek",
                            "url": valid_url,
                            "title": trim_at_word(title, 180),
                            "raw_text": f"{name} {year}. évi önkormányzati rendelet: {title}\nLink: {valid_url}\nKivonat:\n{snippet or title}",
                        })
                        added += 1
                        if added >= 2 or len(docs) >= limit:
                            break
            except Exception as exc:
                logger.warning("Onkormanyzati rendeletek hiba: %s", exc)

        # 3. Testuleti ulesek szigoruan [-7 nap, +7 nap] ablakban
        if meetings_url and is_allowed_url(meetings_url):
            try:
                resp = client.get(meetings_url)
                if resp.status_code == 200:
                    soup = BeautifulSoup(resp.text, "html.parser")
                    meeting_links = []
                    for a in soup.select("a[href*='ules']"):
                        href, title = a.get("href", ""), a.get_text(" ", strip=True)
                        url = urljoin(meetings_url, href)
                        if url not in seen and url != meetings_url and len(title) >= 10 and is_allowed_url(url):
                            seen.add(url)
                            meeting_links.append((url, title))
                        if len(meeting_links) >= 6:
                            break

                    for m_url, m_title in meeting_links:
                        if len(docs) >= limit:
                            break
                        m_dt = parse_hu_date(m_title)
                        if not m_dt:
                            continue
                        in_window, stage = classify_meeting_window(m_dt, now)
                        if not in_window:
                            logger.info("Testuleti ules a [-7,+7] ablakon kivul kihagyva: %s", m_title)
                            continue
                        sub = client.get(m_url, timeout=15.0)
                        if sub.status_code != 200:
                            continue
                        sub_soup = BeautifulSoup(sub.text, "html.parser")
                        area = sub_soup.select_one("main, article, .entry-content") or sub_soup
                        full_text = _extract_area_text(area, 14000)
                        agenda_items = extract_agenda_items(full_text)
                        agenda_block = "\n".join(agenda_items) if agenda_items else full_text[:2500]
                        is_completed = stage == "COMPLETED"
                        status_hu = "LEZAJLOTT" if is_completed else "TERVEZETT (Jövőbeni ülés)"
                        title_suffix = "Lezajlott ülés beszámolója és napirendje" if is_completed else "Tervezett napirend"
                        docs.append({
                            "hash": hashlib.sha256(f"{m_url}#{stage}#{len(agenda_items)}".encode()).hexdigest(),
                            "source_level": "LOCAL",
                            "stage": stage,
                            "event_date": m_dt.strftime("%Y-%m-%d"),
                            "issue_label": f"{m_title[:65]} ({status_hu})",
                            "toc_section": status_hu,
                            "url": m_url,
                            "title": trim_at_word(f"{m_title} – {title_suffix}", 180),
                            "agenda_items": agenda_items,
                            "raw_text": (
                                f"{name} képviselő-testületi ülés ({status_hu}): {m_title}\n"
                                f"Ülés dátuma: {m_dt.strftime('%Y-%m-%d')}\nLink: {m_url}\n"
                                f"Tételes napirendi pontok ({len(agenda_items)} db):\n{agenda_block}"
                            ),
                        })
            except Exception as exc:
                logger.warning("Onkormanyzati testuleti ulesek hiba: %s", exc)
    return docs
