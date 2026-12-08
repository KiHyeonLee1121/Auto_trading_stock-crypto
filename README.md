<p align="center">
  <img src="docs/pulsar-banner.png" width="660" alt="PULSAR logo">
</p>

# PULSAR

PULSAR is a local-first automated trading research and paper-trading application for cryptocurrency, US equities, and Korean equities. People design and choose strategies. The engine evaluates market data, applies risk limits, and executes simulated orders consistently. The aim is to reduce losses from emotional decisions by making entries and exits follow repeatable rules.

The current release supports paper trading. It separates the live-account interface from the paper account, and the server continues monitoring while the browser is closed.

## Features

- Paper portfolio with daily and cumulative P&L, positions, fills, and a strategy selection menu.
- Market Watch with price sources, historical charts, watchlist news, and drawing tools.
- Market-specific rules, a volume-confirmed Donchian breakout strategy, and an optional locally trained Qlib LightGBM strategy.
- Order sizing based on fees, slippage, volatility, and risk limits. Open positions retain their original exit rules when the selected strategy changes.
- A strategy mind map for designing ideas and a separate backtesting tool for research.

## Run locally on Windows

Use PowerShell from the repository root with Python 3.13 installed.

~~~powershell
py -3.13 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -c constraints.txt ".[dev]"
.\.venv\Scripts\multi-asset-trader.exe --data-dir data init
.\.venv\Scripts\multi-asset-trader.exe --data-dir data serve
~~~

Open [the local dashboard](http://127.0.0.1:8765) and sign in with the token in data/admin-token.txt. The default uses synthetic market data and needs no brokerage credentials. To use Upbit public prices for paper trading, append --feed upbit --public-watchlist to the serve command. The --feed toss and --feed brokers modes require Toss Securities credentials. A fresh data directory can be initialized with --profile krw-us-1m for a KRW 1,000,000 starting paper balance.

The engine uses market data and trading permissions to determine active order candidates. Watchlist prices show their source and may be delayed. The server stores paper account records and configuration in the selected data directory.

## Optional Qlib LightGBM strategy

Select **Settings → Paper Trading Local Strategy → Qlib LightGBM** in the dashboard. The initial version covers the Upbit KRW symbols included in its local training data. It forecasts a five-minute return from completed one-minute candles and applies a transaction-cost threshold and the existing paper risk rules. The model waits for a compatible local training artifact and post-training candles. Forecast error on a historical test set does not establish trading profitability.

Install the optional inference dependency in the Python 3.13 environment. Train using Python 3.12 in a separate environment, which has the official Qlib Windows wheels.

~~~powershell
.\.venv\Scripts\python.exe -m pip install ".[lightgbm]"
py -3.12 -m venv .qlib-venv
.\.qlib-venv\Scripts\python.exe -m pip install "pyqlib==0.9.7" "lightgbm==4.6.0" "pydantic>=2.10,<3"
$env:PYTHONPATH = (Resolve-Path src).Path
.\.qlib-venv\Scripts\python.exe -m trader.qlib_training --data-dir data --upbit-json upbit-minute.json
~~~

The JSON input maps symbols such as KRW-BTC to arrays of one-minute [Upbit candle API](https://global-docs.upbit.com/reference/list-candles-minutes) response objects. Supply sufficient history for at least 100 samples per symbol in each time-ordered split. The trainer drops overlapping forward labels at split boundaries, reports held-out prediction error, and saves an inference file in the chosen data directory. Restart the paper server once training completes. Training and inference run on the CPU.

## Development

**Settings → Strategy Validation** compares strategies over captured Upbit quotes and can run forward comparisons in independent paper accounts. Upbit paper execution uses the first published order book after a simulated delay, supports partial fills, and expires unfilled quantities. The normal automation switch pauses new entries while protective exits remain active. Use the separate order-stop control for a full halt and manual recovery after reconciliation.

The `train-net` command evaluates the optional LightGBM filter using completed trades from the cost-aware baseline. It drops overlapping labels at chronological boundaries and compares the holdout against the rule baseline and a linear model. The command writes a model only after validation. It requires the LightGBM extra and tape coverage across at least 30 days with completed baseline trades. Restart the server after a model is written.

~~~powershell
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\multi-asset-trader.exe --data-dir data-smoke paper-smoke --steps 180
.\.venv\Scripts\multi-asset-trader.exe backtest history.csv --periods-per-year 252 --output result.json
.\.venv\Scripts\multi-asset-trader.exe --data-dir data paper-replay --minutes 60
.\.venv\Scripts\multi-asset-trader.exe --data-dir data train-net --days 60
~~~

The historical CSV backtest expects timezone-aware timestamps, open and close prices, and point-in-time FX for non-KRW assets. The dashboard's backtest example uses synthetic data.

- [Architecture](docs/architecture.md)
- [Operations and recovery](docs/operations.md)
- [API and verification](docs/verification.md)
- [Local strategy rules and experimental results](docs/local-strategy.ko.md)

Maintained by [KiHyeonLee1121](https://github.com/KiHyeonLee1121).
