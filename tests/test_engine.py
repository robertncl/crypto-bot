"""End-to-end engine tests using an in-memory fake exchange (no ccxt, no network)."""

from __future__ import annotations

import pytest

from crypto_bot.config import (
    BotConfig,
    ExchangeConfig,
    LoggingConfig,
    PaperConfig,
    RiskConfig,
    StrategyConfig,
)
from crypto_bot.core.broker import PaperBroker
from crypto_bot.core.engine import Engine
from crypto_bot.core.models import Candle, OrderRequest, OrderSide
from crypto_bot.core.portfolio import Portfolio
from crypto_bot.exchanges.base import ExchangeAdapter
from crypto_bot.risk.manager import RiskManager
from crypto_bot.strategies.ma_crossover import MACrossover


class FakeExchange(ExchangeAdapter):
    name = "fake"

    def __init__(self, closes: list[float]):
        self.set_closes(closes)

    def set_closes(self, closes: list[float]) -> None:
        self._candles = [
            Candle(1_000_000 + i * 60_000, c, c, c, c, 1.0) for i, c in enumerate(closes)
        ]

    def load_markets(self) -> dict:
        return {}

    def fetch_candles(self, symbol, timeframe, limit=200):
        return list(self._candles)

    def fetch_last_price(self, symbol):
        return self._candles[-1].close

    def fetch_balance(self):
        return {}

    def create_order(self, request: OrderRequest):
        raise NotImplementedError("paper mode should not call the live exchange")

    def cancel_order(self, order_id, symbol):
        pass


def _config(**risk_overrides) -> BotConfig:
    risk = RiskConfig(
        position_pct=0.5,
        max_open_positions=3,
        stop_loss_pct=0.0,
        take_profit_pct=0.0,
        max_drawdown_pct=0.0,
    )
    for k, v in risk_overrides.items():
        setattr(risk, k, v)
    return BotConfig(
        mode="paper",
        exchange=ExchangeConfig(name="fake"),
        symbols=["BTC/USDT"],
        timeframe="1h",
        poll_seconds=60,
        strategy=StrategyConfig(
            name="ma_crossover",
            params={"fast_period": 2, "slow_period": 4, "ma_type": "sma"},
        ),
        risk=risk,
        paper=PaperConfig(starting_cash=1000.0, quote_currency="USDT", fee_rate=0.0,
                          slippage_pct=0.0),
        logging=LoggingConfig(level="INFO", file=None),
    )


def _engine(exchange, config) -> Engine:
    strategy = MACrossover(config.strategy.params)
    portfolio = Portfolio(cash=config.paper.starting_cash, quote_currency="USDT")
    engine = Engine(config, exchange, strategy, RiskManager(config.risk), portfolio)
    engine.broker = PaperBroker(engine.last_price, fee_rate=0.0, slippage_pct=0.0)
    return engine


def test_engine_opens_position_on_buy_signal():
    exchange = FakeExchange([10, 9, 8, 7, 6, 5, 7, 10])  # triggers BUY on last bar
    config = _config()
    engine = _engine(exchange, config)

    engine.run_once()

    assert engine._last_prices["BTC/USDT"] == 10
    pos = engine.portfolio.positions["BTC/USDT"]
    # 50% of 1000 equity at price 10 => 50 units
    assert pos.amount == 50.0
    assert pos.entry_price == 10.0
    assert engine.portfolio.cash == 500.0


def test_engine_protective_stop_loss_closes_position():
    exchange = FakeExchange([10, 9, 8, 7, 6, 5, 7, 10])
    config = _config(stop_loss_pct=0.05)
    engine = _engine(exchange, config)

    engine.run_once()  # opens at price 10
    assert engine.portfolio.has_position("BTC/USDT")

    # Price collapses to 9 (-10% vs entry) -> stop-loss should flatten the position.
    exchange.set_closes([10, 10, 10, 10, 10, 10, 10, 9])
    engine.run_once()

    assert not engine.portfolio.has_position("BTC/USDT")
    assert engine.portfolio.realized_pnl < 0


def test_engine_trailing_stop_locks_in_profit():
    exchange = FakeExchange([10, 9, 8, 7, 6, 5, 7, 10])  # BUY at 10
    config = _config(trailing_stop_pct=0.05)
    engine = _engine(exchange, config)
    engine.run_once()
    assert engine.portfolio.has_position("BTC/USDT")

    # Price runs to 20 (engine ratchets the peak), then pulls back 10% — the trailing
    # stop flattens the position well above the 10.0 entry.
    exchange.set_closes([10, 10, 10, 10, 10, 10, 10, 20])
    engine.run_once()
    assert engine.portfolio.positions["BTC/USDT"].peak_price == 20.0

    exchange.set_closes([10, 10, 10, 10, 10, 10, 20, 18])
    engine.run_once()
    assert not engine.portfolio.has_position("BTC/USDT")
    assert engine.portfolio.realized_pnl > 0  # sold at 18 vs entry 10


