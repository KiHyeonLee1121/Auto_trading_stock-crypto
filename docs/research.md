# Research APIs and interpretation

The research package is offline by default. It cannot place orders, invoke an LLM, load executable candidate code, or edit source files. Research uses floating-point arithmetic; live accounting uses the core Decimal contracts separately.

## Backtests

```python
from datetime import datetime, timedelta, timezone
from trader.research.backtest import Bar, Backtester, Signal, walk_forward

start = datetime(2026, 1, 1, tzinfo=timezone.utc)
bars = [Bar(start + timedelta(days=i), p, p) for i, p in enumerate([100, 102, 101, 105, 103, 106])]
engine = Backtester(initial_cash=1_000_000, base_currency="KRW", fee_bps=5, slippage_bps=5, periods_per_year=252)
result = engine.run(bars, lambda history: Signal(1.0, ai_cost=0))
print(result.to_dict())
```

`Bar(timestamp, open, close, currency="KRW", fx_rate=None, tradable=True)` represents one instrument. Timestamps must be aware and strictly increasing. The timestamp labels the bar; fills use the next bar's label and its opening price. It is not a separate exchange fill timestamp. A signal receives an immutable tuple containing only bars through the current close. It executes at the next eligible bar's open. The final signal has no later fill, but its AI expense is charged. The engine does not sandbox an arbitrary caller-provided Python callback: callers must not close over future arrays or fit on the test period.

`Signal(target_fraction, ai_cost=0)` accepts exposure from zero to one. Exposure is adjusted when the requested target changes, with fractional quantities and no short selling. Repeated identical targets hold the current position; this is not daily constant-weight rebalancing. Fills use adverse slippage plus proportional fees. AI costs are in base currency and deducted on every decision, including hold/rejected-by-strategy decisions. Expenses can leave negative free cash while an investment is held; this is an accrued research expense, and the engine never uses that negative balance to finance a purchase. A nonpositive net-equity result aborts the run. This is not a broker cash-budget simulation.

**FX and sessions must be supplied explicitly.** For a different quote currency, every bar requires a positive `fx_rate`: base-currency units per one quote-currency unit. The supplied rate must have been available at that bar's open; the same rate is used at its close, assuming no intrabar FX change. Daily close FX must not be substituted for earlier execution FX. A same-currency run requires no FX or a rate of one. `tradable` is a boolean derived from a verified exchange calendar; false bars cannot fill. The package does not contain exchange holiday, halt, auction, or US daylight-saving calendars. Intraday users must provide these flags and a suitable annual period count. All defaults are research convenience, not evidence that a timestamp is an open session.

Results include the equity path, fills, realized sale records, and a buy-and-hold comparator. The comparator buys at the same first next-bar opportunity, pays the same fees/slippage, uses the same FX/session flags, and incurs no AI charges. Open holdings are valued at the final close, with no forced final sale. Tax, dividends, splits, funding, spread beyond the configured slippage, lot rounding, partial fills, volume constraints, and exchange-specific charges are not modeled.

Metrics:

| Field | Meaning |
|---|---|
| `cumulative_return` | Final net equity / initial capital minus one |
| `max_drawdown` | Largest positive peak-to-trough loss fraction, including initial capital |
| `sharpe` | Mean per-bar return / sample deviation × square root of periods/year; zero risk-free rate |
| `sortino` | Mean return / root mean square of negative per-bar returns × square root of periods/year |
| `profit_factor` | Realized positive sale PnL / absolute negative sale PnL; null when no losses |
| `win_rate`, `average_pnl` | Fraction of profitable sale records and mean realized sale PnL |
| `closed_trades` | Number of sales, including partial reductions, rather than whole position campaigns |
| `trade_frequency`, `fills` | Fills per input bar, and fill count |
| `fees`, `slippage`, `ai_cost` | Explicit base-currency costs; slippage is already embedded in fill prices |
| `net_profit`, `final_equity` | Net result after execution costs and AI costs, including unrealized holdings |

Sharpe/Sortino are null if their denominator is zero. Realized trade PnL includes entry basis and both execution costs, but shared AI expense is reported at portfolio level. Do not subtract the displayed costs from net profit again. Periods/year must match the data cadence and market; 252 is only a daily equity example, not correct for all markets. Irregularly spaced bars are not time-resampled.

