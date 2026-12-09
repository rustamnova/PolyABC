"""
News search module — DuckDuckGo (free, no API key required)
Used for deep analysis mode to provide news context to LLM.
"""
import asyncio
import re
import time
from typing import List, Dict, Any, Optional
from loguru import logger


def _extract_keywords(title: str, max_words: int = 6) -> str:
    """Extract key words from market title for search query."""
    stop_words = {
        'the', 'a', 'an', 'and', 'or', 'but', 'in', 'on', 'at', 'to', 'for',
        'of', 'with', 'by', 'will', 'be', 'is', 'are', 'was', 'were', 'have',
        'has', 'had', 'do', 'does', 'did', 'can', 'could', 'should', 'would',
        'may', 'might', 'must', 'shall', 'this', 'that', 'these', 'those',
        'win', 'lose', 'happen', 'occur', 'reach', 'hit', 'exceed', 'above',
        'below', 'before', 'after', 'end', 'start', 'begin',
    }
    words = re.sub(r'[^\w\s]', ' ', title.lower()).split()
    keywords = [w for w in words if len(w) > 2 and w not in stop_words]
    return ' '.join(keywords[:max_words])


async def search_news(market: dict, max_results: int = 8) -> List[Dict[str, Any]]:
    """
    Search recent news about a Polymarket market using DuckDuckGo.
    Returns list of articles with title, snippet, url, source, published_date.
    """
    title = market.get("title", "")
    category = market.get("category", "")

    if not title:
        return []

    # Build search queries
    primary_query = _extract_keywords(title, max_words=6)
    queries = [primary_query]

    # Add a shorter focused query (first 4 words)
    short_query = ' '.join(primary_query.split()[:4])
    if short_query != primary_query and len(short_query) > 5:
        queries.append(short_query)

    results = []
    seen_urls = set()

    try:
        loop = asyncio.get_event_loop()
        articles = await loop.run_in_executor(None, _ddg_search, queries, max_results)

        for art in articles:
            url = art.get("href", "") or art.get("url", "")
            if not url or url in seen_urls:
                continue
            seen_urls.add(url)

            snippet = art.get("body", "") or art.get("snippet", "")
            source = art.get("source", "")
            published = art.get("date", "")

            # Calculate simple relevance score
            text_lower = f"{art.get('title', '')} {snippet}".lower()
            title_words = set(primary_query.lower().split())
            matches = sum(1 for w in title_words if w in text_lower)
            relevance = min(1.0, matches / max(len(title_words), 1))

            results.append({
                "title": art.get("title", ""),
                "snippet": snippet[:400] if snippet else "",
                "url": url,
                "source": source,
                "published_date": published,
                "relevance_score": relevance,
            })

        # Sort by relevance
        results.sort(key=lambda x: x["relevance_score"], reverse=True)

    except Exception as e:
        logger.warning(f"News search error for '{title}': {e}")
        return []

    logger.info(f"News search: found {len(results)} articles for '{title[:50]}'")
    return results[:max_results]


def _ddg_search(queries: List[str], max_results: int) -> List[dict]:
    """Synchronous DuckDuckGo news search."""
    from ddgs import DDGS

    all_results = []
    try:
        with DDGS() as ddgs:
            for query in queries[:2]:  # Limit to 2 queries
                try:
                    news = list(ddgs.news(
                        query,
                        max_results=max_results,
                        timelimit="w",  # last week
                    ))
                    all_results.extend(news)
                    time.sleep(0.5)  # Be polite
                except Exception as e:
                    logger.debug(f"DDG query '{query}' failed: {e}")
                    continue
    except Exception as e:
        logger.warning(f"DDG session error: {e}")

    return all_results


def format_news_for_prompt(articles: List[Dict[str, Any]], max_articles: int = 5) -> str:
    """Format news articles as context block for LLM prompt."""
    if not articles:
        return "No recent news found."

    lines = []
    for i, art in enumerate(articles[:max_articles], 1):
        title = art.get("title", "")
        snippet = art.get("snippet", "")
        source = art.get("source", "Unknown")
        date = art.get("published_date", "")

        date_str = f" ({date})" if date else ""
        lines.append(f"{i}. [{source}{date_str}] {title}")
        if snippet:
            lines.append(f"   {snippet}")

    return "\n".join(lines)
