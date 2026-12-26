import logging, os
import httpx

logger = logging.getLogger(__name__)

def search_web(query: str, max_results: int = 2) -> str:
    tavily_key = os.getenv("TAVILY_API_KEY")
    if tavily_key:
        try:
            r = httpx.post(
                "https://api.tavily.com/search",
                json={"api_key": tavily_key, "query": query, "max_results": max_results},
                timeout=15.0,
            )
            if r.status_code == 200:
                return "\n".join(
                    f"- {i.get('title')}: {i.get('content', '')[:220]} ({i.get('url')})"
                    for i in r.json().get("results", [])
                )
        except Exception as exc:
            logger.debug("Tavily hiba: %s", exc)
    try:
        from ddgs import DDGS
        with DDGS() as ddgs:
            results = list(ddgs.text(query, max_results=max_results))
        return "\n".join(
            f"- {i.get('title')}: {i.get('body', '')[:220]} ({i.get('href')})"
            for i in results
        )
    except Exception as exc:
        logger.debug("DDGS hiba: %s", exc)
        return ""
