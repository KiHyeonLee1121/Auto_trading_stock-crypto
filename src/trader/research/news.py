"""Local-only trusted news filtering. Text is untrusted data, never instructions."""

from __future__ import annotations

import hashlib
import math
import re
import unicodedata
from dataclasses import dataclass
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from urllib.parse import urlsplit, urlunsplit

from defusedxml import ElementTree


@dataclass(frozen=True)
class NewsItem:
    source: str
    title: str
    url: str
    published_at: datetime
    received_at: datetime
    event_at: datetime | None = None
    symbols: tuple[str, ...] = ()
    text: str = ""
    publisher: str = ""


@dataclass(frozen=True)
class NewsAssessment:
    accepted: bool
    reason: str
    relevance: float = 0
    external_llm_allowed: bool = False
    fingerprint: str = ""


def _aware(value):
    return isinstance(value, datetime) and value.tzinfo is not None and value.utcoffset() is not None


def _tokens(value):
    return set(re.findall(r"\w+", unicodedata.normalize("NFKC", value).casefold()))


def _canonical_url(value):
    parts = urlsplit(value)
    if parts.scheme not in ("https", "http") or not parts.hostname or parts.username or parts.password:
        raise ValueError("News URL must be an absolute HTTP(S) URL without credentials")
    return urlunsplit((parts.scheme.lower(), parts.netloc.lower(), parts.path.rstrip("/"), parts.query, ""))


class NewsFilter:
    """No network or LLM calls. Source IDs must come from trusted adapter config."""

    def __init__(
        self,
        trusted_sources,
        ttl_seconds=3600,
        relevant_terms=(),
        relevant_symbols=(),
        license_approved_sources=(),
        min_relevance=0.0,
        dedup_similarity=0.8,
        max_seen=10000,
    ):
        if not math.isfinite(ttl_seconds) or ttl_seconds <= 0:
            raise ValueError("TTL must be positive")
        if not 0 <= min_relevance <= 1 or not 0 <= dedup_similarity <= 1 or max_seen < 1:
            raise ValueError("Invalid filtering bounds")
        self.trusted_sources = frozenset(trusted_sources)
        self.license_approved_sources = frozenset(license_approved_sources)
        self.ttl_seconds = ttl_seconds
        self.terms = set().union(*(_tokens(term) for term in relevant_terms)) if relevant_terms else set()
        self.symbols = frozenset(relevant_symbols)
        self.min_relevance = min_relevance
        self.dedup_similarity = dedup_similarity
        self.max_seen = max_seen
        self._seen = []

    def accept(self, item: NewsItem, now: datetime) -> NewsAssessment:
        if item.source not in self.trusted_sources:
            return NewsAssessment(False, "untrusted_source")
        dates = [now, item.published_at, item.received_at]
        if item.event_at is not None:
            dates.append(item.event_at)
        if not all(_aware(date) for date in dates):
            return NewsAssessment(False, "timezone_required")
        if any(date > now for date in dates[1:]):
            return NewsAssessment(False, "future_timestamp")
        if item.received_at < item.published_at:
            return NewsAssessment(False, "received_before_publication")
        if (now - item.published_at).total_seconds() > self.ttl_seconds:
            return NewsAssessment(False, "expired")
        if item.event_at is not None and (now - item.event_at).total_seconds() > self.ttl_seconds:
            return NewsAssessment(False, "old_event_republished")
        if not item.title.strip() or len(item.title) > 2000 or len(item.text) > 100_000:
            return NewsAssessment(False, "invalid_content_length")
        try:
            canonical = _canonical_url(item.url)
        except ValueError:
            return NewsAssessment(False, "invalid_url")
        tokens = _tokens(item.title)
        digest = hashlib.sha256(" ".join(sorted(tokens)).encode()).hexdigest()
        self._seen = [row for row in self._seen if 0 <= (now - row[0]).total_seconds() <= self.ttl_seconds]
        for _, prior_url, prior_digest, prior_tokens in self._seen:
            union = tokens | prior_tokens
            similarity = len(tokens & prior_tokens) / len(union) if union else 1
            if (
                canonical == prior_url
                or digest == prior_digest
                or (len(tokens & prior_tokens) >= 3 and similarity >= self.dedup_similarity)
            ):
                return NewsAssessment(False, "duplicate", fingerprint=digest)
        all_tokens = tokens | _tokens(item.text)
        relevance = len(self.terms & all_tokens) / len(self.terms) if self.terms else 0.0
        if self.symbols.intersection(item.symbols):
            relevance = 1.0
        if not self.terms and not self.symbols:
            relevance = 1.0
        if relevance < self.min_relevance:
            return NewsAssessment(False, "irrelevant", relevance, fingerprint=digest)
        self._seen.append((now, canonical, digest, tokens))
        self._seen = self._seen[-self.max_seen :]
        return NewsAssessment(True, "accepted", relevance, item.source in self.license_approved_sources, digest)