def test_engine_respects_drawdown_kill_switch():
    exchange = FakeExchange([10, 9, 8, 7, 6, 5, 7, 10])
    # Kill-switch trips immediately; no position should be opened.
    config = _config(max_drawdown_pct=0.0001)
    engine = _engine(exchange, config)
    engine.risk.update_equity(10_000.0)  # pretend we had a much higher peak

    engine.run_once()

    assert not engine.portfolio.has_position("BTC/USDT")


def test_engine_dca_averages_in_up_to_the_position_cap():
    # DCA with averaging-in on: each new candle adds a 10%-of-equity tranche to the same
    # symbol (weighted-average entry), and the per-symbol cap halts growth at 30% of equity.
    from crypto_bot.strategies.dca import DCA

    config = _config(
        position_pct=0.10,
        allow_averaging_in=True,
        max_position_pct=0.30,
        stop_loss_pct=0.0,
        take_profit_pct=0.0,
        max_drawdown_pct=0.0,
    )
    config.strategy = StrategyConfig(name="dca", params={"every": 1})

    exchange = FakeExchange([10, 10])
    strategy = DCA(config.strategy.params)
    portfolio = Portfolio(cash=1000.0, quote_currency="USDT")
    engine = Engine(config, exchange, strategy, RiskManager(config.risk), portfolio)
    engine.broker = PaperBroker(engine.last_price, fee_rate=0.0, slippage_pct=0.0)

    for n in range(2, 8):  # a fresh candle each cycle
        exchange.set_closes([10] * n)
        engine.run_once()

    pos = portfolio.positions["BTC/USDT"]
    assert pos.notional(10.0) == pytest.approx(300.0)  # capped at 30% of 1000 equity
    assert pos.entry_price == pytest.approx(10.0)
    assert portfolio.cash == pytest.approx(700.0)


def test_engine_runs_a_registered_breakout_strategy():
    # Proves a newly-added strategy flows registry -> engine -> risk -> broker -> portfolio,
    # not just in isolation. The engine is strategy-agnostic, so this guards the wiring.
    from crypto_bot.strategies.registry import build_strategy

    exchange = FakeExchange([5, 5, 5, 5, 10])  # close breaks the prior 3-bar high -> BUY
    config = _config()
    config.strategy = StrategyConfig(name="breakout", params={"lookback": 3})

    strategy = build_strategy(config.strategy.name, config.strategy.params)
    portfolio = Portfolio(cash=config.paper.starting_cash, quote_currency="USDT")
    engine = Engine(config, exchange, strategy, RiskManager(config.risk), portfolio)
    engine.broker = PaperBroker(engine.last_price, fee_rate=0.0, slippage_pct=0.0)

    engine.run_once()

    pos = engine.portfolio.positions["BTC/USDT"]
    assert pos.amount == 50.0  # 50% of 1000 equity at price 10
    assert pos.entry_price == 10.0


def test_run_polls_until_stopped(monkeypatch):
    exchange = FakeExchange([10, 9, 8, 7, 6, 5, 7, 10])
    config = _config()
    engine = _engine(exchange, config)

    cycles = {"n": 0}
    real_run_once = engine.run_once

    def _run_once_then_stop():
        cycles["n"] += 1
        real_run_once()
        if cycles["n"] >= 2:
            engine.stop()

    engine.run_once = _run_once_then_stop
    monkeypatch.setattr("time.sleep", lambda seconds: None)

    engine.run()

    assert cycles["n"] == 2
    assert engine._running is False


def test_run_recovers_from_exchange_and_unexpected_errors(monkeypatch):
    from crypto_bot.exchanges.base import ExchangeError

    exchange = FakeExchange([10, 9, 8, 7, 6, 5, 7, 10])
    config = _config()
    engine = _engine(exchange, config)

    calls = {"n": 0}

    def _flaky_run_once():
        calls["n"] += 1
        if calls["n"] == 1:
            raise ExchangeError("network hiccup")
        if calls["n"] == 2:
            raise RuntimeError("unexpected bug")
        engine.stop()

    engine.run_once = _flaky_run_once
    monkeypatch.setattr("time.sleep", lambda seconds: None)

    engine.run()  # must not raise despite two failed cycles

    assert calls["n"] == 3


