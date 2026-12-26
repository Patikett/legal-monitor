#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")"
mkdir -p db output RAG/files

require_env() {
  if [[ ! -f .env ]]; then
    echo "Hiba: hianyzik a .env fajl. Masold le a sablont: cp .env.example .env && chmod 600 .env" >&2
    exit 1
  fi
}

case "${1:-}" in
  --test)
    docker run --rm legal-monitor python -m unittest discover -s tests -v
    ;;
  --local)
    shift
    require_env
    docker run --rm --network host --env-file .env \
      -v "$(pwd)/db:/app/db" -v "$(pwd)/RAG:/app/RAG" -v "$(pwd)/output:/app/output" \
      legal-monitor python -m local_ai.pipeline "$@"
    ;;
  --ask)
    shift
    require_env
    TTY_FLAGS=(-i)
    [[ -t 0 ]] && TTY_FLAGS=(-it)
    docker run --rm "${TTY_FLAGS[@]}" --network host --env-file .env \
      -v "$(pwd)/RAG:/app/RAG" \
      legal-monitor python -m local_ai.ask_rag "$@"
    ;;
  --ingest)
    shift
    require_env
    SRC_FILE="${1:?Adj meg egy PDF vagy TXT fájlt!}"
    [[ -f "$SRC_FILE" ]] || { echo "Hiba: nem talalhato fajl: $SRC_FILE" >&2; exit 1; }
    FNAME="$(basename "$SRC_FILE")"
    cp -- "$SRC_FILE" "RAG/files/$FNAME"
    docker run --rm --network host --env-file .env \
      -v "$(pwd)/RAG:/app/RAG" \
      legal-monitor python -m local_ai.rag_store "/app/RAG/files/$FNAME" "${2:-CUSTOM}"
    ;;
  *)
    require_env
    EXTRA_ARGS=()
    if [[ -f watchlist.txt ]]; then
      EXTRA_ARGS+=(-v "$(pwd)/watchlist.txt:/app/watchlist.txt:ro")
    fi
    ADC_FILE="$HOME/.config/gcloud/application_default_credentials.json"
    if [[ -f "$ADC_FILE" ]]; then
      EXTRA_ARGS+=(-v "$ADC_FILE:/app/adc.json:ro" -e GOOGLE_APPLICATION_CREDENTIALS=/app/adc.json)
    elif [[ " $* " != *" --no-ai "* ]]; then
      echo "Figyelmeztetes: hianyzik az ADC fajl ($ADC_FILE)." >&2
    fi
    docker run --rm --network host --env-file .env \
      "${EXTRA_ARGS[@]}" \
      -v "$(pwd)/db:/app/db" -v "$(pwd)/RAG:/app/RAG" -v "$(pwd)/output:/app/output" \
      legal-monitor python -m cloud_adc.orchestrator "$@"
    ;;
esac
