import hashlib, io, logging, re
from datetime import datetime
import httpx
from bs4 import BeautifulSoup
from pypdf import PdfReader
from core.filters import trim_at_word
from core.link_validator import HEADERS, is_allowed_url, validate_url

logger = logging.getLogger(__name__)

HU_MONTHS = {
    "január": 1, "február": 2, "március": 3, "április": 4,
    "május": 5, "június": 6, "július": 7, "augusztus": 8,
    "szeptember": 9, "október": 10, "november": 11, "december": 12,
}

SECTION_HEADERS = (
    "Törvények", "Kormányrendeletek", "A Kormány rendeletei",
    "A Kormány tagjainak rendeletei", "Miniszteri rendeletek",
    "A Magyar Nemzeti Bank elnökének rendeletei", "Kormányhatározatok",
    "A Kormány határozatai", "Határozatok Tára", "Miniszteri utasítások",
    "Utasítások", "Országgyűlési határozatok",
)

ISSUER_HU_MAP = {
    "AÉM": "Agrár- és Élelmiszergazdasági Minisztérium (AÉM)",
    "AM": "Agrárminisztérium (AM)",
    "BM": "Belügyminisztérium (BM)",
    "OGYM": "Oktatási és Gyermekügyi Minisztérium (OGYM / BM)",
    "EüM": "Egészségügyi Minisztérium (EüM / BM)",
    "ÉKFM": "Élő Környezetért Felelős Minisztérium (ÉKFM)",
    "HM": "Honvédelmi Minisztérium (HM)",
    "KBM": "Közlekedési és Beruházási Minisztérium (KBM)",
    "ÉKM": "Építési és Közlekedési Minisztérium (ÉKM)",
    "NGM": "Nemzetgazdasági Minisztérium (NGM)",
    "IM": "Igazságügyi Minisztérium (IM)",
    "KKM": "Külgazdasági és Külügyminisztérium (KKM)",
    "KIM": "Kulturális és Innovációs Minisztérium (KIM)",
    "EM": "Energiaügyi Minisztérium (EM)",
    "MNB": "Magyar Nemzeti Bank (MNB)",
    "AB": "Alkotmánybíróság (AB)",
    "ME": "Miniszterelnök (ME)",
    "OGY": "Országgyűlés",
    "MEKH": "Magyar Energetikai és Közmű-szabályozási Hivatal (MEKH)",
    "MvM": "Miniszterelnökséget vezető miniszter (MvM)",
    "PM": "Pénzügyminisztérium (PM)",
    "SZCSM": "Szociális és Családügyi Minisztérium (SZCSM)",
    "TKKM": "Tudományos, Kulturális és Közösségi Minisztérium (TKKM)",
    "TTM": "Területfejlesztési és Településügyi Minisztérium (TTM)",
    "VTM": "Vállalkozásfejlesztési és Technológiai Minisztérium (VTM)",
    "NMHH": "Nemzeti Média- és Hírközlési Hatóság (NMHH)",
    "GVH": "Gazdasági Versenyhivatal (GVH)",
    "Korm.": "Magyarország Kormánya",
}

ISSUER_EN_MAP = {
    "AÉM": "Ministry of Agriculture and Food Economy (AÉM)",
    "AM": "Ministry of Agriculture (AM)",
    "BM": "Ministry of Interior (BM)",
    "OGYM": "Ministry of Education and Public Administration (OGYM)",
    "EüM": "Ministry of Health (EüM)",
    "ÉKFM": "Ministry for the Living Environment (ÉKFM)",
    "HM": "Ministry of Defence (HM)",
    "KBM": "Ministry of Transport and Investments (KBM)",
    "ÉKM": "Ministry of Construction and Transport (ÉKM)",
    "NGM": "Ministry for National Economy (NGM)",
    "IM": "Ministry of Justice (IM)",
    "KKM": "Ministry of Foreign Affairs and Trade (KKM)",
    "KIM": "Ministry of Culture and Innovation (KIM)",
    "EM": "Ministry of Energy (EM)",
    "MNB": "Magyar Nemzeti Bank (Central Bank of Hungary)",
    "AB": "Constitutional Court of Hungary (Alkotmánybíróság)",
    "ME": "Prime Minister of Hungary",
    "OGY": "National Assembly of Hungary (Parliament)",
    "MEKH": "Hungarian Energy and Public Utility Regulatory Authority (MEKH)",
    "MvM": "Minister Heading the Prime Minister's Office (MvM)",
    "PM": "Ministry of Finance (PM)",
    "SZCSM": "Ministry of Social and Family Affairs (SZCSM)",
    "TKKM": "Ministry of Science, Culture and Community (TKKM)",
    "TTM": "Ministry of Regional Development and Municipalities (TTM)",
    "VTM": "Ministry of Enterprise Development and Technology (VTM)",
    "NMHH": "National Media and Infocommunications Authority (NMHH)",
    "GVH": "Hungarian Competition Authority (GVH)",
    "Korm.": "Government of Hungary",
}