def test_run_once_skips_a_symbol_with_no_candles():
    class EmptyThenNormalExchange(FakeExchange):
        def fetch_candles(self, symbol, timeframe, limit=200):
            return []

    exchange = EmptyThenNormalExchange([10, 9, 8, 7, 6, 5, 7, 10])
    config = _config()
    engine = _engine(exchange, config)

    engine.run_once()  # must not raise

    assert engine.portfolio.positions == {}
    assert "BTC/USDT" not in engine._last_prices


def test_submit_logs_and_returns_none_on_an_exchange_error():
    from crypto_bot.exchanges.base import ExchangeError

    exchange = FakeExchange([10, 9, 8, 7, 6, 5, 7, 10])
    config = _config()
    engine = _engine(exchange, config)

    class BoomBroker:
        is_paper = True

        def execute(self, request):
            raise ExchangeError("rejected by venue")

    engine.broker = BoomBroker()
    order = engine._submit(OrderRequest(symbol="BTC/USDT", side=OrderSide.BUY, amount=1.0))
    assert order is None


def test_submit_warns_and_returns_the_order_when_not_filled():
    from crypto_bot.core.models import Order, OrderStatus, OrderType

    exchange = FakeExchange([10, 9, 8, 7, 6, 5, 7, 10])
    config = _config()
    engine = _engine(exchange, config)

    class OpenOrderBroker:
        is_paper = True

        def execute(self, request):
            return Order(
                symbol=request.symbol, side=OrderSide.BUY, amount=request.amount,
                type=OrderType.MARKET, status=OrderStatus.OPEN, filled=0.0,
            )

    engine.broker = OpenOrderBroker()
    order = engine._submit(OrderRequest(symbol="BTC/USDT", side=OrderSide.BUY, amount=1.0))
    assert order is not None
    assert not order.is_filled


def test_submit_warns_and_returns_the_order_when_the_portfolio_rejects_the_fill():
    exchange = FakeExchange([10, 9, 8, 7, 6, 5, 7, 10])
    config = _config()
    engine = _engine(exchange, config)
    engine._last_prices["BTC/USDT"] = 10.0  # PaperBroker needs a price; skip run_once's signal

    # Buying far more than cash can cover: apply_fill raises ValueError, which _submit
    # must catch and surface as a warning rather than crash the cycle.
    order = engine._submit(
        OrderRequest(symbol="BTC/USDT", side=OrderSide.BUY, amount=1_000_000.0)
    )
    assert order is not None
    assert order.is_filled  # the paper broker filled it; the portfolio rejected booking it
    assert not engine.portfolio.has_position("BTC/USDT")


def test_run_handles_keyboard_interrupt_and_logs_the_final_snapshot(monkeypatch):
    exchange = FakeExchange([10, 9, 8, 7, 6, 5, 7, 10])
    config = _config()
    engine = _engine(exchange, config)

    def _raise_ctrl_c():
        raise KeyboardInterrupt

    engine.run_once = _raise_ctrl_c
    monkeypatch.setattr("time.sleep", lambda seconds: None)

    engine.run()  # must not propagate KeyboardInterrupt

    assert engine._running is False


def test_run_once_logs_cycle_summary_when_info_enabled():
    import logging

    exchange = FakeExchange([10, 9, 8, 7, 6, 5, 7, 10])
    config = _config()
    engine = _engine(exchange, config)
    engine.log.setLevel(logging.INFO)

    engine.run_once()  # must not raise while building/logging the snapshot


def test_on_fill_reports_only_fills_the_portfolio_booked():
    exchange = FakeExchange([10, 9, 8, 7, 6, 5, 7, 10])
    engine = _engine(exchange, _config())
    booked = []
    engine.on_fill = booked.append
    engine._last_prices["BTC/USDT"] = 10.0

    good = engine._submit(OrderRequest(symbol="BTC/USDT", side=OrderSide.BUY, amount=1.0))
    # Far more than cash can cover: the paper broker fills it, the portfolio refuses it.
    refused = engine._submit(
        OrderRequest(symbol="BTC/USDT", side=OrderSide.BUY, amount=1_000_000.0)
    )
    assert good.is_filled and refused.is_filled
    assert booked == [good]


# -- dust left by a full close --------------------------------------------------------


class _SteppedExchange(FakeExchange):
    """A venue that trades in steps of 0.01 and truncates orders to them."""

    def tradable_amount(self, symbol, amount):
        steps = int(amount / 0.01 + 1e-9)
        return steps * 0.01


