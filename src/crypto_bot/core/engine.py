"""The trading engine: the loop that turns market data into orders.

Each iteration (:meth:`Engine.run_once`) does, per symbol:

1. Fetch recent candles and cache the latest price.
2. Mark equity to market and update the drawdown kill-switch.
3. Apply protective exits (stop-loss / take-profit) to open positions.
4. Ask the strategy for a signal and, if actionable and risk-approved, place an order.

The engine is deliberately exchange- and broker-agnostic: swap in a :class:`PaperBroker`
or :class:`LiveBroker` and everything else is identical.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Callable

from crypto_bot.config import BotConfig
from crypto_bot.core.broker import Broker, LiveBroker, PaperBroker
from crypto_bot.core.models import (
    MarketContext,
    Order,
    OrderRequest,
    OrderSide,
    OrderStatus,
    PositionSide,
    SignalType,
)
from crypto_bot.core.portfolio import Portfolio
from crypto_bot.core.timeframes import timeframe_to_ms
from crypto_bot.exchanges.base import ExchangeAdapter, ExchangeError, OrderOutcomeUnknown
from crypto_bot.exchanges.factory import build_exchange
from crypto_bot.indicators.ta import atr
from crypto_bot.logging_setup import LOGGER_NAME
from crypto_bot.risk.manager import RiskManager
from crypto_bot.strategies.base import Strategy
from crypto_bot.strategies.registry import build_strategy

#: With ``signal_on_close``, a completed candle may be acted on for this fraction of its
#: own length after it closes (and never less than three polls).
SIGNAL_FRESHNESS = 0.10


def candle_windows(config: BotConfig, strategy: Strategy) -> tuple[int, int]:
    """``(strategy_window, fetch_limit)``: candles the strategy is shown, and candles the
    engine must fetch to also compute the trend filter and ATR (plus the forming candle
    that ``signal_on_close`` sets aside)."""
    strategy_window = max(strategy.warmup + 5, 200)
    fetch_limit = max(
        strategy_window, config.risk.trend_filter_period + 1, config.risk.atr_period + 2
    )
    return strategy_window, fetch_limit + (1 if config.signal_on_close else 0)


class Engine:
    def __init__(
        self,
        config: BotConfig,
        exchange: ExchangeAdapter,
        strategy: Strategy,
        risk: RiskManager,
        portfolio: Portfolio,
        broker: Broker | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.config = config
        self.exchange = exchange
        self.strategy = strategy
        self.risk = risk
        self.portfolio = portfolio
        self.broker = broker
        self.log = logger or logging.getLogger(LOGGER_NAME)
        self._last_prices: dict[str, float] = {}
        # The strategy always sees the same window, whatever the risk settings; the
        # engine may fetch more than that to compute a long trend filter or the ATR.
        self._strategy_window, self._candle_limit = candle_windows(config, strategy)
        # signal_on_close: decide once per completed candle. The forming candle is fetched
        # (it carries the latest price for stops) but kept away from the strategy.
        self._signal_on_close = config.signal_on_close
        if self._signal_on_close:
            self._tf_ms = timeframe_to_ms(config.timeframe)
            # A completed candle is acted on only while it is fresh. A bot started (or
            # recovering) mid-candle must not trade a decision that is hours old at a
            # price the market has since left; it waits for the next candle to complete.
            self._max_signal_age_ms = max(
                self._tf_ms * SIGNAL_FRESHNESS, 3 * config.poll_seconds * 1000
            )
        self._signal_bar: dict[str, int] = {}  # last completed candle acted on, per symbol
        self._clock: Callable[[], float] = time.time
        # Symbols with an order whose outcome was never confirmed. The account may hold a
        # position the ledger does not know of, so nothing more is opened in them until
        # the bot is restarted; exits of positions it does know keep working.
        self._unreconciled: set[str] = set()
        self._running = False
        self._allow_shorts = config.derivatives.allow_shorts
        # Never shorted even with allow_shorts (live spot markets, see build_engine).
        # Selling spot the bot does not hold would sell the account owner's own coins.
        self.no_short_symbols: set[str] = set()
        # Timestamp (ms) of the last funding settlement, so accrual happens once per
        # interval rather than once per poll.
        self._last_funding_ts: int | None = None
        # Called with each order once the portfolio has booked it (the backtester's
        # trade record). Orders the portfolio refuses never reach it.
        self.on_fill: Callable[[Order], None] | None = None

    # -- price access used by the paper broker ---------------------------------
    def last_price(self, symbol: str) -> float:
        return self._last_prices[symbol]

    # -- main loop -------------------------------------------------------------
    def run(self) -> None:
        """Poll forever until interrupted (Ctrl-C)."""
        self._running = True
        mode = "LIVE" if self.config.is_live else "PAPER"
        self.log.info(
            "starting %s on %s | mode=%s | symbols=%s | timeframe=%s | strategy=%s",
            type(self.strategy).__name__,
            self.exchange.name,
            mode,
            ",".join(self.config.symbols),
            self.config.timeframe,
            self.config.strategy.name,
        )
        try:
            while self._running:
                try:
                    self.run_once()
                except ExchangeError as exc:
                    self.log.error("exchange error this cycle (will retry): %s", exc)
                except Exception:  # keep the bot alive across unexpected per-cycle errors
                    self.log.exception("unexpected error this cycle (will retry)")
                time.sleep(self.config.poll_seconds)
        except KeyboardInterrupt:
            self.log.info("interrupted by user; shutting down")
        finally:
            self.stop()
            self.log.info("final %s", self.portfolio.snapshot(self._last_prices))

    def stop(self) -> None:
        self._running = False

    def run_once(self) -> None:
        """Execute exactly one decision cycle across all symbols."""
        # 1. Refresh data and cache the latest prices.
        candles_by_symbol = {}
        failure: ExchangeError | None = None
        for symbol in self.config.symbols:
            # One symbol the venue cannot serve (halted, delisted, a timeout) must not
            # abort the cycle: the stops on every other open position still have to run.
            try:
                candles = self._poll_candles(symbol)
            except ExchangeError as exc:
                failure = exc
                self.log.error(
                    "no data for %s this cycle%s: %s", symbol,
                    "; its stops were NOT checked" if self.portfolio.has_position(symbol) else "",
                    exc,
                )
                continue
            if not candles:
                self.log.warning("no candles returned for %s; skipping", symbol)
                continue
            candles_by_symbol[symbol] = candles
            self._last_prices[symbol] = candles[-1].close
        if failure is not None and not candles_by_symbol:
            raise failure  # nothing to work with: the venue itself is unreachable

        # 2. Mark to market and update the kill-switch.
        equity = self.portfolio.equity(self._last_prices)
        now = max((c[-1].timestamp for c in candles_by_symbol.values()), default=None)
        self.risk.update_equity(equity, now)
        halted = self.risk.is_halted(equity)
        if halted:
            self.log.warning(
                "DRAWDOWN KILL-SWITCH active: drawdown %.2f%% >= %.2f%%; "
                "no new positions will be opened",
                self.risk.drawdown(equity) * 100,
                self.config.risk.max_drawdown_pct * 100,
            )

        # 2b. Settle perpetual funding before exits, so a position that funding pushes
        # through its stop is exited on this bar rather than the next.
        self._settle_funding(candles_by_symbol)

        # 3. Protective exits first (risk has priority over fresh entries).
        exited_this_cycle: set[str] = set()
        for symbol, _candles in candles_by_symbol.items():
            if not self.portfolio.has_position(symbol):
                continue
            price = self._last_prices[symbol]
            position = self.portfolio.positions[symbol]
            # Ratchet the favourable extreme in the direction the position profits.
            position.peak_price = max(position.peak_price, price)
            position.trough_price = (
                min(position.trough_price, price) if position.trough_price > 0 else price
            )
            reason = self.risk.protective_exit(position, price)
            if reason:
                self._close_position(symbol, reason)
                exited_this_cycle.add(symbol)

        # 4. Strategy-driven entries/exits.
        for symbol, candles in candles_by_symbol.items():
            if self._signal_on_close:
                candles = self._completed(candles)
                if not candles or candles[-1].timestamp == self._signal_bar.get(symbol):
                    continue  # no newly completed candle: nothing new to decide
                self._signal_bar[symbol] = candles[-1].timestamp
                age_ms = self._clock() * 1000 - (candles[-1].timestamp + self._tf_ms)
                if age_ms > self._max_signal_age_ms:
                    self.log.debug("%s: newest completed candle is stale; waiting", symbol)
                    continue
            signal = self._ask_strategy(candles[-self._strategy_window :], symbol)
            if signal.type == SignalType.HOLD:
                continue
            price = self._last_prices[symbol]

            # A signal against an open position always closes it first. With shorts
            # enabled the engine then re-enters the other way (stop-and-reverse); the
            # close and the entry stay separate orders so the ledger is unambiguous.
            position = self.portfolio.positions.get(symbol)
            if position is not None and position.amount > 0:
                opposes = (
                    signal.type == SignalType.SELL
                    if not position.is_short
                    else signal.type == SignalType.BUY
                )
                if opposes:
                    self._close_position(
                        symbol,
                        f"strategy {signal.type.value} ({signal.reason})",
                        fraction=signal.fraction,
                    )
                # A signal that *agrees* with the open position falls through to sizing,
                # where allow_averaging_in decides whether to top it up (DCA) or decline.

            if signal.reduce_only:
                continue  # scale-out only: never opens, adds to, or reverses a position
            wants_short = signal.type == SignalType.SELL
            if wants_short and (not self._allow_shorts or symbol in self.no_short_symbols):
                continue  # spot: a SELL is purely an exit
            if symbol in exited_this_cycle:
                continue  # don't re-enter a symbol we just stopped out of this cycle
            if halted:
                continue
            if symbol in self._unreconciled:
                self.log.warning(
                    "%s entry skipped: an earlier order was never confirmed. Check the "
                    "exchange, then restart the bot", symbol,
                )
                continue

            side = PositionSide.SHORT if wants_short else PositionSide.LONG
            if not self.risk.trend_allows(side, price, self._trend_average(candles)):
                self.log.debug("%s %s skipped: against the trend filter", side.value, symbol)
                continue
            entry_atr = self._entry_atr(candles)
            has_position = self.portfolio.has_position(symbol)
            position_notional = (
                self.portfolio.positions[symbol].notional(price) if has_position else 0.0
            )
            decision = self.risk.size_entry(
                equity=equity,
                price=price,
                open_positions=self.portfolio.open_position_count,
                has_position=has_position,
                position_notional=position_notional,
                side=side,
                atr=entry_atr,
                cash=self.portfolio.cash,
            )
            if not decision.approved:
                self.log.debug("%s %s skipped: %s", side.value, symbol, decision.reason)
                continue
            request = OrderRequest(
                symbol=symbol,
                side=OrderSide.SELL if wants_short else OrderSide.BUY,
                amount=decision.amount,
                reason=f"{signal.reason} | {decision.reason}",
            )
            order = self._submit(request)
            opened = self.portfolio.positions.get(symbol)
            if entry_atr and order is not None and order.is_filled and opened is not None:
                opened.atr = entry_atr  # anchors this position's volatility-scaled stops

        # snapshot() walks every position and rounds a dict of dicts; logging would
        # discard that work whenever INFO is off (backtests silence the engine), so
        # don't do it in the first place.
        if self.log.isEnabledFor(logging.INFO):
            self.log.info("cycle complete | %s", self.portfolio.snapshot(self._last_prices))

    # -- helpers ---------------------------------------------------------------
    def _poll_candles(self, symbol: str) -> list:
        """The candles this poll needs: the full window, or just the newest two.

        With ``signal_on_close`` the strategy runs once per completed candle, so between
        closes only the latest price (for the stops) is used and downloading the whole
        window again is waste. Whether a new candle has completed is judged from the reply
        itself, so a decision is never made on the short one.
        """
        acted_on = self._signal_bar.get(symbol) if self._signal_on_close else None
        if acted_on is not None and self._clock() * 1000 < acted_on + 2 * self._tf_ms:
            recent = self.exchange.fetch_candles(symbol, self.config.timeframe, limit=2)
            completed = self._completed(recent)
            if completed and completed[-1].timestamp == acted_on:
                return recent
        return self.exchange.fetch_candles(
            symbol, self.config.timeframe, limit=self._candle_limit
        )

    def _completed(self, candles: list) -> list:
        """``candles`` without a still-forming last candle (its period has not ended)."""
        if candles and candles[-1].timestamp + self._tf_ms > self._clock() * 1000:
            return candles[:-1]
        return candles

    def _trend_average(self, candles: list) -> float | None:
        """Simple moving average for the trend filter; None if off or history is short."""
        period = self.config.risk.trend_filter_period
        if period <= 0 or len(candles) < period:
            return None
        return sum(c.close for c in candles[-period:]) / period

    def _entry_atr(self, candles: list) -> float | None:
        """Current ATR, computed only when a volatility-scaled risk setting needs it."""
        cfg = self.config.risk
        if cfg.atr_stop_mult <= 0 and cfg.atr_trailing_mult <= 0:
            return None
        window = candles[-(cfg.atr_period * 5) :]  # Wilder smoothing has converged by then
        value = atr(
            [c.high for c in window], [c.low for c in window], [c.close for c in window],
            cfg.atr_period,
        )[-1]
        return value if value and value > 0 else None

    def _ask_strategy(self, candles: list, symbol: str):
        """Get a signal, supplying market context only to strategies that asked for it."""
        if not getattr(self.strategy, "wants_context", False):
            return self.strategy.generate(candles, symbol)
        return self.strategy.generate(candles, symbol, self._context_for(symbol))

    def _context_for(self, symbol: str) -> MarketContext:
        rate = self.exchange.fetch_funding_rate(symbol)
        if rate is None and self.config.derivatives.funding_rate:
            # Fall back to the configured rate so backtests and venues without a funding
            # endpoint still expose a usable signal.
            rate = self.config.derivatives.funding_rate
        return MarketContext(
            symbol=symbol,
            funding_rate=rate,
            funding_interval_hours=self.config.derivatives.funding_interval_hours,
        )

    def _settle_funding(self, candles_by_symbol: dict) -> None:
        """Charge/credit perpetual funding once per funding interval."""
        if not candles_by_symbol:
            return
        interval_ms = int(self.config.derivatives.funding_interval_hours * 3_600_000)
        if interval_ms <= 0:
            return
        now = max(c[-1].timestamp for c in candles_by_symbol.values())
        # Anchor the clock on the first cycle even when flat, so the first position
        # opened is not immediately charged for time it was not held.
        if self._last_funding_ts is None:
            self._last_funding_ts = now
            return
        elapsed = now - self._last_funding_ts
        if elapsed < interval_ms:
            return

        # Catch up whole intervals, so a coarse timeframe (e.g. 1d bars with 8h funding)
        # still pays the right number of settlements. The clock advances whether or not we
        # hold anything, otherwise a flat spell would bank intervals and over-charge later.
        intervals = int(elapsed // interval_ms)
        self._last_funding_ts += intervals * interval_ms
        if not self.portfolio.positions:
            return

        fallback = self.config.derivatives.funding_rate
        rates: dict[str, float] = {}
        for symbol in self.portfolio.positions:
            rate = self.exchange.fetch_funding_rate(symbol)
            if rate is None:
                rate = fallback
            if rate:
                rates[symbol] = rate
        if not rates:
            return
        for _ in range(intervals):
            paid = self.portfolio.apply_funding(rates, self._last_prices)
            if paid:
                self.log.debug("funding settled: %+.4f %s", -paid, self.portfolio.quote_currency)

    def _close_position(self, symbol: str, reason: str, fraction: float = 1.0) -> None:
        position = self.portfolio.positions[symbol]
        # Closing a short means buying it back.
        side = OrderSide.BUY if position.is_short else OrderSide.SELL
        # A full close sends the exact held amount, so no float dust is left behind.
        amount = position.amount if fraction >= 1.0 else position.amount * fraction
        request = OrderRequest(
            symbol=symbol,
            side=side,
            amount=amount,
            reason=reason if fraction >= 1.0 else f"{reason} [{fraction:.0%} of position]",
            reduce_only=True,
        )
        self._submit(request)
        if fraction >= 1.0:
            self._write_off_dust(symbol)

    def _write_off_dust(self, symbol: str) -> None:
        """Forget a remnant a full close left behind that is too small to ever sell.

        Venues truncate an order to their amount step, so a position sized by a fill net
        of a base-currency fee closes to a sliver below one step. Kept on the books it
        would block re-entry ("already holding") and retry an unsellable exit every poll.
        """
        position = self.portfolio.positions.get(symbol)
        if position is None or self.exchange.tradable_amount(symbol, position.amount) > 0:
            return
        self.portfolio.positions.pop(symbol)
        self.log.info(
            "%s: wrote off %.10g left after the close (below the venue's amount step)",
            symbol, position.amount,
        )

    def _submit(self, request: OrderRequest) -> Order | None:
        assert self.broker is not None, "engine has no broker configured"
        if request.price is None:
            # Reference only (a market order never sends it): what a live fill is booked
            # at if the venue reports no price and cannot be asked for one.
            request.price = self._last_prices.get(request.symbol)
        try:
            order = self.broker.execute(request)
        except OrderOutcomeUnknown as exc:
            self._unreconciled.add(request.symbol)
            self.log.error(
                "order outcome UNKNOWN (%s %s %.8f): %s. It may have executed: check the "
                "exchange. No new %s entries until the bot is restarted",
                request.side.value, request.symbol, request.amount, exc, request.symbol,
            )
            return None
        except ExchangeError as exc:
            self.log.error("order failed (%s %s): %s", request.side.value, request.symbol, exc)
            return None

        if not order.is_filled:
            if order.status == OrderStatus.OPEN:  # the broker gave up confirming it
                self._unreconciled.add(request.symbol)
            self.log.warning(
                "order not filled (%s %s): status=%s", request.side.value, request.symbol,
                order.status.value,
            )
            return order

        try:
            # A real fill is a fact, not a proposal: never let the ledger refuse it.
            self.portfolio.apply_fill(order, settled=not self.broker.is_paper)
        except ValueError as exc:
            self.log.warning("fill rejected by portfolio: %s", exc)
            return order
        if self.portfolio.cash < 0:
            self.log.warning(
                "cash is overdrawn by %.2f %s after this fill (more slippage or fees than "
                "the sizing buffer allows); no new entries until it recovers",
                -self.portfolio.cash, self.portfolio.quote_currency,
            )
        if self.on_fill is not None:
            self.on_fill(order)

        self.log.info(
            "%s %s %.8f @ %.4f (fee %.4f) — %s",
            request.side.value.upper(),
            request.symbol,
            order.filled,
            order.average_price or 0.0,
            order.fee,
            request.reason,
        )
        return order


def build_engine(config: BotConfig, logger: logging.Logger | None = None) -> Engine:
    """Wire up a fully-configured engine from a :class:`BotConfig`."""
    log = logger or logging.getLogger(LOGGER_NAME)

    exchange = build_exchange(config.exchange, require_credentials=config.is_live)
    markets = exchange.load_markets()
    _validate_symbols(config.symbols, markets, log)

    strategy = build_strategy(config.strategy.name, config.strategy.params)
    risk = RiskManager(config.risk)

    if config.is_live:
        _check_live_markets(config, exchange, markets)
        _check_exchange_leverage(config, exchange, markets, log)
        balances = exchange.fetch_balance()
        cash = balances.get(config.paper.quote_currency, 0.0)
        log.warning(
            "LIVE mode: seeding cash from %s balance = %.2f %s. "
            "Pre-existing coin holdings are NOT imported as positions.",
            exchange.name,
            cash,
            config.paper.quote_currency,
        )
        portfolio = Portfolio(
            cash=cash,
            quote_currency=config.paper.quote_currency,
            allow_shorts=config.derivatives.allow_shorts,
        )
        broker: Broker = LiveBroker(exchange)
    else:
        portfolio = Portfolio(
            cash=config.paper.starting_cash,
            quote_currency=config.paper.quote_currency,
            allow_shorts=config.derivatives.allow_shorts,
        )
        broker = None  # set below, needs the engine's price cache

    engine = Engine(config, exchange, strategy, risk, portfolio, broker=broker, logger=log)
    if config.is_live and config.derivatives.allow_shorts:
        engine.no_short_symbols = {
            s for s in config.symbols if not (markets.get(s) or {}).get("contract")
        }
        if engine.no_short_symbols:
            log.warning(
                "allow_shorts is on, but these are spot markets and will not be shorted: %s",
                ", ".join(sorted(engine.no_short_symbols)),
            )

    if not config.is_live:
        engine.broker = PaperBroker(
            price_provider=engine.last_price,
            fee_rate=config.paper.fee_rate,
            slippage_pct=config.paper.slippage_pct,
        )
    return engine


def _check_live_markets(config: BotConfig, exchange: ExchangeAdapter, markets: dict) -> None:
    """Refuse live markets whose orders would not mean what the bot thinks they mean.

    The ledger holds one cash currency and counts every position in base coins at a price
    in that currency. Two kinds of market break this, and both mis-size *real* orders:

    * one priced or settled in another currency — equity in USDT would be divided by a
      price in BTC;
    * a contract worth anything but one coin — ccxt takes contract orders in *contracts*,
      so "1000 DOGE" on a venue with 1000-DOGE contracts buys a million.
    """
    cash = config.paper.quote_currency
    problems: list[str] = []
    for symbol in config.symbols:
        market = markets.get(symbol) or {}
        pair, _, settle = symbol.partition(":")
        currencies = {
            market.get("quote") or pair.split("/")[1],
            market.get("settle") or settle or cash,
        }
        if currencies != {cash}:
            problems.append(
                f"{symbol} is priced or settled in {', '.join(sorted(currencies - {cash}))}, "
                f"but the bot's cash is {cash} (paper.quote_currency)"
            )
        size = market.get("contractSize")
        if market.get("contract") and size is not None and float(size) != 1.0:
            problems.append(
                f"one {symbol} contract is {float(size):g} coins, but the bot sizes orders "
                "in coins"
            )
    if problems:
        raise ExchangeError(
            f"refusing to trade live on {exchange.name}, order sizes would be wrong: "
            + "; ".join(problems)
        )


def _check_exchange_leverage(
    config: BotConfig, exchange: ExchangeAdapter, markets: dict, log: logging.Logger
) -> None:
    """Refuse to trade perps live while the exchange-side leverage is above 1x.

    The portfolio, position sizing and stops all assume unlevered positions. The venue's
    own per-symbol leverage setting still applies to real orders, though, and with
    isolated margin at e.g. 20x a ~5% adverse move liquidates the position — before a
    6% stop-loss could ever fire. So any contract market above 1x stops startup, unless
    ``derivatives.allow_exchange_leverage`` says the risk is understood.
    """
    contracts = [s for s in config.symbols if (markets.get(s) or {}).get("contract")]
    levered: list[str] = []
    for symbol in contracts:
        leverage = exchange.fetch_leverage(symbol)
        if leverage is None:
            log.warning(
                "could not read %s leverage on %s; make sure it is set to 1x — the bot's "
                "stops assume unlevered positions",
                symbol, exchange.name,
            )
        elif leverage > 1:
            levered.append(f"{symbol} ({leverage:g}x)")
    if not levered:
        return
    if config.derivatives.allow_exchange_leverage:
        log.warning(
            "trading with exchange-side leverage above 1x: %s. The venue may liquidate "
            "a position before the bot's stop-loss fires.",
            ", ".join(levered),
        )
        return
    raise ExchangeError(
        f"exchange-side leverage is above 1x for {', '.join(levered)} on {exchange.name}. "
        "The bot sizes and stops positions as if unlevered, and with isolated margin the "
        "exchange can liquidate a levered position before the stop-loss fires. Set "
        "leverage to 1x for these symbols on the exchange, or set "
        "derivatives.allow_exchange_leverage: true if you accept that risk."
    )


def _validate_symbols(symbols: list[str], markets: dict, log: logging.Logger) -> None:
    if not markets:
        return
    unknown = [s for s in symbols if s not in markets]
    if unknown:
        raise ExchangeError(
            f"these symbols are not available on this exchange: {unknown}. "
            "Check the BASE/QUOTE spelling for this venue."
        )
