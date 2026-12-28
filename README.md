# Legal Monitor (Local Municipality • Hungary • EU)

Automated multi-channel legal and public consultation monitoring system built with an isolated `core/`, `cloud_adc/`, and `local_ai/` architecture. It tracks configurable local municipal decrees, council agendas, active public consultations, Hungarian Official Gazette (Magyar Közlöny) issues, and EUR-Lex acts over a rolling 7-day window.

## Repository Structure

    Legal-monitor/
    ├── core/                       # AI-independent data & validation layer
    │   ├── link_validator.py       # Domain whitelist (SSRF protection), live HTTP check, EUR-Lex /TXT/ normalization
    │   ├── filters.py              # Noise filter (EU corrigenda & appointments), word trimming, empty-date stripping
    │   ├── state_store.py          # Status-aware deduplication (re-reports on DRAFT -> ENACTED transition)
    │   └── collectors/
    │       ├── municipality.py     # Configurable local decrees, active consultations, itemized council agendas
    │       ├── hungary.py          # 7-day Magyar Közlöny TOC parser with normative priority & gov consultations
    │       └── eu_lex.py           # EUR-Lex RSS collector (CELEX 3/5/6 (incl. CJEU rulings & proceedings)) with verified HU/EN TXT links
    ├── cloud_adc/                  # Cloud Vertex AI (ADC) branch – fully isolated
    │   ├── agents/                 # Prompt templates and Pydantic output schemas
    │   ├── orchestrator.py         # Async Vertex AI pipeline + deterministic Markdown renderer
    │   └── delivery.py             # Full Markdown report SMTP email delivery
    ├── local_ai/                   # Local Ollama + RAG branch – fully isolated
    │   ├── pipeline.py             # Full 7-day Hungarian catalog (issue-grouped + EU keywords) & SMTP delivery
    │   ├── rag_store.py            # Chunked SQLite vector store & plain-text archive
    │   ├── web_search.py           # Optional Tavily / DDGS web search for interactive Q&A
    │   └── ask_rag.py              # Streaming interactive HU/EN RAG CLI
    ├── tests/
    │   └── test_core.py            # Automated regression unit tests
    ├── db/                         # Runtime SQLite state databases (gitignored)
    ├── output/                     # Generated ADC & local_AI Markdown reports (gitignored)
    ├── RAG/                        # Vector database & archived legal texts (gitignored)
    ├── .dockerignore               # Keeps .git, .env, db/, output/, RAG/ out of Docker images
    ├── .env.example                # Sanitized configuration template
    ├── Dockerfile                  # Non-root container image (appuser, UID 1000)
    ├── LICENSE                     # MIT License
    ├── requirements.txt            # Python dependencies
    └── run.sh                      # Unified CLI wrapper (--test, --no-ai, --dry-run, --local, --ask, --ingest)

## Quick Start

- Run unit tests: `./run.sh --test`
- Cloud ADC 0-cost dry run: `./run.sh --no-ai`
- Cloud ADC small AI dry run: `./run.sh --dry-run --limit 2`
- Cloud ADC live weekly run (Hungarian report via SMTP): `./run.sh`
- Local AI sample dry run: `./run.sh --local --limit 2 --dry-run`
- Local AI live weekly run (full 7-day Hungarian catalog via SMTP): `./run.sh --local`
- Interactive RAG Q&A (HU/EN): `./run.sh --ask "What changed this week?"`
- Manual PDF/TXT ingestion: `./run.sh --ingest /path/to/file.pdf HUNGARY`

## Security & Privacy

- Personal, location-specific, and credential values (municipality name/URLs, email addresses, SMTP credentials, GCP project ID, `watchlist.txt`) live exclusively in gitignored local files (`.env` with `chmod 600`).
- Runs as non-root `appuser` (`UID 1000`) inside Docker; Google Cloud ADC is mounted read-only (`:ro`).
- Weekly automation via `systemd --user` timers: `legal-monitor.timer` (Sun 18:00, ADC) and `legal-monitor-local.timer` (Sun 08:00, Local AI).

## Documentation

- [User Guide (English)](USER_GUIDE_EN.md)
- [Felhasználói Kézikönyv (Magyar)](USER_GUIDE_HU.md)
- [Model & Runtime Configuration](modelfile.md)

## License & Notice

This project is licensed under the [MIT License](LICENSE).

> **AI-Generated Software Notice:** This codebase, architecture, test suite, and documentation were generated and iteratively refined with AI assistance. In accordance with the MIT License, the software is provided "as is", without warranty of any kind. Always verify legal summaries against the linked official primary sources.
