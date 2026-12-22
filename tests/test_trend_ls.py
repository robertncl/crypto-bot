from __future__ import annotations

import pytest

from crypto_bot.core.models import Candle, SignalType
from crypto_bot.strategies.trend_ls import TrendLongShort


def _ohlc(closes: list[float]) -> list[Candle]:
    """Candles whose high/low straddle the close, so ADX/Donchian have real range."""
    return [
        Candle(1_000_000 + i * 60_000, c, c * 1.01, c * 0.99, c, 1.0)
        for i, c in enumerate(closes)
    ]


def _params(**over):
    base = {"lookback": 5, "adx_period": 5, "adx_threshold": 0.0, "trend_period": 0}
    base.update(over)
    return base


def test_breakout_above_channel_goes_long():
    # A steady climb, then a decisive new high.
    closes = [10.0 + i * 0.5 for i in range(40)] + [60.0]
    sig = TrendLongShort(_params()).generate(_ohlc(closes))
    assert sig.type == SignalType.BUY
    assert "broke" in sig.reason and "high" in sig.reason


def test_breakdown_below_channel_goes_short():
    closes = [60.0 - i * 0.5 for i in range(40)] + [10.0]
    sig = TrendLongShort(_params()).generate(_ohlc(closes))
    assert sig.type == SignalType.SELL
    assert "low" in sig.reason


def test_adx_filter_suppresses_signals_in_chop():
    # Oscillating series: a break happens, but trend strength is weak.
    closes = [100.0 + (2.0 if i % 2 else -2.0) for i in range(40)] + [104.0]
    permissive = TrendLongShort(_params(adx_threshold=0.0)).generate(_ohlc(closes))
    strict = TrendLongShort(_params(adx_threshold=90.0)).generate(_ohlc(closes))
    assert strict.type == SignalType.HOLD
    # The threshold is doing the work, not an absence of a break.
    assert permissive.type in (SignalType.BUY, SignalType.SELL)


def test_regime_filter_blocks_counter_trend_breaks():
    # Long downtrend, then a single pop that breaks the short-term high while price is
    # still far below the slow EMA: the regime filter must veto the long.
    closes = [100.0 - i for i in range(60)] + [48.0]
    blocked = TrendLongShort(_params(trend_period=50)).generate(_ohlc(closes))
    allowed = TrendLongShort(_params(trend_period=0)).generate(_ohlc(closes))
    assert blocked.type == SignalType.HOLD
    assert allowed.type == SignalType.BUY


def test_holds_below_warmup():
    strat = TrendLongShort(_params())
    assert strat.generate(_ohlc([10.0] * 3)).type == SignalType.HOLD


def test_warmup_covers_every_filter():
    strat = TrendLongShort({"lookback": 20, "adx_period": 14, "trend_period": 100})
    assert strat.warmup == 100  # the slow EMA dominates here
    strat = TrendLongShort({"lookback": 20, "adx_period": 30, "trend_period": 10})
    assert strat.warmup == 60  # 2 * adx_period dominates


def test_flat_market_produces_no_signal():
    assert TrendLongShort(_params()).generate(_ohlc([100.0] * 40)).type == SignalType.HOLD


def test_rejects_invalid_params():
    for bad in ({"lookback": 0}, {"adx_period": 0}, {"adx_threshold": 100}, {"trend_period": -1}):
        with pytest.raises(ValueError):
            TrendLongShort(bad)


def test_is_registered():
    from crypto_bot.strategies.registry import build_strategy

    assert isinstance(build_strategy("trend_ls", {}), TrendLongShort)


def test_hold_when_channel_not_yet_defined(monkeypatch):
    # highest()/lowest() are provably defined at the compared bar for every input at
    # exactly `warmup` candles (same reasoning as breakout's own guard), so this branch
    # is unreachable with well-formed data. Force it via the indicator calls to prove
    # the guard still holds if that invariant were ever violated.
    import crypto_bot.strategies.trend_ls as mod

    monkeypatch.setattr(mod, "highest", lambda values, period: [None] * len(values))
    monkeypatch.setattr(mod, "lowest", lambda values, period: [None] * len(values))
    params = {"lookback": 5, "adx_period": 3, "adx_threshold": 0, "trend_period": 0}
    strategy = TrendLongShort(params)
    candles = _ohlc([float(i) for i in range(1, strategy.warmup + 1)])
    assert strategy.generate(candles).type == SignalType.HOLD


def test_channel_from_the_tail_matches_the_full_window_bit_for_bit():
    # generate() feeds highest/lowest only the last lookback+1 bars. That is exact only
    # because a rolling extreme has no memory beyond its window; pin it down.
    import random

    from crypto_bot.indicators.ta import highest, lowest

    rnd = random.Random(7)
    for _ in range(300):
        n = rnd.randint(2, 260)
        values = [rnd.choice([rnd.uniform(1, 100), 50.0]) for _ in range(n)]
        lookback = rnd.randint(1, n - 1)
        tail = values[-(lookback + 1):]
        assert highest(tail, lookback)[-2] == highest(values, lookback)[-2]
        assert lowest(tail, lookback)[-2] == lowest(values, lookback)[-2]


def test_signals_match_a_full_window_reference_on_random_walks():
    import random

    from crypto_bot.indicators.ta import adx, ema, highest, lowest

    def reference(strategy, candles):
        highs = [c.high for c in candles]
        lows = [c.low for c in candles]
        closes = [c.close for c in candles]
        strength = adx(highs, lows, closes, strategy.adx_period)[-1]
        if strength is None or strength < strategy.adx_threshold:
            return SignalType.HOLD
        hi = highest(highs, strategy.lookback)[-2]
        lo = lowest(lows, strategy.lookback)[-2]
        regime = ema(closes, strategy.trend_period)[-1] if strategy.trend_period else None
        if closes[-1] > hi and (regime is None or closes[-1] > regime):
            return SignalType.BUY
        if closes[-1] < lo and (regime is None or closes[-1] < regime):
            return SignalType.SELL
        return SignalType.HOLD

    rnd = random.Random(11)
    checked = 0
    for params in ({"lookback": 20, "adx_threshold": 10, "trend_period": 50},
                   {"lookback": 5, "adx_threshold": 0, "trend_period": 0},
                   {"lookback": 55, "adx_period": 7, "adx_threshold": 15}):
        strategy = TrendLongShort(params)
        price, candles = 100.0, []
        for i in range(400):
            o = price
            price *= 1 + rnd.gauss(0, 0.02)
            candles.append(Candle(i * 60_000, o, max(o, price) * 1.003,
                                  min(o, price) * 0.997, price, 1.0))
            window = candles[-200:]
            if len(window) >= strategy.warmup:
                assert strategy.generate(window).type == reference(strategy, window)
                checked += 1
    assert checked > 900


def test_a_bar_inside_the_channel_never_pays_for_adx_or_the_ema(monkeypatch):
    import crypto_bot.strategies.trend_ls as mod

    def _unexpected(*args):
        raise AssertionError("computed for a bar that did not break the channel")

    monkeypatch.setattr(mod, "adx", _unexpected)
    monkeypatch.setattr(mod, "ema", _unexpected)
    strategy = TrendLongShort({"lookback": 5, "adx_period": 3, "trend_period": 10})
    candles = _ohlc([100.0, 104.0, 96.0] * 10 + [100.0])
    assert strategy.generate(candles).type == SignalType.HOLD
