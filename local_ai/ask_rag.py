import json, os, sys
import httpx
from dotenv import load_dotenv
from core.filters import trim_at_word
from local_ai.rag_store import query_rag
from local_ai.web_search import search_web

load_dotenv()
OLLAMA_URL = os.getenv("OLLAMA_URL", "http://172.17.0.1:11434/api/chat")
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "mistral:latest")
NUM_THREAD = int(os.getenv("OLLAMA_NUM_THREAD", "4"))

question = " ".join(sys.argv[1:]).strip() or input("Kérdés (HU/EN): ").strip()
if not question:
    sys.exit(0)

hits = query_rag(question, top_k=3)
rag_ctx = "\n\n".join(f"[{h['source_level']}] {h['title']} ({h['url']})\n{h['snippet'][:450]}" for h in hits)
web_ctx = search_web(trim_at_word(question, 75), max_results=1)

prompt = (
    "Answer concisely in the EXACT language of the question using ONLY the RAG and WEB facts below. "
    "Use bullet points and cite the exact URL. Never invent details.\n\n"
    f"RAG:\n{rag_ctx or 'None'}\n\nWEB:\n{web_ctx or 'None'}\n\nQUESTION: {question}"
)

print()
payload = {
    "model": OLLAMA_MODEL, "stream": True, "keep_alive": "10m",
    "options": {"temperature": 0.1, "num_ctx": 2048, "num_predict": 280, "num_thread": NUM_THREAD},
    "messages": [{"role": "user", "content": prompt}],
}
with httpx.stream("POST", OLLAMA_URL, json=payload, timeout=300.0) as r:
    r.raise_for_status()
    for line in r.iter_lines():
        if not line:
            continue
        chunk = json.loads(line)
        print(chunk.get("message", {}).get("content", ""), end="", flush=True)
print("\n")