SPACED_HEADER_RE = re.compile(r"\s*\d*\s*M\s+A\s+G\s+Y\s+A\s+R\s+K\s+Ö\s+Z\s+L\s+Ö\s+N\s+Y.*$", re.I)
BODY_START_RE = re.compile(
    r"^(?:[IVX]+\.\s+)?(?:A\s+Kormány|Az\s+Országgyűlés|A\s+Magyar\s+Nemzeti\s+Bank|"
    r"A[z]?\s+[a-záéíóöőúüű\s-]{2,50}\s+miniszter(?:elnök)?)\s+\d+/\d{4}\.",
    re.I,
)

def detect_issuer(title: str, lang: str = "HU") -> str:
    mp = ISSUER_HU_MAP if lang.upper() == "HU" else ISSUER_EN_MAP
    if re.match(r"^\s*20\d{2}\.\s*évi\s+[IVXLCDM]+\.\s*törvény", title, re.I):
        return mp["OGY"]
    m = re.search(r"\([IVX]+\.\s*\d+\.\)\s*([A-Za-zÁÉÍÓÖŐÚÜŰáéíóöőúüű]+\.?)", title)
    if m and m.group(1) in mp:
        return mp[m.group(1)]
    return mp["Korm."]

def parse_hu_date(text: str) -> datetime | None:
    m = re.search(r"(20\d{2})\.\s*([a-záéíóöőúüű]+)\s*(\d{1,2})(?:\.|-(?:én|án|ig|től|tól|i|je|ja|a|e)\b)", text.lower())
    if not m:
        return None
    month = HU_MONTHS.get(m.group(2))
    if not month:
        return None
    try:
        return datetime(int(m.group(1)), month, int(m.group(3)))
    except ValueError:
        return None

def _priority_rank(item: dict) -> int:
    t, sec = item["title"].lower(), item["section"].lower()
    if any(k in t for k in ("kinevezéséről", "felmentéséről", "megbízásáról", "megbízatása", "lemondásáról", "visszavonásáról", "kitüntetés", "beruházásának kormányzati támogatás", "egyedi támogatás")):
        return 6
    if re.match(r"^\s*20\d{2}\.\s*évi\s+[ivxlcdm]+\.\s*törvény", t):
        return 0
    if "korm. rendelet" in t or "kormányrendelet" in sec or "kormány rendeletei" in sec:
        return 1
    if "rendelet" in t:
        return 2
    if "utasítás" in t:
        return 3
    return 4

