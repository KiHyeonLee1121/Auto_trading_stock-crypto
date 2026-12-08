import argparse
import asyncio
import csv
import getpass
import json
import os
import secrets
from datetime import datetime
from pathlib import Path

import uvicorn

from trader.security import Vault


def init_data(directory):
    directory.mkdir(parents=True, exist_ok=True)
    token_path = directory / "admin-token.txt"
    if not token_path.exists():
        token_path.write_text(secrets.token_urlsafe(40), encoding="utf-8")
        os.chmod(token_path, 0o600)
    return token_path


def main():
    parser = argparse.ArgumentParser(description="Multi-Asset Trader — paper by default, no live daemon")
    parser.add_argument("--data-dir", type=Path, default=Path("data"))
    sub = parser.add_subparsers(dest="command", required=True)
    init = sub.add_parser("init", help="Create local authentication token")
    init.add_argument("--profile", choices=["krw-us-1m"])
    sub.add_parser("vault", help="Encrypt broker/API credentials; master key supplied via TRADER_MASTER_KEY")
    serve = sub.add_parser("serve")
    serve.add_argument("--host", default="127.0.0.1")
    serve.add_argument("--port", type=int, default=8765)
    serve.add_argument("--feed", choices=["synthetic", "upbit", "toss", "brokers"], default="synthetic")
    serve.add_argument("--public-watchlist", action="store_true", help="Show public reference prices in Market Watch")
    serve.add_argument("--model", default=None, help="Optional OpenAI Responses model; requires credentials/pricing")
    replay = sub.add_parser("backtest")
    replay.add_argument("csv", type=Path)
    replay.add_argument("--periods-per-year", type=int, required=True)
    replay.add_argument("--output", type=Path, default=Path("backtest-result.json"))
    captured = sub.add_parser("paper-replay", help="Compare strategies over captured Upbit quotes")
    captured.add_argument("--minutes", type=int, default=60)
    captured.add_argument("--output", type=Path, default=Path("paper-replay.json"))
    train_net = sub.add_parser("train-net", help="Train and validate the LightGBM net-return filter on the local tape")
    train_net.add_argument("--days", type=int, default=60)
    train_net.add_argument("--output", type=Path, default=Path("net-filter-evaluation.json"))
    smoke = sub.add_parser("paper-smoke")
    smoke.add_argument("--steps", type=int, default=180)
    feedback = sub.add_parser("feedback", help="Evaluate dated decision and outcome records")
    feedback.add_argument("input", type=Path, help="JSON object with decisions and outcomes arrays")
    feedback.add_argument("--register-candidate", action="store_true")
    args = parser.parse_args()
    if args.command in {"paper-replay", "train-net"}:
        import sqlite3
        from contextlib import closing
        from datetime import timedelta

        from trader.domain import Portfolio, RiskPolicy, utcnow
        from trader.research.paper_replay import run_paper_replay

        db_path = args.data_dir.resolve() / "trader.db"
        if not db_path.is_file():
            parser.error("Use the Upbit paper server's data directory")
        with closing(sqlite3.connect(db_path.as_uri() + "?mode=ro", uri=True)) as db:
            config = dict(db.execute("SELECT key, value FROM kv WHERE key IN ('portfolio', 'risk')"))
        policy = RiskPolicy.model_validate_json(config.get("risk", "{}"))
        capital = Portfolio.model_validate_json(config.get("portfolio", "{}")).initial_equity_krw
        training = args.command == "train-net"
        end = utcnow()
        duration = timedelta(days=args.days) if training else timedelta(minutes=args.minutes)
        if duration <= timedelta(0):
            parser.error("Replay duration must be positive")
        try:
            report, rows = asyncio.run(run_paper_replay(args.data_dir, policy, capital, end - duration, end, training_only=training))
            if training:
                from trader.research.net_training import train_net_filter

                report["training"] = train_net_filter(rows, args.data_dir)
        except (ValueError, ImportError) as exc:
            parser.error(str(exc))
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
        print(args.output.resolve())
        return
    if args.command == "feedback":
        from trader.research.feedback import analyze_outcomes, propose_candidate
        from trader.research.strategies import StrategyRegistry

        dataset = json.loads(args.input.read_text(encoding="utf-8-sig"))
        report = analyze_outcomes(dataset["decisions"], dataset["outcomes"])
        if args.register_candidate and report["evaluated"]:
            registry = StrategyRegistry(args.data_dir / "strategies.db")
            try:
                report["candidate_id"] = propose_candidate(registry, report).id
            finally:
                registry.close()
        print(json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False))
        return
    if args.command == "init":
        if args.profile:
            args.data_dir.mkdir(parents=True, exist_ok=True)
            if (args.data_dir / "trader.db").exists():
                parser.error("Select a fresh data directory for this profile")
            try:
                with (args.data_dir / "settings.json").open("x", encoding="utf-8") as f:
                    json.dump({"profile": args.profile}, f)
            except FileExistsError:
                parser.error("A settings file already exists; select a fresh directory")
        print("Login token saved at:", init_data(args.data_dir).resolve())
        return
    if args.command == "vault":
        key = os.environ.get("TRADER_MASTER_KEY")
        if not key:
            parser.error("Set TRADER_MASTER_KEY to a Fernet key held outside the data directory")
        values = {}
        for name in (
            "upbit_access_key",
            "upbit_secret_key",
            "toss_client_id",
            "toss_client_secret",
            "toss_account",
            "openai_api_key",
        ):
            value = getpass.getpass(f"{name} (blank to skip): ")
            if value:
                values[name] = value
        Vault(args.data_dir / "credentials.enc", key.encode()).write(values)
        print("Encrypted credentials saved. No network requests made.")
        return
    if args.command == "serve":
        from trader.api import create_app

        token = init_data(args.data_dir).read_text(encoding="utf-8").strip()
        provider = None
        if args.model:
            import httpx

            from trader.decision import ResponsesProvider

            key = os.environ.get("OPENAI_API_KEY")
            if not key:
                parser.error("OPENAI_API_KEY is required for --model")
            try:
                provider = ResponsesProvider(
                    httpx.AsyncClient(),
                    key,
                    args.model,
                    float(os.environ["LLM_INPUT_USD_PER_MILLION"]),
                    float(os.environ["LLM_OUTPUT_USD_PER_MILLION"]),
                )
            except (KeyError, ValueError):
                parser.error("Configure current input/output model prices explicitly")
        print(f"Dashboard: http://{args.host}:{args.port} · PAPER · feed={args.feed}")
        print("Login token file:", (args.data_dir / "admin-token.txt").resolve())
        app = create_app(
            args.data_dir,
            token,
            feed=args.feed,
            provider=provider,
            public_watchlist=args.public_watchlist,
            allowed_hosts=["localhost", "127.0.0.1", "[::1]"] + ([args.host] if args.host != "0.0.0.0" else []),
        )
        uvicorn.run(app, host=args.host, port=args.port, workers=1, access_log=False)
        return
    if args.command == "paper-smoke":
        from trader.runtime import Runtime

        async def run():
            rt = Runtime(args.data_dir)
            try:
                await rt.simulate_steps(args.steps)
                s = rt.snapshot()
                print(
                    json.dumps({k: s[k] for k in ("mode", "feed", "portfolio", "usage")}, ensure_ascii=False, indent=2)
                )
                print("events:", len(s["events"]), "decisions:", len(s["decisions"]), "orders:", len(s["orders"]))
            finally:
                await rt.close()

        from trader.security import InstanceLock

        lock = InstanceLock(args.data_dir / "writer.lock")
        lock.acquire()
        try:
            asyncio.run(run())
        finally:
            lock.release()
        return
    if args.command == "backtest":
        from trader.research.backtest import Backtester, Bar, Signal

        with args.csv.open(encoding="utf-8-sig", newline="") as f:
            bars = [
                Bar(
                    timestamp=datetime.fromisoformat(r["timestamp"]),
                    open=float(r["open"]),
                    close=float(r["close"]),
                    currency=r.get("currency", "KRW"),
                    fx_rate=float(r["fx_rate"]) if r.get("fx_rate") else None,
                    tradable=r.get("tradable", "true").lower() == "true",
                )
                for r in csv.DictReader(f)
            ]

        def strategy(history):
            return Signal(
                0.2 if len(history) >= 20 and history[-1].close > sum(b.close for b in history[-20:]) / 20 else 0
            )

        result = Backtester(periods_per_year=args.periods_per_year).run(bars, strategy)
        args.output.write_text(
            json.dumps(result.to_dict(), ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8"
        )
        print("Backtest saved:", args.output.resolve())


if __name__ == "__main__":
    main()
