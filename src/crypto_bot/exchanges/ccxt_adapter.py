"""ccxt-backed implementation of :class:`ExchangeAdapter`.

This single adapter speaks to Binance, Bybit, Coinbase and 100+ other venues, because
ccxt normalizes their REST APIs. ``ccxt`` is imported lazily (only when this module is
imported) so the rest of the bot — and its unit tests — run without the dependency.
"""

from __future__ import annotations

from crypto_bot.core.models import Candle, Order, OrderRequest, OrderStatus, OrderType
from crypto_bot.exchanges.base import ExchangeAdapter, ExchangeError, OrderOutcomeUnknown

try:
    import ccxt
except ImportError as exc:  # pragma: no cover - exercised only without the dep installed
    raise ImportError(
        "ccxt is required for live/paper exchange access. Install it with "
        "`pip install ccxt` (or `pip install -r requirements.txt`)."
    ) from exc


_CCXT_STATUS = {
    "closed": OrderStatus.FILLED,
    "filled": OrderStatus.FILLED,
    "open": OrderStatus.OPEN,
    "canceled": OrderStatus.CANCELED,
    "cancelled": OrderStatus.CANCELED,
    "rejected": OrderStatus.REJECTED,
    "expired": OrderStatus.CANCELED,
}

# Failures of create_order after which the order may nevertheless be live: the request (or
# only its reply) was lost. The exceptions are network-class errors that ccxt raises for
# an explicit refusal, where nothing was placed.
_OUTCOME_UNKNOWN = (ccxt.NetworkError, ccxt.BadResponse)
_REFUSED = (ccxt.DDoSProtection, ccxt.RateLimitExceeded, ccxt.InvalidNonce, ccxt.OnMaintenance)