def parse_kozlony_toc(toc_text: str, year: int) -> list[dict]:
    issuer_pat = r"(?:Korm\.|MNB|AB|ME|OGY|[A-Za-zÁÉÍÓÖŐÚÜŰáéíóöőúüű]{2,6})(?:\s+[A-ZÁÉÍÓÖŐÚÜŰ]{2,6})?"
    act_re = re.compile(
        rf"^\s*((?:{year}\.\s*évi\s+[IVXLCDM]+\.\s*törvény|"
        rf"\d+/{year}\.\s*\([IVX]+\.\s*\d+\.\)\s*{issuer_pat}\s*(?:rendelet|határozat|utasítás)).*)$"
    )
    inline_split_re = re.compile(
        rf"(?<!szóló)(?<!az)(?<!a)\s+(?=\d+/{year}\.\s*\([IVX]+\.\s*\d+\.\)\s*{issuer_pat}\s*"
        rf"(?:rendelet|határozat|utasítás)(?!\s+(?:módosításáról|kiegészítéséről|egyes))\s+[A-ZÁÉÍÓÖŐÚÜŰ])"
    )
    expanded_lines = []
    for rl in toc_text.splitlines():
        cleaned = SPACED_HEADER_RE.sub("", " ".join(rl.split())).strip()
        if not cleaned:
            continue
        expanded_lines.extend(p.strip() for p in inline_split_re.split(cleaned) if p.strip())

    items, current_section, current = [], "Általános", None
    for line in expanded_lines:
        if BODY_START_RE.match(line):
            break
        matched_sec = next((s for s in SECTION_HEADERS if s.lower() in line.lower() and len(line) <= len(s) + 22), None)
        if matched_sec:
            current_section = matched_sec
            continue
        m = act_re.match(line)
        if m and (re.search(r"§|bekezdés|pontjában|egyetértésben|feladatkörében", line, re.I) or re.match(rf"^{year}\.\s*évi\s+[IVXLCDM]+\.\s*törvény\s+(?:hatálybalépésével|végrehajtásáról|módosításáról\s+szóló)", line, re.I)):
            m = None
        if m:
            if current:
                items.append(current)
            title = re.sub(r"\s+\d{3,5}$", "", m.group(1)).strip()
            id_m = re.match(
                rf"^({year}\.\s*évi\s+[IVXLCDM]+\.\s*törvény|"
                rf"\d+/{year}\.\s*\([IVX]+\.\s*\d+\.\)\s*{issuer_pat}\s*(?:rendelet|határozat|utasítás))",
                title,
            )
            current = {"act_id": id_m.group(1) if id_m else title[:35], "section": current_section, "title": title}
        elif current and not re.match(r"^(MAGYAR KÖZLÖNY|HIVATALOS ÉRTESÍTŐ|\d+\s*$)", line, re.I) and len(current["title"]) < 260:
            cont = re.sub(r"\s+\d{3,5}$", "", line).strip()
            if cont:
                current["title"] = f"{current['title']} {cont}"
    if current:
        items.append(current)

    dedup, seen = [], set()
    for it in items:
        it["title"] = SPACED_HEADER_RE.sub("", it["title"]).strip()
        key = it["act_id"].lower()
        if key not in seen:
            seen.add(key)
            dedup.append(it)
    return dedup

def select_issue_items(items: list[dict], max_per_issue: int = 12, max_resolutions: int = 2, is_supplement: bool = False) -> list[dict]:
    ranked = sorted(items, key=_priority_rank)
    cap = min(max_per_issue, 2) if is_supplement else max_per_issue
    selected, res_count = [], 0
    for it in ranked:
        rank = _priority_rank(it)
        if rank >= 6:
            continue
        if rank >= 4:
            if res_count >= max_resolutions:
                continue
            res_count += 1
        selected.append(it)
        if len(selected) >= cap:
            break
    return selected

def _extract_issue_metadata(first_page: str, fallback_title: str) -> tuple[str, str, datetime | None, bool]:
    is_supp = "hivatalos értesítő" in (first_page[:400] + fallback_title).lower()
    pub_type = "Hivatalos Értesítő" if is_supp else "Magyar Közlöny"
    num_m = re.search(r"(\d{4})\.\s*évi\s*(\d+)\.\s*szám", first_page[:800] + " " + fallback_title, re.I)
    issue_label = f"{pub_type} {num_m.group(1)}. évi {num_m.group(2)}. szám" if num_m else f"{pub_type} – {fallback_title[:60]}"
    date_m = re.search(r"(20\d{2}\.\s*[a-záéíóöőúüű]+\s*\d{1,2}\.)", first_page[:900], re.I)
    date_str = date_m.group(1) if date_m else ""
    return issue_label, date_str, parse_hu_date(date_str), is_supp

