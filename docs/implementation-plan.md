# Multi-Asset Trader Implementation Plan

> **For agentic workers:** Use superpowers:executing-plans for core implementation; independent broker and research tasks use superpowers:dispatching-parallel-agents. Follow test-first development.

**Goal:** 실행 가능한 세 시장 통합 모의운용 시스템, 공식 브로커 어댑터, 독립 위험·주문 엔진과 관리 UI.
**Architecture:** 단일 async 서비스와 SQLite 트랜잭션. 시장데이터와 LLM 판단, 주문 권한을 분리한다.
**Tech Stack:** Python 3.13 / FastAPI / Pydantic / SQLite / browser JS.
**Spec:** architecture.md 및 사용자 원문 requirements.ko.md.

## Global Constraints
실제 자금/주문 테스트 금지. 공식 미지원 기능을 가정하지 않는다. API 키 없이 실행. 기본 paper. 위험 제한 확대와 전략 실거래 승인은 사용자만 가능.

## Review Focus
1. 재시작 전 주문 전송 직후 장애 → 중복 전송 없이 조회·차단.
2. 동시 매수의 자금/노출 초과 → 직렬 위험 검증 및 영속 예약.
3. 부분체결 후 취소·중복 통지 → 체결 증가분만 계상.
4. FX 누락/오래된 가격/미래 뉴스 → 판단·주문 차단.
5. API 인증·Origin 우회 및 모델 정책 수정 → 거부.

## Task 1 — Core contracts, persistence and risk
Files: domain.py, store.py, risk.py, tests/test_risk.py.
Interface: Tick, Decision, OrderIntent, OrderSnapshot, Portfolio; RiskEngine.check(intent, tick, portfolio, now).
- [ ] Write tests for stale data, concentration, insufficient funds, oversell, kill switch, invalid numeric inputs.
- [ ] Run pytest; expect missing implementation failure.
- [ ] Implement strict contracts, SQLite store and independent risk checks.
- [ ] Run tests; expect PASS.

## Task 2 — Broker adapters (independent)
Files: brokers/base.py, upbit.py, toss.py, tests/test_brokers.py, docs/api-research.md.
Interface: documented async REST methods; normalized submit/lookup/cancel use shared domain contracts.
- [ ] Read downloaded canonical Toss OpenAPI/AsyncAPI and Upbit current documentation.
- [ ] Write contract tests for signing, paths, body, pagination, rate handling, write gates.
- [ ] Observe failure, implement adapters, run tests to PASS. No authenticated network calls.

## Task 3 — Research evaluation and external information (independent)
Files: research/backtest.py, news.py, strategies.py, tests/test_research.py.
Interface: Backtester.run(bars, strategy), NewsFilter.accept(item, now), StrategyRegistry with gated promotion.
- [ ] Tests: next-bar execution, FX, fee/PnL, future news, duplicates, failed validation prevents promotion.
- [ ] Observe failure, implement and run to PASS.

## Task 4 — Event, decision and order processing
Files: events.py, decision.py, execution.py, tests/test_engine.py.
- [ ] Tests: warmup, anomaly/cooldown, token reservation caps, invalid model output, concurrent duplicate order, timeout no retry, partial fill idempotence and restart.
- [ ] Observe failure, implement persistent state machine, paper broker and provider interfaces; run to PASS.

## Task 5 — Backend and dashboard
Files: runtime.py, api.py, static/*, security.py, cli.py, tests/test_api.py.
- [ ] Tests: authentication/Origin, persistence, stop, policy edits, snapshot, full paper pipeline.
- [ ] Observe failure, implement background runtime and API, responsive Korean dashboard.
- [ ] Run pytest, inspect browser and exercise controls.

## Task 6 — Delivery and review
Files: README.md, docs/operations.md, docs/verification.md, requirements.lock, Dockerfile, compose.yaml, scripts/*.
- [ ] Run entire suite, compile/lint, paper soak and public API smoke checks.
- [ ] Fresh reviewer examines financial correctness and security while documentation is finalized.
- [ ] Fix serious findings with regression tests. Record actual and unverified coverage explicitly.
- [ ] Produce source ZIP and startup instructions.
