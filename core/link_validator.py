import logging, os, re
from urllib.parse import urlparse
import httpx

logger = logging.getLogger(__name__)
BASE_ALLOWED_DOMAINS = ("magyarkozlony.hu", "njt.hu", "kormany.hu", "eur-lex.europa.eu")
HEADERS = {"User-Agent": "Mozilla/5.0 (compatible; LegalMonitorBot/2.0)"}

def _allowed_domains() -> tuple[str, ...]:
    extra = [d.strip().lower() for d in os.getenv("MUNICIPALITY_DOMAIN", "").split(",") if d.strip()]
    return BASE_ALLOWED_DOMAINS + tuple(extra)

def is_allowed_url(url: str) -> bool:
    try:
        p = urlparse(url)
        host = (p.hostname or "").lower()
        return p.scheme in ("http", "https") and any(host == d or host.endswith(f".{d}") for d in _allowed_domains())
    except Exception:
        return False

def normalize_eurlex_url(url: str, lang: str = "HU") -> str:
    clean = url.replace("/./", "/")
    if "eur-lex.europa.eu" not in clean.lower():
        return clean
    clean = re.sub(r"/legal-content/(?:AUTO|HU|EN)/(?:TXT/)?", f"/legal-content/{lang.upper()}/TXT/", clean, flags=re.I)
    if "/legal-content/" in clean and "/TXT/" not in clean:
        clean = re.sub(r"(/legal-content/[A-Z]{2})/", r"\1/TXT/", clean)
    return clean

def _probe_url(client: httpx.Client, url: str) -> tuple[bool, int]:
    try:
        r = client.head(url, timeout=12.0, follow_redirects=True)
        if r.status_code in (403, 405, 501):
            with client.stream("GET", url, timeout=15.0, follow_redirects=True) as g:
                return (200 <= g.status_code < 400), g.status_code
        return (200 <= r.status_code < 400), r.status_code
    except Exception as exc:
        logger.debug("URL ellenorzesi hiba (%s): %s", url, exc)
        return False, 0

def _try_en_fallback(client: httpx.Client, url: str) -> str | None:
    en_url = normalize_eurlex_url(url, "EN")
    ok_en, _ = _probe_url(client, en_url)
    return en_url if ok_en else None

def validate_url(url: str, preferred_lang: str = "HU", client: httpx.Client | None = None) -> tuple[str | None, bool]:
    if not is_allowed_url(url):
        logger.warning("Tiltott vagy ervenytelen domain: %s", url)
        return None, False
    target = normalize_eurlex_url(url, preferred_lang)
    is_eurlex_hu = "eur-lex.europa.eu" in target.lower() and preferred_lang.upper() == "HU"
    own = client is None
    cli = client or httpx.Client(timeout=15.0, follow_redirects=True, headers=HEADERS)
    try:
        ok, status = _probe_url(cli, target)
        if ok and status != 202 and is_eurlex_hu:
            with cli.stream("GET", target, timeout=15.0, follow_redirects=True) as g:
                body = next(g.iter_text(chunk_size=2500), "").lower()
            if any(m in body for m in ("nem létezik", "does not exist", "not available in the requested language")):
                fb = _try_en_fallback(cli, target)
                if fb:
                    return fb, True
        if not ok and is_eurlex_hu:
            fb = _try_en_fallback(cli, target)
            if fb:
                return fb, True
        if not ok:
            logger.warning("Elerhetetlen link (HTTP %s): %s", status, target)
            return None, False
        return target, True
    finally:
        if own:
            cli.close()
