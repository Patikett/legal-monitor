import re

CORRIGENDUM_RE = re.compile(r"(?:R\(\d{2}\)|\bcorrigendum\b|helyesbítés|rectificatif)", re.I)
EU_VALID_CELEX_RE = re.compile(r"CELEX:[356]\d{4}", re.I)
EU_APPOINTMENT_RE = re.compile(
    r"(?:hivatalának\s+betöltéséről|tagja\s+kinevezéséről|póttagja\s+kinevezéséről|"
    r"igazgatótanácsa\s+egy\s+.+?\s+tagja|tanácsadó\s+bizottság\s+egy\s+.+?\s+(?:tagja|póttagja)|"
    r"appointment\s+of\s+a\s+(?:member|alternate\s+member))",
    re.I,
)
EMPTY_EFFECTIVE_RE = re.compile(
    r"(?:lásd\s+a\s+forrásban|nincs\s+megadva|nincs\s+benne|nincs\s+konkrét|"
    r"nem\s+tartalmazza|nem\s+szerepel|nem\s+áll\s+rendelkezésre|nem\s+állapítható\s+meg|"
    r"nem\s+ismert|ismeretlen|^\d{4}$|^n/?a$|^-$|^\.+$)",
    re.I,
)

def trim_at_word(text: str, max_len: int = 180) -> str:
    clean = " ".join((text or "").split())
    if len(clean) <= max_len:
        return clean
    return clean[:max_len].rsplit(" ", 1)[0].rstrip(",;:-") + "..."

def is_empty_effective_note(note: str | None) -> bool:
    clean = " ".join((note or "").split()).strip(" .:-()[]")
    return len(clean) < 4 or bool(EMPTY_EFFECTIVE_RE.search(clean))

def is_noise_document(doc: dict) -> tuple[bool, str]:
    title = (doc.get("title") or "").strip()
    url = (doc.get("url") or "").strip()
    if len(title) < 5:
        return True, "Tul rovid vagy ures cim"
    if doc.get("source_level") == "EU":
        if CORRIGENDUM_RE.search(title) or CORRIGENDUM_RE.search(url):
            return True, "EU formai helyesbites (corrigendum)"
        if EU_APPOINTMENT_RE.search(title):
            return True, "EU egyedi szemelyi kinevezes"
        if not EU_VALID_CELEX_RE.search(f"{url} {title}"):
            return True, "Nem normativ EU jogszabaly, tervezet vagy esetjogi tetel"
    return False, ""