def _find_act_excerpt(body_pages: list[str], act_id: str) -> str:
    full_body = "\n".join(body_pages)
    tokens = act_id.split()
    exact_pat = re.compile(r"(?<!\d)" + r"\s+".join(re.escape(t) for t in tokens), re.I)
    m_pos = exact_pat.search(full_body)
    if not m_pos:
        short_id = " ".join(tokens[:3]) if "törvény" in act_id.lower() else tokens[0]
        fallback_pat = re.compile(rf"(?<!\d){re.escape(short_id)}", re.I)
        m_pos = fallback_pat.search(full_body)
    if not m_pos:
        return ""

    start = m_pos.start()
    slice_text = full_body[start:min(len(full_body), start + 15000)]
    end_m = re.search(
        r"\bs\.\s*k\.,|\n\s*(?:A\s+Kormány|Az\s+Országgyűlés|A\s+Magyar\s+Nemzeti\s+Bank)\s+\d+/\d{4}\.",
        slice_text[80:],
        re.I,
    )
    act_body = slice_text[:80 + end_m.start()] if end_m else slice_text
    head = " ".join(act_body[:1050].split())
    if re.search(r"lép\s+hatályba|hatályba\s+lép|hatálybalépés", head, re.I):
        return head

    flat_body = " ".join(act_body.split())
    eff_m = re.search(r"lép\s+hatályba|hatályba\s+lép", flat_body, re.I)
    if eff_m:
        eff_ctx = flat_body[max(0, eff_m.start() - 160):min(len(flat_body), eff_m.end() + 30)].strip()
        return f"{head}\nHatálybalépési rendelkezés: {eff_ctx}"
    return head

def _extract_kozlony_pdf(client: httpx.Client, issue_url: str, fallback_title: str, year: int, since_date: datetime) -> tuple[str, str, str, list[dict]]:
    try:
        pdf_url = issue_url if issue_url.lower().endswith(".pdf") else None
        if not pdf_url:
            page = client.get(issue_url, timeout=15.0)
            if page.status_code == 200:
                for a in BeautifulSoup(page.text, "html.parser").select("a[href]"):
                    h = a.get("href", "")
                    if "letoltes" in h.lower() or ".pdf" in h.lower():
                        cand = h if h.startswith("http") else f"https://magyarkozlony.hu{h}"
                        if is_allowed_url(cand):
                            pdf_url = cand
                            break
        if not pdf_url:
            return "", "", "", []
        r = client.get(pdf_url, timeout=30.0)
        r.raise_for_status()
        if "pdf" not in r.headers.get("content-type", "").lower() and not r.content.startswith(b"%PDF"):
            return "", "", "", []
        reader = PdfReader(io.BytesIO(r.content))
        pages_text = [(p.extract_text() or "") for p in reader.pages[:45]]
        if not pages_text:
            return "", "", "", []
        issue_label, issue_date, issue_dt, is_supp = _extract_issue_metadata(pages_text[0], fallback_title)
        cutoff = since_date.replace(hour=0, minute=0, second=0, microsecond=0)
        if issue_dt and issue_dt < cutoff:
            logger.info("Regi lapszam kihagyva (%s, %s < %s)", issue_label, issue_date, cutoff.strftime("%Y-%m-%d"))
            return "", "", "", []

        toc_pages, toc_end = [], 1
        for idx, pt in enumerate(pages_text[:6]):
            if idx == 0 or "tartalom" in pt.lower() or re.search(rf"\d+/{year}\.\s*\(", pt):
                toc_pages.append(pt)
                toc_end = idx + 1
                if idx >= 1 and re.search(r"1\.\s*§", pt):
                    break
        toc_text = "\n".join(toc_pages)
        parsed = select_issue_items(parse_kozlony_toc(toc_text, year), is_supplement=is_supp)

        body_pages = pages_text[toc_end:] if len(pages_text) > toc_end else pages_text[1:]
        for it in parsed:
            it["excerpt"] = _find_act_excerpt(body_pages, it["act_id"])
        return issue_label, issue_date, toc_text[:4500], parsed
    except Exception as exc:
        logger.warning("Kozlony PDF feldolgozasi hiba (%s): %s", issue_url, exc)
        return "", "", "", []