def _engine_holding(exchange, amount):
    engine = _engine(exchange, _config())
    engine._last_prices["BTC/USDT"] = 10.0
    engine.portfolio.apply_fill(
        PaperBroker(lambda s: 10.0, fee_rate=0.0, slippage_pct=0.0).execute(
            OrderRequest(symbol="BTC/USDT", side=OrderSide.BUY, amount=amount)
        )
    )
    return engine


def test_full_close_writes_off_a_remnant_below_the_venue_step(caplog):
    engine = _engine_holding(_SteppedExchange([10.0] * 5), 1.2345)

    class _TruncatingBroker:
        is_paper = True

        def execute(self, request):  # the venue fills only whole steps
            order = PaperBroker(lambda s: 10.0, fee_rate=0.0, slippage_pct=0.0).execute(
                OrderRequest(symbol=request.symbol, side=request.side,
                             amount=int(request.amount / 0.01) * 0.01)
            )
            return order

    engine.broker = _TruncatingBroker()
    with caplog.at_level("INFO"):
        engine._close_position("BTC/USDT", "test")
    assert "BTC/USDT" not in engine.portfolio.positions
    assert "wrote off" in caplog.text


def test_a_failed_close_is_never_written_off():
    engine = _engine_holding(_SteppedExchange([10.0] * 5), 1.2345)

    class _FailingBroker:
        def execute(self, request):
            from crypto_bot.exchanges.base import ExchangeError

            raise ExchangeError("insufficient balance")

    engine.broker = _FailingBroker()
    engine._close_position("BTC/USDT", "test")
    assert engine.portfolio.positions["BTC/USDT"].amount == pytest.approx(1.2345)


def test_a_partial_close_keeps_the_rest_of_the_position():
    engine = _engine_holding(_SteppedExchange([10.0] * 5), 1.0)
    engine._close_position("BTC/USDT", "scale out", fraction=0.5)
    assert engine.portfolio.positions["BTC/USDT"].amount == pytest.approx(0.5)


def test_a_tradable_remnant_after_a_full_close_stays_on_the_books():
    engine = _engine_holding(_SteppedExchange([10.0] * 5), 1.0)

    class _HalfFillBroker:
        is_paper = True

        def execute(self, request):  # e.g. a partial fill, then cancelled
            return PaperBroker(lambda s: 10.0, fee_rate=0.0, slippage_pct=0.0).execute(
                OrderRequest(symbol=request.symbol, side=request.side,
                             amount=request.amount / 2)
            )

    engine.broker = _HalfFillBroker()
    engine._close_position("BTC/USDT", "test")
    assert engine.portfolio.positions["BTC/USDT"].amount == pytest.approx(0.5)


# -- one symbol failing must not disable the others' stops ----------------------------
class _PartlyDownExchange(FakeExchange):
    def __init__(self, closes):
        super().__init__(closes)
        self.down: set[str] = set()

    def fetch_candles(self, symbol, timeframe, limit=200):
        from crypto_bot.exchanges.base import ExchangeError

        if symbol in self.down:
            raise ExchangeError(f"{symbol} is halted")
        return super().fetch_candles(symbol, timeframe, limit)


def _two_symbol_engine():
    exchange = _PartlyDownExchange([10, 9, 8, 7, 6, 5, 7, 10])  # BUY at 10
    config = _config(stop_loss_pct=0.05, position_pct=0.4)
    config.symbols = ["AAA/USDT", "BTC/USDT"]
    engine = _engine(exchange, config)
    engine.run_once()
    assert set(engine.portfolio.positions) == {"AAA/USDT", "BTC/USDT"}
    exchange.set_closes([10, 10, 10, 10, 10, 10, 10, 9])  # -10%: through both stops
    return engine, exchange


def test_a_failing_symbol_does_not_stop_other_positions_being_protected(caplog):
    engine, exchange = _two_symbol_engine()
    exchange.down = {"AAA/USDT"}  # listed first, so it used to abort the cycle
    engine.run_once()
    assert set(engine.portfolio.positions) == {"AAA/USDT"}
    assert "no data for AAA/USDT this cycle; its stops were NOT checked" in caplog.text

    exchange.down = set()  # back online: its own stop fires on the next poll
    engine.run_once()
    assert engine.portfolio.positions == {}


def test_a_cycle_with_no_data_at_all_still_raises():
    from crypto_bot.exchanges.base import ExchangeError

    engine, exchange = _two_symbol_engine()
    exchange.down = {"AAA/USDT", "BTC/USDT"}
    with pytest.raises(ExchangeError, match="halted"):
        engine.run_once()
