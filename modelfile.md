# Model & Runtime Configuration

- **Local Inference Endpoint:** Configured via `OLLAMA_URL` in `.env` (default Docker bridge: `http://172.17.0.1:11434/api/chat`).
- **Local Generation Model (weekly digest):** `mistral:latest` (`OLLAMA_NUM_THREAD=4`, `temperature=0.05`, `num_ctx=2048`, `num_predict=340`, `keep_alive=10m`, Hungarian prompts `SYS_HU` / `SYS_HU_EU`, shared `httpx.Client`).
- **Local Interactive Q&A (`ask_rag.py`):** `mistral:latest` (`temperature=0.1`, `num_ctx=2048`, `num_predict=280`, streaming).
- **Local Embedding Model:** `nomic-embed-text:latest` (`550`-char chunks, `80`-char overlap in `RAG/legal_rag.sqlite`, shared `httpx.Client`).
- **Cloud Vertex AI (ADC):** `GEMINI_MODEL_FAST=gemini-3.5-flash-lite`, `GEMINI_MODEL_MAIN=gemini-3.8-flash`.
- **EUR-Lex RSS Feeds (Hungarian):** `rssId=161` (COM proposals), `rssId=162` (Official Journal L), and `rssId=163` (CJEU case-law & proceedings).