def parse_rss(xml: bytes | str, *, source: str, received_at: datetime, max_bytes=1_000_000) -> list[NewsItem]:
    """Parse already-retrieved RSS/Atom. Missing publication time is rejected, never invented."""
    payload = xml.encode() if isinstance(xml, str) else xml
    if len(payload) > max_bytes or not _aware(received_at):
        raise ValueError("RSS size exceeded or received_at lacks timezone")
    try:
        root = ElementTree.fromstring(payload, forbid_dtd=True, forbid_entities=True, forbid_external=True)
    except Exception as exc:
        raise ValueError("Unsafe or malformed RSS XML") from exc
    items = []
    for element in root.iter():
        if element.tag.split("}")[-1] not in ("item", "entry"):
            continue
        values = {}
        for child in element:
            name = child.tag.split("}")[-1]
            if name == "link" and child.attrib.get("rel", "alternate") == "alternate":
                values[name] = child.attrib.get("href") or child.text or ""
            elif name != "link":
                values[name] = "".join(child.itertext()).strip()
        title = values.get("title", "")
        url = values.get("link", "")
        date = values.get("pubDate") or values.get("published") or values.get("updated")
        if not title or not url or not date:
            continue
        try:
            try:
                published = parsedate_to_datetime(date)
            except (ValueError, TypeError):
                published = datetime.fromisoformat(date.replace("Z", "+00:00"))
            if not _aware(published):
                continue
            _canonical_url(url)
        except (ValueError, TypeError):
            continue
        items.append(
            NewsItem(
                source,
                title,
                url,
                published.astimezone(timezone.utc),
                received_at,
                text=values.get("description") or values.get("summary") or values.get("content", ""),
                publisher=values.get("source") or values.get("Source") or "",
            )
        )
        if len(items) >= 1000:
            break
    return items


async def fetch_rss(
    endpoint: str, *, source: str, received_at: datetime, allowed_endpoints=(), client=None, max_bytes=1_000_000
) -> list[NewsItem]:
    """Opt-in HTTPS fetch of an exact user-approved endpoint; no redirects or LLM calls.

    The endpoint allowlist must be configured by the user, never derived from news text.
    Injected clients are intended for adapter-level testing; production uses a dedicated
    client with no environment proxies or inherited authorization/cookies.
    """
    if endpoint not in frozenset(allowed_endpoints):
        raise PermissionError("RSS endpoint requires explicit user allowlisting")
    parts = urlsplit(endpoint)
    _canonical_url(endpoint)
    if parts.scheme != "https" or parts.fragment or not _aware(received_at) or max_bytes < 1:
        raise ValueError("RSS requires HTTPS, a timezone-aware receipt time and a valid size limit")
    if client is None:
        import httpx

        async with httpx.AsyncClient(timeout=10, follow_redirects=False, trust_env=False) as owned:
            return await fetch_rss(
                endpoint,
                source=source,
                received_at=received_at,
                allowed_endpoints=allowed_endpoints,
                client=owned,
                max_bytes=max_bytes,
            )
    async with client.stream("GET", endpoint, follow_redirects=False, timeout=10) as response:
        if 300 <= response.status_code < 400:
            raise ValueError("RSS redirect refused; allowlist and fetch the final endpoint explicitly")
        response.raise_for_status()
        chunks, size = [], 0
        async for chunk in response.aiter_bytes():
            size += len(chunk)
            if size > max_bytes:
                raise ValueError("RSS exceeds maximum size")
            chunks.append(chunk)
    return parse_rss(b"".join(chunks), source=source, received_at=received_at, max_bytes=max_bytes)
