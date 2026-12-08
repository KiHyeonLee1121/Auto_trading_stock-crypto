from decimal import Decimal

from trader.domain import OrderIntent, Portfolio, RiskPolicy, Tick


class RiskEngine:
    def __init__(self, policy: RiskPolicy):
        self.policy = policy

    def check(self, order: OrderIntent, tick: Tick, p: Portfolio, now) -> list[str]:
        r, cfg = [], self.policy
        if p.kill_switch:
            r.append("kill_switch")
        if p.halt_reason or not p.reconciled:
            r.append("account_unreconciled")
        if order.side == "BUY" and p.entries_paused:
            r.append("entries_paused")
        if not cfg.enabled_markets.get(order.market, False):
            r.append("market_disabled")
        if order.symbol in cfg.disabled_symbols:
            r.append("symbol_disabled")
        if tick.symbol != order.symbol or tick.market != order.market or tick.currency != order.currency:
            r.append("instrument_mismatch")
        age = (now - tick.ts).total_seconds()
        if age > cfg.max_data_age_seconds:
            r.append("stale_market_data")
        if age < -2:
            r.append("future_market_data")
        if tick.book_ts and not -2 <= (now - tick.book_ts).total_seconds() <= cfg.max_data_age_seconds:
            r.append("stale_orderbook")
        if now >= order.valid_until:
            r.append("decision_expired")
        if not tick.market_open:
            r.append("market_closed")
        fx = tick.fx_rate
        if fx is None or (
            tick.currency == "USD"
            and (tick.fx_ts is None or not -2 <= (now - tick.fx_ts).total_seconds() <= cfg.max_fx_age_seconds)
        ):
            r.append("fx_unavailable")
        elif fx != order.fx_rate:
            r.append("fx_mismatch")
        if tick.bid is None or tick.ask is None or tick.ask < tick.bid:
            r.append("orderbook_unavailable")
        elif float((tick.ask - tick.bid) / tick.price) * 10000 > cfg.max_spread_bps:
            r.append("spread_limit")
        if float(abs(order.price / tick.price - 1)) * 10000 > cfg.max_price_deviation_bps:
            r.append("price_deviation")
        if order.market != "CRYPTO" and order.quantity != order.quantity.to_integral_value():
            r.append("integer_shares_required")
        value = order.quantity * order.price * order.fx_rate
        cushion = Decimal(str(1 + (cfg.fee_bps + cfg.slippage_bps) / 10000))
        if value > cfg.max_order_krw:
            r.append("order_size_limit")
        if value > tick.liquidity_krw * Decimal(str(cfg.max_participation)):
            r.append("liquidity_limit")
        if order.market == "CRYPTO" and value < 5000:
            r.append("minimum_notional")
        if order.side == "SELL":
            pos = p.positions.get(order.symbol)
            available = (pos.quantity if pos else Decimal(0)) - p.reserved_sell.get(order.symbol, 0)
            if order.quantity > available:
                r.append("insufficient_position")
            return r
        if value * cushion > p.cash_krw - p.reserved_cash_krw:
            r.append("cash_limit")
        equity = p.equity_krw
        if value > equity * cfg.strategy_buy_fraction:
            r.append("strategy_buy_fraction_limit")
        invested = equity - p.cash_krw
        if (
            cfg.max_investment_krw is not None
            and invested + p.reserved_cash_krw + value * cushion > cfg.max_investment_krw
        ):
            r.append("investment_limit")
        pos = p.positions.get(order.symbol)
        symbol_value = (pos.value_krw if pos else Decimal(0)) + p.reserved_by_symbol.get(order.symbol, 0)
        if symbol_value + value > equity * Decimal(str(cfg.max_symbol_fraction)):
            r.append("symbol_concentration")
        market_value = sum(x.value_krw for x in p.positions.values() if x.market == order.market)
        market_value += p.reserved_by_market.get(order.market, 0)
        if market_value + value > equity * Decimal(str(cfg.max_market_fraction)):
            r.append("market_concentration")
        if p.daily_buy_stop or 1 - equity / p.day_start_equity_krw >= Decimal(str(cfg.max_daily_loss_fraction)):
            r.append("daily_loss_limit")
        if 1 - equity / p.peak_equity_krw >= Decimal(str(cfg.max_drawdown_fraction)):
            r.append("drawdown_limit")
        return r
