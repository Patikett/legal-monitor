# Legal Monitor – Felhasználói Kézikönyv (HU)

> **Megjegyzés:** A szoftver és a dokumentáció AI-támogatással készült. Minden összefoglalót ellenőrizz a csatolt hivatalos forráslinkeken!

## 1. Üzemmódok (`./run.sh`)
- **Felhős (ADC) 0 Ft-os technikai teszt:** `./run.sh --no-ai` (csak adatgyűjtés, link-validálás és sablon-riport, Vertex AI hívás nélkül).
- **Felhős (ADC) kis mintás száraz teszt:** `./run.sh --dry-run --limit 2`
- **Felhős (ADC) éles heti magyar riport:** `./run.sh` — mentés `output/riport_ADC_ÉÉÉÉ-HH-NN.md` néven, teljes Markdown küldése SMTP e-mailben.
- **Lokális AI kis mintás száraz teszt:** `./run.sh --local --limit 2 --dry-run`
- **Lokális AI éles heti magyar riport:** `./run.sh --local` — teljes 7 napos magyar katalógus (Magyar Közlöny lapszámonként, EU alfejezetek és kulcsszavak), mentés `output/riport_local_AI_ÉÉÉÉ-HH-NN.md` néven és küldés a `.env`-ben megadott `LOCAL_NOTIFY_EMAIL` címre.
- **Interaktív RAG-kérdezés (HU/EN):** `./run.sh --ask "Mi változott az elmúlt héten?"`
- **Kézi fájlbetöltés a RAG-ba:** `./run.sh --ingest /utvonal/fajl.pdf HUNGARY`

## 2. Szabályok, státuszkövetés és archiválás
- **Helyi önkormányzat:** `[-7 nap, +7 nap]` ablak a testületi ülésekhez (`TERVEZETT (Jövőbeni ülés)` vs. `LEZAJLOTT` státusz, tételes napirendi pontok és sürgősségi indítványok), valamint határidő-tudatos társadalmi egyeztetés-figyelés.
- **Magyarország:** A Magyar Közlöny elmúlt 7 napi lapszámai tartalomjegyzék alapján csoportosítva, pontos kibocsátó/minisztérium azonosítással.
- **Európai Unió:** Kizárólag az elmúlt 7 nap normatív `CELEX:3` (kihirdetett), `CELEX:5` (tervezet), valamint `CELEX:6` (Európai Unió Bírósága – ítéletek, végzések és folyamatban lévő eljárások) tételei, formai helyesbítések és egyedi kinevezések nélkül.
- **Státuszváltás és RAG:** A dokumentumok a `RAG/legal_rag.sqlite` vektoros adatbázisba és a `RAG/archive/` mappába mentődnek. Ha egy tervezet (`DRAFT`) később kihirdetett (`ENACTED`) állapotba lép, automatikusan újra megjelenik.

## 3. Ellenőrzés, ütemezés és licenc
- Unit tesztek: `./run.sh --test`
- Időzítők: `systemctl --user list-timers --all | grep legal-monitor` (`legal-monitor-local.timer`: vasárnap 08:00, `legal-monitor.timer`: vasárnap 18:00).
- Licenc: [MIT License](LICENSE).