class CCXTAdapter(ExchangeAdapter):
    def __init__(
        self,
        exchange_id: str,
        *,
        api_key: str | None = None,
        secret: str | None = None,
        password: str | None = None,
        sandbox: bool = False,
        options: dict | None = None,
    ) -> None:
        # ccxt.exchanges lists real venue ids; hasattr() would also accept any other module
        # attribute (helpers, base classes) as an "exchange".
        if exchange_id not in ccxt.exchanges or not hasattr(ccxt, exchange_id):
            raise ExchangeError(
                f"unknown ccxt exchange id {exchange_id!r}. "
                "See https://docs.ccxt.com for the list of supported ids."
            )
        config: dict = {"enableRateLimit": True}
        if api_key:
            config["apiKey"] = api_key
        if secret:
            config["secret"] = secret
        if password:
            config["password"] = password
        if options:
            config["options"] = options

        self.name = exchange_id
        self.client = getattr(ccxt, exchange_id)(config)

        if sandbox:
            try:
                self.client.set_sandbox_mode(True)
            except Exception as exc:  # ccxt raises NotSupported for venues without a testnet
                raise ExchangeError(
                    f"{exchange_id} does not support sandbox/testnet mode via ccxt"
                ) from exc

    @property
    def has_credentials(self) -> bool:
        return bool(self.client.apiKey and self.client.secret)

    def load_markets(self) -> dict:
        try:
            return self.client.load_markets()
        except ccxt.BaseError as exc:
            raise ExchangeError(f"failed to load markets on {self.name}: {exc}") from exc

    def fetch_candles(
        self, symbol: str, timeframe: str, limit: int = 200, since: int | None = None
    ) -> list[Candle]:
        try:
            rows = self.client.fetch_ohlcv(symbol, timeframe=timeframe, limit=limit, since=since)
        except ccxt.BaseError as exc:
            raise ExchangeError(f"fetch_ohlcv failed for {symbol} on {self.name}: {exc}") from exc
        try:
            return [Candle.from_ccxt(row) for row in rows]
        except (TypeError, ValueError) as exc:  # e.g. a null price in a halted market's row
            raise ExchangeError(f"malformed candle for {symbol} on {self.name}: {exc}") from exc

    def fetch_last_price(self, symbol: str) -> float:
        try:
            ticker = self.client.fetch_ticker(symbol)
        except ccxt.BaseError as exc:
            raise ExchangeError(f"fetch_ticker failed for {symbol} on {self.name}: {exc}") from exc
        last = ticker.get("last") or ticker.get("close")
        if last is None:
            raise ExchangeError(f"no last price available for {symbol} on {self.name}")
        return float(last)

    def fetch_funding_rate(self, symbol: str) -> float | None:
        """Current funding rate for a perp, or None if this market/venue has none.

        Failures are swallowed to None rather than raised: funding is an *enrichment*, and
        a venue hiccup here should degrade the strategy to its configured fallback rather
        than kill a polling cycle that could still manage open positions.
        """
        fetcher = getattr(self.client, "fetch_funding_rate", None)
        if not callable(fetcher) or not self.client.has.get("fetchFundingRate"):
            return None
        try:
            info = fetcher(symbol)
        except ccxt.BaseError:
            return None
        rate = info.get("fundingRate") if isinstance(info, dict) else None
        return float(rate) if rate is not None else None

    def fetch_balance(self) -> dict[str, float]:
        try:
            balances = self.client.fetch_balance()
        except ccxt.BaseError as exc:
            raise ExchangeError(f"fetch_balance failed on {self.name}: {exc}") from exc
        free = balances.get("free", {})
        return {cur: float(amt) for cur, amt in free.items() if amt}

    def create_order(self, request: OrderRequest) -> Order:
        if not self.has_credentials:
            raise ExchangeError(
                f"cannot place a live order on {self.name} without API credentials"
            )
        price = request.price if request.type == OrderType.LIMIT else None
        # Spot venues have no positions and reject the flag, so only contracts get it.
        flags = [{"reduceOnly": True}] if request.reduce_only and self._is_contract(
            request.symbol) else []
        try:
            raw = self.client.create_order(
                request.symbol,
                request.type.value,
                request.side.value,
                request.amount,
                price,
                *flags,
            )
        except ccxt.BaseError as exc:
            unknown = isinstance(exc, _OUTCOME_UNKNOWN) and not isinstance(exc, _REFUSED)
            error = OrderOutcomeUnknown if unknown else ExchangeError
            raise error(
                f"create_order failed for {request.symbol} on {self.name}: {exc}"
            ) from exc
        try:
            return self._parse_order(raw, request)
        except (AttributeError, TypeError, ValueError) as exc:
            raise OrderOutcomeUnknown(
                f"unreadable order response for {request.symbol} on {self.name}: {exc}"
            ) from exc

    def _is_contract(self, symbol: str) -> bool:
        market = (getattr(self.client, "markets", None) or {}).get(symbol) or {}
        return bool(market.get("contract"))

    def fetch_leverage(self, symbol: str) -> float | None:
        """Highest of the long/short leverage the account has set for ``symbol``.

        None when the venue cannot report it or the lookup fails: the caller decides how
        cautious to be about an unverifiable setting.
        """
        if not self.client.has.get("fetchLeverage"):
            return None
        try:
            info = self.client.fetch_leverage(symbol)
        except ccxt.BaseError:
            return None
        values = [
            float(info[key])
            for key in ("longLeverage", "shortLeverage", "leverage")
            if isinstance(info, dict) and info.get(key) is not None
        ]
        return max(values) if values else None

    def fetch_order(self, order_id: str, request: OrderRequest) -> Order:
        # Bybit unified accounts refuse fetchOrder unless the caller acknowledges that
        # only the account's last 500 orders are visible — always true for an order the
        # bot has just placed. Other venues would reject the unknown parameter.
        params = {"acknowledged": True} if self.name == "bybit" else {}
        try:
            raw = self.client.fetch_order(order_id, request.symbol, params)
        except ccxt.BaseError as exc:
            raise ExchangeError(
                f"fetch_order failed for {order_id} on {self.name}: {exc}"
            ) from exc
        order = self._parse_order(raw, request)
        if order.id is None:
            order.id = order_id
        return order

    def cancel_order(self, order_id: str, symbol: str) -> None:
        try:
            self.client.cancel_order(order_id, symbol)
        except ccxt.BaseError as exc:
            raise ExchangeError(f"cancel_order failed on {self.name}: {exc}") from exc

    def tradable_amount(self, symbol: str, amount: float) -> float:
        """``amount`` truncated to the venue's amount step; 0.0 if it is below one step.

        Anything other than ccxt's "below the minimum precision" answer (markets not
        loaded, an unknown symbol) returns ``amount`` unchanged: the caller writes off a
        position only on a definite "too small to trade", never on an unknown.
        """
        try:
            return float(self.client.amount_to_precision(symbol, amount))
        except ccxt.InvalidOrder:
            return 0.0
        except Exception:
            return amount

    def close(self) -> None:
        closer = getattr(self.client, "close", None)
        if callable(closer):
            try:
                closer()
            except Exception:  # pragma: no cover - best-effort cleanup
                pass

    @staticmethod
    def _parse_order(raw: dict, request: OrderRequest) -> Order:
        status = _CCXT_STATUS.get(str(raw.get("status")).lower(), OrderStatus.OPEN)
        fee, base_fee = _split_fees(raw, raw.get("symbol") or request.symbol)
        return Order(
            symbol=raw.get("symbol", request.symbol),
            side=request.side,
            amount=float(raw.get("amount") or request.amount),
            type=request.type,
            status=status,
            filled=float(raw.get("filled") or 0.0),
            average_price=float(raw["average"]) if raw.get("average") else raw.get("price"),
            fee=fee,
            base_fee=base_fee,
            id=str(raw.get("id")) if raw.get("id") is not None else None,
            timestamp=int(raw.get("timestamp") or 0),
            info=raw,
        )


def _split_fees(raw: dict, symbol: str) -> tuple[float, float]:
    """``(quote_fee, base_fee)`` of a ccxt order, sorted by the currency each was paid in.

    Treating every fee as quote currency mis-books spot buys on venues that charge the
    fee in the coin received: the ledger would then hold more coin than the account,
    and the full-size sell that closes the position (a stop-loss included) would be
    refused for insufficient balance. Fees paid in a third currency (an exchange-token
    discount such as BNB) touch neither the position nor the quote cash, so they are
    left out. A fee with no currency is assumed to be quote, as before.
    """
    fee_obj = raw.get("fee")
    if isinstance(fee_obj, dict) and fee_obj.get("cost") is not None:
        entries = [fee_obj]
    else:
        entries = [f for f in raw.get("fees") or [] if isinstance(f, dict)]
    base, _, rest = symbol.partition("/")
    quote, _, settle = rest.partition(":")
    in_quote = in_base = 0.0
    for entry in entries:
        cost = float(entry.get("cost") or 0.0)
        currency = entry.get("currency")
        if currency is None or currency in (quote, settle):
            in_quote += cost
        elif currency == base:
            in_base += cost
    return in_quote, in_base