## Walk-forward validation

`walk_forward(bars, fit, train_size, test_size, backtester=None)` creates rolling train windows and disjoint test windows. `fit(training_tuple)` returns a callable strategy. Training data are validated before fitting, and the fit callback receives no test bars. Every fold starts with fresh capital and its test-only history, so no previous-fold positions carry over. Each returned `WalkForwardFold` contains train/test boundaries and `result`; incomplete final test windows are dropped. This is fold-level out-of-sample evidence, not a combined investable equity curve. A caller must keep hyperparameter selection inside `fit`, disclose unsuccessful candidates, and reserve a final untouched holdout if selecting among walk-forward results.

Historical publication/receipt timestamps, source licensing, historical constituent membership, corporate actions, model versions, prompts and actual historic inference costs are not reconstructed here. A price-only backtest cannot validate a news/AI strategy, historical news unavailable today cannot be inferred from current headlines, and present-day universe lists introduce survivorship bias. Each instrument can be evaluated independently; the engine does not implement a synchronized multi-asset portfolio or cross-market capital allocation.

## News

`NewsItem(source, title, url, published_at, received_at, event_at=None, symbols=(), text="")` carries separate publication, receipt and event times. `NewsFilter(trusted_sources=..., ttl_seconds=3600, relevant_terms=(), relevant_symbols=(), license_approved_sources=(), min_relevance=0)` returns `NewsAssessment(accepted, reason, relevance, external_llm_allowed, fingerprint)` from `accept(item, now)`.

Untrusted sources, naive/future timestamps, receipt before publication, stale publications, invalid URLs, oversized content and duplicates are rejected. TTL is measured from publication. Exact canonical URLs, normalized Unicode/token fingerprints, and title-token Jaccard similarity provide local deduplication. This is a lexical approximation, not semantic understanding or fact checking. Accepted fingerprints are retained in bounded memory for the TTL; process restart resets dedup state. Relevance uses keyword overlap and explicit symbol matches, not investment advice. Set a positive `min_relevance` to reject irrelevant stories.

The default source trust list is supplied by the caller and default external-LLM license approval is empty. Source IDs must be assigned by a configured adapter; never trust a `source` string claimed by arbitrary remote content. `external_llm_allowed` is metadata only and is true exclusively for accepted items from explicitly license-approved sources. Any downstream LLM integration must enforce it. News text is untrusted data and may contain prompt injection; it must never authorize tools, orders or policy changes.

`parse_rss(xml, source=..., received_at=...)` imports local RSS/Atom using defusedxml, blocks DTD/entity/external-entity XML, limits payloads to 1 MB and returns at most 1,000 entries. Entries lacking usable publication time or URL are skipped. Event time remains unknown instead of being invented.

`await fetch_rss(endpoint, source=..., received_at=..., allowed_endpoints={...})` is optional network access. It refuses requests unless the exact HTTPS endpoint was allowlisted by the user, never follows redirects, limits decoded response size and has a ten-second HTTP timeout. No endpoints are enabled by default. Source trust, content license approval and endpoint approval are separate settings. Fetching news does not grant permission to transmit it to an LLM.

## Versioned strategy registry

`StrategyRegistry(path)` stores versioned declarative parameter dictionaries, SHA-256 fingerprints, append-only evaluation evidence and approval audit records in SQLite WAL. Call `register(name, parameters)`, `get(id)`, `list()`, `record_evidence(id, "backtest"|"paper", passed=bool, details=dict)`, `promote_live(id, user_approved=True)`, and `close()`.

Every registration creates a new version. Promotion requires the latest evidence for both stages to pass for that exact candidate, plus an explicit user approval argument. New evaluation evidence clears prior approval, including a later failure. Details should include data provenance, dates, cost assumptions, test/holdout ranges, metrics, paper-trading duration and errors. Evidence is supplied by the evaluation caller and is not cryptographically attested; an authenticated operator must review it. No minimum Sharpe, sample size or evaluation duration is silently assumed.

The caller must authenticate the approving user and prevent an AI/model or automatic optimizer from invoking the approval operation. `live_approved` is a research record; it does not enable real orders, modify the active runtime policy, or bypass the independent broker/risk/live configuration gates. Candidate parameters are JSON, never imported, evaluated or executed as code.