def _fetch_gov_consultations(client: httpx.Client, seen: set[str], max_items: int = 4) -> list[dict]:
    found = []
    for base_url in ("https://egyeztetes.kormany.hu/", "https://kormany.hu/dokumentumtar"):
        if len(found) >= max_items:
            break
        try:
            resp = client.get(base_url, timeout=15.0)
            if resp.status_code != 200:
                continue
            soup = BeautifulSoup(resp.text, "html.parser")
            for a in soup.select("a[href]"):
                text, href = a.get_text(" ", strip=True), a.get("href", "")
                if len(text) < 20 or not any(k in text.lower() for k in ("egyeztetés", "törvény", "rendelet", "tervezet", "véleményez")):
                    continue
                origin = "https://egyeztetes.kormany.hu" if "egyeztetes" in base_url else "https://kormany.hu"
                url = href if href.startswith("http") else f"{origin}{href}"
                valid_url, ok = validate_url(url, client=client)
                if not ok or not valid_url or valid_url in seen:
                    continue
                seen.add(valid_url)
                found.append({
                    "hash": hashlib.sha256(valid_url.encode()).hexdigest(),
                    "source_level": "HUNGARY",
                    "stage": "DRAFT",
                    "issue_label": "Kormányzati társadalmi egyeztetés (AKTÍV)",
                    "issue_date": "",
                    "toc_section": "Társadalmi egyeztetés (kormany.hu)",
                    "url": valid_url,
                    "title": trim_at_word(f"Társadalmi egyeztetés: {text}", 180),
                    "raw_text": f"AKTÍV kormányzati társadalmi egyeztetés: {text}\nURL: {valid_url}",
                })
                if len(found) >= max_items:
                    break
        except Exception as exc:
            logger.warning("Tarsadalmi egyeztetes hiba (%s): %s", base_url, exc)
    return found

def fetch_recent(since_date: datetime, limit: int = 55, max_issues: int = 16) -> list[dict]:
    year = datetime.now().year
    docs, seen = [], set()
    with httpx.Client(timeout=20.0, follow_redirects=True, headers=HEADERS) as client:
        docs.extend(_fetch_gov_consultations(client, seen, max_items=4))

        try:
            resp = client.get("https://magyarkozlony.hu/")
            if resp.status_code == 200:
                issues_checked = 0
                for a in BeautifulSoup(resp.text, "html.parser").select("a[href*='dokumentumok']"):
                    title, href = a.get_text(" ", strip=True), a.get("href", "")
                    if len(title) < 5 or "letoltes" in href.lower():
                        continue
                    url = href if href.startswith("http") else f"https://magyarkozlony.hu{href}"
                    valid_url, ok = validate_url(url, client=client)
                    if not ok or not valid_url or valid_url in seen:
                        continue
                    seen.add(valid_url)
                    issues_checked += 1
                    issue_label, issue_date, toc_text, parsed = _extract_kozlony_pdf(client, valid_url, title, year, since_date)
                    if toc_text and parsed:
                        for it in parsed:
                            item_hash = hashlib.sha256(f"{valid_url}#{it['act_id']}".encode()).hexdigest()
                            issuer_hu = detect_issuer(it["title"], "HU")
                            docs.append({
                                "hash": item_hash,
                                "source_level": "HUNGARY",
                                "stage": "ENACTED",
                                "issue_label": issue_label,
                                "issue_date": issue_date,
                                "issuer_hu": issuer_hu,
                                "toc_section": it["section"],
                                "url": valid_url,
                                "title": trim_at_word(it["title"], 220),
                                "raw_text": (
                                    f"Lapszám: {issue_label} ({issue_date})\n"
                                    f"Benyújtó / Kibocsátó: {issuer_hu}\n"
                                    f"Tartalomjegyzék szekció: {it['section']}\n"
                                    f"Jogszabály: {it['title']}\nURL: {valid_url}\n"
                                    f"Valós szövegkivonat:\n{it['excerpt'] or it['title']}"
                                ),
                            })
                            if len(docs) >= limit:
                                return docs
                    if issues_checked >= max_issues or len(docs) >= limit:
                        break
        except Exception as exc:
            logger.warning("magyarkozlony.hu hiba: %s", exc)
    return docs
