import hashlib, logging, re
from datetime import datetime
import feedparser, httpx
from core.filters import is_noise_document
from core.link_validator import HEADERS, validate_url

logger = logging.getLogger(__name__)
FEEDS = [
    ("COM-tervezet (Bizottsági javaslat)", "https://eur-lex.europa.eu/HU/display-feed.rss?rssId=161", "DRAFT"),
    ("EU Hivatalos Lap (L – Kihirdetett jogszabályok)", "https://eur-lex.europa.eu/HU/display-feed.rss?rssId=162", "ENACTED"),
    ("EU Bíróság (EUB – ítéletek és eljárások)", "https://eur-lex.europa.eu/HU/display-feed.rss?rssId=163", "CASELAW"),
]

EU_MONTHS = {
    "január": 1, "február": 2, "március": 3, "április": 4, "május": 5, "június": 6,
    "július": 7, "augusztus": 8, "szeptember": 9, "október": 10, "november": 11, "december": 12,
    "january": 1, "february": 2, "march": 3, "april": 4, "may": 5, "june": 6,
    "july": 7, "august": 8, "september": 9, "october": 10, "november": 11,
    "janvier": 1, "février": 2, "fevrier": 2, "mars": 3, "avril": 4, "mai": 5, "juin": 6,
    "juillet": 7, "août": 8, "aout": 8, "septembre": 9, "octobre": 10, "novembre": 11, "décembre": 12, "decembre": 12,
    "januar": 1, "februar": 2, "märz": 3, "maerz": 3, "juni": 6, "juli": 7, "oktober": 10, "dezember": 12,
}

def extract_eu_date(text: str) -> str | None:
    low = (text or "").lower()
    m_hu = re.search(r"(20\d{2})\.\s*([a-záéíóöőúüű]+)\s*(\d{1,2})\.?", low)
    if m_hu and m_hu.group(2) in EU_MONTHS:
        try:
            return datetime(int(m_hu.group(1)), EU_MONTHS[m_hu.group(2)], int(m_hu.group(3))).strftime("%Y-%m-%d")
        except ValueError:
            pass
    m_eu = re.search(r"\b(\d{1,2})\.?\s+([a-zäöüéèêáíóúû]+)\s+(20\d{2})\b", low)
    if m_eu and m_eu.group(2) in EU_MONTHS:
        try:
            return datetime(int(m_eu.group(3)), EU_MONTHS[m_eu.group(2)], int(m_eu.group(1))).strftime("%Y-%m-%d")
        except ValueError:
            pass
    return None

def _entry_dt(entry: dict) -> datetime | None:
    st = entry.get("published_parsed") or entry.get("updated_parsed")
    if not st:
        return None
    try:
        return datetime(*st[:6])
    except Exception:
        return None

def classify_caselaw(url: str, title: str) -> tuple[str, str]:
    m = re.search(r"CELEX:6\d{4}([A-Z]{1,2})\d+", f"{url} {title}", re.I)
    code = m.group(1).upper() if m else ""
    if code in {"CJ", "CO", "TJ", "TO", "FJ", "FO"}:
        return "JUDGMENT", "EU Bíróság (EUB – ítélet / végzés)"
    if code in {"CC", "CN", "CP", "TN", "TP", "CV", "CB", "C"}:
        return "PROCEEDING", "EU Bíróság (EUB – folyamatban lévő eljárás / indítvány)"
    tl = title.lower()
    if any(k in tl for k in ("főtanácsnoki indítvány", "előzetes döntéshozatal iránti kérelem", "benyújtott kereset")):
        return "PROCEEDING", "EU Bíróság (EUB – folyamatban lévő eljárás / indítvány)"
    return "JUDGMENT", "EU Bíróság (EUB – ítélet / végzés)"

def fetch_recent(since_date: datetime, limit: int = 24, lang: str = "HU") -> list[dict]:
    docs, seen = [], set()
    cutoff = since_date.replace(hour=0, minute=0, second=0, microsecond=0)
    per_feed = max(1, (limit + len(FEEDS) - 1) // len(FEEDS))
    with httpx.Client(timeout=20.0, follow_redirects=True, headers=HEADERS) as client:
        for base_label, feed_url, feed_stage in FEEDS:
            try:
                resp = client.get(feed_url)
                if resp.status_code >= 400:
                    logger.warning("EUR-Lex RSS HTTP %s (%s)", resp.status_code, feed_url)
                    continue
                feed = feedparser.parse(resp.content)
                res_summaries: dict[str, str] = {}
                base_present: set[str] = set()
                if feed_stage == "CASELAW":
                    for e in feed.entries:
                        cm = re.search(r"(CELEX:6\d{4}[A-Z]{1,2}\d+)(_RES)?", f"{e.get('title', '')} {e.get('link', '')}", re.I)
                        if cm:
                            cid = cm.group(1).upper()
                            if cm.group(2):
                                res_summaries[cid] = " ".join((e.get("summary") or "").split())
                            else:
                                base_present.add(cid)

                count = date_skip = noise_skip = url_skip = res_skip = 0
                for entry in feed.entries:
                    edt = _entry_dt(entry)
                    if edt is not None and edt < cutoff:
                        date_skip += 1
                        continue
                    title = " ".join((entry.get("title") or "").split())
                    raw_url = entry.get("link", "")
                    summary = " ".join((entry.get("summary") or "").split())

                    if feed_stage == "CASELAW":
                        cm = re.search(r"(CELEX:6\d{4}[A-Z]{1,2}\d+)(_RES)?", f"{title} {raw_url}", re.I)
                        if cm:
                            cid = cm.group(1).upper()
                            if cm.group(2) and cid in base_present:
                                res_skip += 1
                                continue
                            if not cm.group(2) and cid in res_summaries and res_summaries[cid] not in summary:
                                summary = f"{summary} {res_summaries[cid]}".strip()

                    if is_noise_document({"source_level": "EU", "title": title, "url": raw_url})[0]:
                        noise_skip += 1
                        continue
                    valid_url, ok = validate_url(raw_url, preferred_lang=lang, client=client)
                    if not ok or not valid_url or valid_url in seen:
                        url_skip += 1
                        continue
                    seen.add(valid_url)
                    if feed_stage == "CASELAW":
                        stage, label = classify_caselaw(valid_url, title)
                    else:
                        stage, label = feed_stage, base_label
                    pub_iso = edt.strftime("%Y-%m-%d") if edt else (extract_eu_date(title) or "")
                    docs.append({
                        "hash": hashlib.sha256(valid_url.encode()).hexdigest(),
                        "source_level": "EU",
                        "stage": stage,
                        "event_date": pub_iso or None,
                        "issue_label": label,
                        "toc_section": label,
                        "url": valid_url,
                        "title": title,
                        "raw_text": f"Forrás: {label}\nCím: {title}\nPublikálva: {pub_iso or entry.get('published', '')}\nLeírás: {summary}",
                    })
                    count += 1
                    if count >= per_feed or len(docs) >= limit:
                        break
                logger.info(
                    "EUR-Lex [%s] HTTP %s | rss=%d | kept=%d | skip(date=%d, noise=%d, url=%d, res_dup=%d)",
                    base_label, resp.status_code, len(feed.entries), count, date_skip, noise_skip, url_skip, res_skip,
                )
            except Exception as exc:
                logger.warning("EUR-Lex RSS hiba (%s): %s", base_label, exc)
            if len(docs) >= limit:
                break
    return docs
