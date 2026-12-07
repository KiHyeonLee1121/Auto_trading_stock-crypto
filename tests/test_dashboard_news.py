import json
from datetime import timedelta
from urllib.parse import parse_qs, urlsplit

import httpx
from fastapi.testclient import TestClient

from trader.api import create_app
from trader.domain import utcnow
from trader.research import dashboard_news
from trader.research.news import NewsItem


def test_watchlist_news_filters_relevance_and_stays_out_of_trading(tmp_path, monkeypatch):
    calls = []
    now = utcnow()

    async def rss(url, *, source, received_at, allowed_endpoints):
        assert url.startswith("https://news.google.com/rss/search?") and url in allowed_endpoints
        calls.append(url)
        return [
            NewsItem(source, "삼성전자 영업이익 예상치 상회 - 예시경제", "https://example.org/1", now, received_at),
            NewsItem(source, "삼성전자 영업이익 예상치 상회 - 다른언론", "https://example.org/2", now, received_at),
            NewsItem(source, "다른 기업 주가 급등", "https://example.org/3", now, received_at),
            NewsItem(source, "삼성전자 주가 급락", "https://example.org/4", now - timedelta(days=8), received_at),
        ]

    monkeypatch.setattr("trader.research.news.fetch_rss", rss)
    token = "dashboard-news-test-token-at-least-32-characters"
    headers = {"Authorization": "Bearer " + token}
    with TestClient(create_app(tmp_path, token, start_background=False)) as client:
        assert client.get("/api/watchlist-news/005930").status_code == 401
        assert client.get("/api/watchlist-news/UNKNOWN", headers=headers).status_code == 404
        response = client.get("/api/watchlist-news/005930", headers=headers)
        assert response.status_code == 200
        articles = response.json()["articles"]
        assert len(articles) == 1
        assert articles[0]["title"] == "삼성전자 영업이익 예상치 상회"
        assert articles[0]["sentiment"] == "positive"
        assert "실적" in articles[0]["keywords"]
        assert client.get("/api/watchlist-news/005930", headers=headers).json()["articles"] == articles
        assert len(calls) == 1
        assert client.app.state.runtime.store.records("news") == []
        assert client.app.state.runtime.store.records("event") == []


async def test_ollama_enrichment_uses_loopback_and_updates_headline_analysis(monkeypatch):
    original_client = httpx.AsyncClient
    monkeypatch.setenv("ORBIT_NEWS_OLLAMA_MODEL", "qwen3:4b")
    feed = dashboard_news.WatchlistNews()
    snapshot = dashboard_news.NewsSnapshot(
        articles=[{"title": "삼성전자 실적 발표", "sentiment": "neutral", "keywords": ["실적"], "method": "rules"}],
        checked_at=utcnow().isoformat(),
        next_check=0,
    )

    def transport(request):
        assert str(request.url) == "http://127.0.0.1:11434/api/chat"
        payload = json.loads(request.content)
        assert payload["model"] == "qwen3:4b"
        assert json.loads(payload["messages"][1]["content"])["headlines"] == ["삼성전자 실적 발표"]
        return httpx.Response(
            200,
            json={
                "message": {
                    "content": json.dumps(
                        {
                            "articles": [{"index": 0, "sentiment": "neutral", "keywords": ["실적 발표"]}],
                        }
                    )
                }
            },
        )

    monkeypatch.setattr(
        dashboard_news.httpx,
        "AsyncClient",
        lambda **kwargs: original_client(
            transport=httpx.MockTransport(transport),
            **kwargs,
        ),
    )
    await feed.enrich("005930", snapshot)
    assert snapshot.articles[0]["method"] == "model"
    assert snapshot.articles[0]["keywords"] == ["실적 발표"]
    assert not snapshot.analyzing


async def test_news_uses_english_alias_when_korean_feeds_return_no_relevant_headlines(monkeypatch):
    now = utcnow()

    async def rss(url, *, source, received_at, allowed_endpoints):
        params = parse_qs(urlsplit(url).query)
        if params.get("hl") == ["en-US"] and "Ethereum" in params["q"][0]:
            return [
                NewsItem(source, "Ethereum ETF inflows rise - Example", "https://example.org/eth", now, received_at)
            ]
        return [NewsItem(source, "Bitcoin price rises", "https://example.org/btc", now, received_at)]

    monkeypatch.setattr("trader.research.news.fetch_rss", rss)
    snapshot = await dashboard_news.WatchlistNews().latest("KRW-ETH")
    assert [article["title"] for article in snapshot.articles] == ["Ethereum ETF inflows rise"]
