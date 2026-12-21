"""Money in naira first (docs/nasuru-ai/ui/principles.md B4).

Every foreign amount a candidate sees is converted here, and the conversion
carries its own provenance: which rate, which kind, what date, from where. A
page can then say "₦1.5m at ₦1,378/$ (card rate, 3 Aug 2026)" and mean it.
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import date
from decimal import ROUND_HALF_UP, Decimal

from .models import FxRate

# The rate a candidate will actually be charged comes first.
KIND_PREFERENCE = (FxRate.Kind.CARD, FxRate.Kind.OFFICIAL, FxRate.Kind.MARKET)


class NoRate(LookupError):
    """No rate is recorded for this currency."""


@dataclass(frozen=True)
class Converted:
    amount: Decimal
    currency: str
    converted: Decimal
    quote: str
    rate: Decimal
    kind: str
    as_of: date
    source_name: str
    source_url: str
    is_stale: bool

    def as_dict(self) -> dict:
        return {
            "amount": str(self.amount),
            "currency": self.currency,
            "converted": str(self.converted),
            "quote": self.quote,
            "rate": str(self.rate),
            "kind": self.kind,
            "as_of": self.as_of.isoformat(),
            "source_name": self.source_name,
            "source_url": self.source_url,
            "is_stale": self.is_stale,
        }


#: Rates looked up inside :func:`cached_rates`, so scoring hundreds of
#: programmes reads each rate once. ``None`` records a missing rate.
_rates: ContextVar[dict[tuple, FxRate | None] | None] = ContextVar("fx_rates", default=None)


@contextmanager
def cached_rates() -> Iterator[None]:
    token = _rates.set({})
    try:
        yield
    finally:
        _rates.reset(token)


def latest_rate(base: str, quote: str = "NGN", kind: str | None = None) -> FxRate:
    cache = _rates.get()
    if cache is None:
        return _latest_rate(base, quote, kind)
    key = (base.upper(), quote.upper(), kind)
    if key not in cache:
        try:
            cache[key] = _latest_rate(base, quote, kind)
        except NoRate:
            cache[key] = None
    rate = cache[key]
    if rate is None:
        raise NoRate(f"No rate recorded for {base.upper()}/{quote.upper()}.")
    return rate


def _latest_rate(base: str, quote: str = "NGN", kind: str | None = None) -> FxRate:
    base, quote = base.upper(), quote.upper()
    kinds = (kind,) if kind else KIND_PREFERENCE
    for candidate in kinds:
        rate = (
            FxRate.objects.select_related("source")
            .filter(base=base, quote=quote, kind=candidate)
            .order_by("-as_of")
            .first()
        )
        if rate is not None:
            return rate
    raise NoRate(f"No {'/'.join(kinds)} rate recorded for {base}/{quote}.")


def convert(amount, currency: str, quote: str = "NGN", kind: str | None = None) -> Converted:
    currency, quote = currency.upper(), quote.upper()
    amount = Decimal(str(amount))
    if currency == quote:
        raise ValueError("Nothing to convert: the amount is already in the target currency.")
    rate = latest_rate(currency, quote, kind)
    converted = (amount * rate.rate).quantize(Decimal("1"), rounding=ROUND_HALF_UP)
    return Converted(
        amount=amount,
        currency=currency,
        converted=converted,
        quote=quote,
        rate=rate.rate,
        kind=rate.kind,
        as_of=rate.as_of,
        source_name=rate.source.name,
        source_url=rate.source.url,
        is_stale=rate.is_stale,
    )
