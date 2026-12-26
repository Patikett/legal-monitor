import hashlib, logging, time
from datetime import datetime
import feedparser, httpx
from core.filters import is_noise_document
from core.link_validator import HEADERS, validate_url

logger = logging.getLogger(__name__)
FEEDS = [
    ("COM-tervezet (Bizottsági javaslat)", "https://eur-lex.europa.eu/HU/display-feed.rss?rssId=161", "DRAFT"),
    ("EU Hivatalos Lap (L – Kihirdetett jogszabályok)", "https://eur-lex.europa.eu/HU/display-feed.rss?rssId=162", "ENACTED"),
]

def _entry_dt(entry: dict) -> datetime | None:
    st = entry.get("published_parsed") or entry.get("updated_parsed")
    if not st:
        return None
    try:
        return datetime.fromtimestamp(time.mktime(st))
    except Exception:
        return None

def fetch_recent(since_date: datetime, limit: int = 20, lang: str = "HU") -> list[dict]:
    docs, seen = [], set()
    cutoff = since_date.replace(hour=0, minute=0, second=0, microsecond=0)
    per_feed = max(1, (limit + len(FEEDS) - 1) // len(FEEDS))
    with httpx.Client(timeout=15.0, follow_redirects=True, headers=HEADERS) as client:
        for label, feed_url, stage in FEEDS:
            try:
                feed = feedparser.parse(feed_url)
                count = 0
                for entry in feed.entries:
                    edt = _entry_dt(entry)
                    if edt and edt < cutoff:
                        continue
                    title = " ".join((entry.get("title") or "").split())
                    raw_url = entry.get("link", "")
                    if is_noise_document({"source_level": "EU", "title": title, "url": raw_url})[0]:
                        continue
                    valid_url, ok = validate_url(raw_url, preferred_lang=lang, client=client)
                    if not ok or not valid_url or valid_url in seen:
                        continue
                    seen.add(valid_url)
                    summary = " ".join((entry.get("summary") or "").split())
                    pub_iso = edt.strftime("%Y-%m-%d") if edt else ""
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
            except Exception as exc:
                logger.warning("EUR-Lex RSS hiba (%s): %s", label, exc)
            if len(docs) >= limit:
                break
    return docs
