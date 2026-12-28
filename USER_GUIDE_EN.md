# Legal Monitor – User Guide (EN)

> **AI-Generated Software Notice:** This codebase and documentation were generated and iteratively refined with AI assistance. Always verify legal summaries against the linked official primary sources.

## 1. Operating Modes (`./run.sh`)
- **Cloud (ADC) 0-cost dry run:** `./run.sh --no-ai` (collectors, link validation, and deterministic Markdown template only, no Vertex AI calls).
- **Cloud (ADC) small AI dry run:** `./run.sh --dry-run --limit 2`
- **Cloud (ADC) live weekly Hungarian digest:** `./run.sh` — saves `output/riport_ADC_YYYY-MM-DD.md` and emails the full Markdown report via SMTP.
- **Local AI small dry run:** `./run.sh --local --limit 2 --dry-run`
- **Local AI live weekly Hungarian catalog:** `./run.sh --local` — full 7-day rolling window (issue-grouped Official Gazette + EU draft/enacted subsections with keywords), saves `output/riport_local_AI_YYYY-MM-DD.md`, and emails it via SMTP to `LOCAL_NOTIFY_EMAIL` configured in `.env`.
- **Interactive RAG Q&A (HU/EN):** `./run.sh --ask "Your question in EN or HU"`
- **Manual PDF/TXT Ingestion:** `./run.sh --ingest /path/to/file.pdf CUSTOM`

## 2. Coverage Rules, Status Tracking & Archiving
- **Local Municipality:** `[-7, +7]` day window for council meetings (`UPCOMING` vs. `COMPLETED` with itemized agendas and emergency items), plus deadline-aware public consultation tracking.
- **Hungary:** Rolling 7-day Magyar Közlöny issues grouped by issue number and TOC, with issuer/ministry detection.
- **European Union:** Only rolling 7-day normative `CELEX:3` (enacted), `CELEX:5` (proposals), and `CELEX:6` (CJEU judgments, orders, and pending proceedings) items, excluding corrigenda and individual appointments.
- **Status Transitions & RAG:** Processed items are chunked into `RAG/legal_rag.sqlite` and archived in `RAG/archive/`. Items previously logged as drafts (`DRAFT`) automatically reappear when enacted (`ENACTED`).

## 3. Verification, Scheduling & License
- Unit tests: `./run.sh --test`
- Systemd user timers: `systemctl --user list-timers --all | grep legal-monitor` (`legal-monitor-local.timer`: Sun 08:00, `legal-monitor.timer`: Sun 18:00).
- License: [MIT License](LICENSE).
