from cloud_adc.orchestrator import _format_standard_item, _render_kozlony_issue_group
import tempfile, unittest
from datetime import datetime
from pathlib import Path
from core.filters import is_empty_effective_note, is_noise_document, trim_at_word
from core.link_validator import is_allowed_url, normalize_eurlex_url
from core.collectors.hungary import detect_issuer, parse_hu_date, parse_kozlony_toc, select_issue_items
from core.collectors.municipality import classify_meeting_window, extract_agenda_items, extract_consultation_deadline
from core.state_store import init_state_db, mark_processed, should_process
from local_ai.pipeline import _clean_llm_body, render_local_markdown

class TestCore(unittest.TestCase):
    def test_domain_whitelist(self):
        self.assertTrue(is_allowed_url("https://magyarkozlony.hu/dokumentumok/abc/megtekintes"))
        self.assertTrue(is_allowed_url("https://eur-lex.europa.eu/legal-content/HU/TXT/?uri=CELEX:52026PC1184"))
        self.assertFalse(is_allowed_url("http://127.0.0.1:11434/api/chat"))
        self.assertFalse(is_allowed_url("https://evil.example.com/test.pdf"))

    def test_eurlex_txt_normalization(self):
        self.assertEqual(
            normalize_eurlex_url("https://eur-lex.europa.eu/legal-content/HU/?uri=CELEX:52026PC1182", "HU"),
            "https://eur-lex.europa.eu/legal-content/HU/TXT/?uri=CELEX:52026PC1182",
        )
        self.assertEqual(
            normalize_eurlex_url("https://eur-lex.europa.eu/legal-content/AUTO/?uri=CELEX:52026PC1184", "EN"),
            "https://eur-lex.europa.eu/legal-content/EN/TXT/?uri=CELEX:52026PC1184",
        )

    def test_corrigendum_filter(self):
        noisy, _ = is_noise_document({"source_level": "EU", "title": "CELEX:32020R0741R(02)", "url": "https://eur-lex.europa.eu/legal-content/EN/TXT/?uri=CELEX:32020R0741R(02)"})
        self.assertTrue(noisy)
        clean, _ = is_noise_document({"source_level": "EU", "title": "CELEX:52026PC1184: Proposal for a Regulation", "url": "https://eur-lex.europa.eu/legal-content/EN/TXT/?uri=CELEX:52026PC1184"})
        self.assertFalse(clean)
        self.assertTrue(is_noise_document({"source_level": "EU", "title": "CELEX:62024CJ0553", "url": "https://eur-lex.europa.eu/legal-content/HU/TXT/?uri=CELEX:62024CJ0553"})[0])
        self.assertTrue(is_noise_document({"source_level": "EU", "title": "OJ:C:2016:156:FULL", "url": "https://eur-lex.europa.eu/legal-content/HU/TXT/?uri=OJ:C:2016:156:FULL"})[0])

    def test_kozlony_toc_priority_and_body_stop(self):
        sample = (
            "TARTALOMJEGYZÉK\n"
            "A Kormány tagjainak rendeletei\n"
            "10/2026. (XII. 7.) EüM rendelet Az iskola-egészségügyi ellátásról 7010\n"
            "M A G Y A R  K Ö Z L Ö N Y • 2026. évi 188. szám\n"
            "Kormányrendeletek\n"
            "731/2026. (XII. 10.) Korm. rendelet az egészségügyi szakellátókról 8102\n"
            "Kormányhatározatok\n"
            "119/2026. (XII. 9.) ME határozat Helyettes államtitkár felmentéséről 7001\n"
            "A Kormány 717/2026. (XII. 9.) Korm. rendelete a Nemzeti Vagyonvisszaszerzési Hivatalról\n"
        )
        items = parse_kozlony_toc(sample, 2026)
        self.assertEqual(len(items), 3)
        self.assertNotIn("M A G Y A R", items[0]["title"])
        self.assertNotIn("717/2026", items[2]["title"])
        selected = select_issue_items(items, max_per_issue=8, max_resolutions=1)
        self.assertEqual(len(selected), 2)
        self.assertIn("731/2026", selected[0]["act_id"])

    def test_issuer_detection(self):
        self.assertIn("Alkotmánybíróság", detect_issuer("15/2026. (XII. 9.) AB határozat", "HU"))
        self.assertIn("Constitutional Court", detect_issuer("15/2026. (XII. 9.) AB határozat", "EN"))
        self.assertIn("ÉKFM", detect_issuer("28/2026. (XII. 14.) ÉKFM rendelet a 2009. évi XXXVII. törvény végrehajtásáról", "EN"))

    def test_hu_date_and_meeting_window(self):
        ref = datetime(2026, 12, 15, 16, 0)
        self.assertEqual(classify_meeting_window(datetime(2026, 12, 10), ref), (True, "COMPLETED"))
        self.assertEqual(classify_meeting_window(datetime(2026, 12, 17), ref), (True, "UPCOMING"))
        self.assertEqual(classify_meeting_window(datetime(2026, 11, 26), ref), (False, ""))

    def test_municipality_agenda_extraction(self):
        sample = "A testületi ülés napirendje\n1.\nÓvodai pályázat elbírálása\nTípusa: Előterjesztés\n2. 2027. évi belső ellenőrzési terv elfogadása\nElőterjesztő: jegyző"
        items = extract_agenda_items(sample)
        self.assertEqual(len(items), 2)
        self.assertIn("Óvodai pályázat", items[0])

    def test_status_transition_reappears(self):
        with tempfile.TemporaryDirectory() as tmp:
            conn = init_state_db(Path(tmp) / "state.sqlite")
            mark_processed(conn, "h1", "HUNGARY", "TERVEZET_EGYEZTETES", "Tervezet", "https://kormany.hu/1")
            self.assertEqual(should_process(conn, "h1", "DRAFT"), (False, False))
            self.assertEqual(should_process(conn, "h1", "ENACTED"), (True, True))
            mark_processed(conn, "h1", "HUNGARY", "KIHIRDETVE", "Törvény", "https://magyarkozlony.hu/1")
            self.assertEqual(should_process(conn, "h1", "ENACTED"), (False, False))
            conn.close()

    def test_local_markdown_render(self):
        md = render_local_markdown(
            "2026-12-08 to 2026-12-15",
            {"LOCAL": ["### L1\n"], "HUNGARY_OTHER": [], "EU_DRAFT": ["#### D1\n"], "EU_ENACTED": ["#### E1\n"]},
            {"Magyar Közlöny 2026. évi 195. szám": {"issue_date": "2026. december 14.", "url": "https://magyarkozlony.hu/x", "affected": "All", "items": ["1. **Act**\n"]}},
        )
        self.assertIn("Helyi: 1, Magyarország: 1, EU: 2", md)
        self.assertIn("## II. Magyarország (Magyar Közlöny lapszám és tartalomjegyzék szerint)", md)
        self.assertIn("### Egyeztetés / Tárgyalás alatt (COM-tervezetek)", md)
        self.assertIn("### Kihirdetett jogszabályok (EU Hivatalos Lap L)", md)

    def test_false_law_continuation_and_personnel_filter(self):
        sample = (
            "717/2026. (XII. 9.) Korm. rendelet A Nemzeti Vagyonvisszaszerzési Hivatalról 7001\n"
            "2026. évi XXXIV. törvény hatálybalépésével összefüggő büntetőjogi kormányrendeletek módosításáról\n"
            "120/2026. (XII. 11.) ME határozat Helyettes államtitkár megbízatása megszűnésének megállapításáról 7020\n"
        )
        items = parse_kozlony_toc(sample, 2026)
        self.assertEqual(len(items), 2)
        selected = select_issue_items(items)
        self.assertEqual(len(selected), 1)
        self.assertIn("717/2026", selected[0]["act_id"])

    def test_empty_effective_note_and_trim(self):
        self.assertTrue(is_empty_effective_note("Lásd a forrásban."))
        self.assertTrue(is_empty_effective_note("A kivonat nem tartalmazza a dátumot."))
        self.assertFalse(is_empty_effective_note("2027. január 1."))
        self.assertEqual(trim_at_word("Egy ketto harom negy", 14), "Egy ketto...")

    def test_clean_llm_body_dedup_and_truncation(self):
        raw = "**Rövid tartalmi ismertető:** Teszt összefoglaló.\n**Hatálybalépés /"
        cleaned = _clean_llm_body(raw)
        self.assertEqual(cleaned, "- **Rövid tartalmi ismertető:** Teszt összefoglaló.")
        raw2 = "- **Rövid tartalmi ismertető:** Másik.\n- **Hatálybalépés / Határidő:** 2"
        self.assertEqual(_clean_llm_body(raw2), "- **Rövid tartalmi ismertető:** Másik.")

    def test_eu_appointment_and_mekh_and_preamble(self):
        self.assertTrue(is_noise_document({"source_level": "EU", "title": "CELEX:32026D06639: A Tanács határozata egy portugál tagja hivatalának betöltéséről", "url": "https://eur-lex.europa.eu/legal-content/HU/TXT/?uri=CELEX:32026D06639"})[0])
        self.assertIn("MEKH", detect_issuer("17/2026. (XII. 18.) MEKH rendelet", "HU"))
        self.assertTrue(is_empty_effective_note("(nincs benne)"))
        toc = "90/2026. (V. 13.) Korm. rendelet 130. § (1) bekezdés 2. pontjában meghatározott feladatkörében\n8/2026. (XII. 17.) IM rendelet Büntetőjogi módosításról 8100\n"
        items = parse_kozlony_toc(toc, 2026)
        self.assertEqual(len(items), 1)
        self.assertIn("8/2026", items[0]["act_id"])

    def test_consultation_deadline_and_urgent_agenda_and_en_issuers(self):
        dt = extract_consultation_deadline("A véleményeket 2026. december 14-én, 12:00 óráig kell elküldeni.")
        self.assertEqual((dt.year, dt.month, dt.day), (2026, 12, 14))
        sample = "A testületi ülés napirendje\n10. Rendes pont címe\n1. Sürgősségi indítvány egy fontos ügyről\n2. Második rendkívüli tétel címe"
        items = extract_agenda_items(sample)
        self.assertEqual(len(items), 3)
        self.assertTrue(items[2].startswith("Sürgősségi:"))
        self.assertIn("MEKH", detect_issuer("17/2026. (XII. 18.) MEKH rendelet", "EN"))
        self.assertIn("VTM", detect_issuer("4/2026. (XII. 15.) VTM rendelet", "EN"))

    def test_adc_format_and_kozlony_render(self):
        item_empty = {
            "meta": {"source_level": "EU", "source_url": "https://eur-lex.europa.eu/x", "issue_label": "COM", "issue_date": "", "event_date": "2026-12-20"},
            "classification": {"status": "TERVEZET_EGYEZTETES", "ministry_category": "Európai Unió", "tags": ["teszt", "jog"]},
            "analysis": {"short_title": "Teszt", "summary": "Rövid összefoglaló.", "key_changes": ["Változás 1"], "affected_parties": ["Állampolgárok"], "effective_note": "Lásd a forrásban"},
        }
        md_std = _format_standard_item(item_empty)
        self.assertIn("- **Kulcsszavak:** teszt, jog", md_std)
        self.assertNotIn("Hatály / Határidő", md_std)
        item_empty["analysis"]["effective_note"] = "2027. január 1."
        self.assertIn("- **Hatály / Határidő:** 2027. január 1.", _format_standard_item(item_empty))
        md_koz = _render_kozlony_issue_group("Magyar Közlöny 2026. évi 199. szám", [item_empty])
        self.assertIn("### Magyar Közlöny 2026. évi 199. szám\n", md_koz)
        self.assertIn("- **Hatálybalépés:** 2027. január 1.", md_koz)

if __name__ == "__main__":
    unittest.main()
