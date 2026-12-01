"""Test double for the ``apify`` SDK surface the Actor uses.

Mirrors the documented SDK contract (apify-sdk-python v4): ``Actor``
async context manager, ``get_input``, ``push_data``, ``fail``,
``set_status_message``, ``get_charging_manager``; ``ChargingManager``
with ``charge`` (idempotency keys, ``ChargeResult``),
``is_event_charge_limit_reached``, ``get_pricing_info`` and
``calculate_total_charged_amount``. Used by the unit tests and the
local dry-run until the real SDK install is approved.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from decimal import Decimal


class FakeActorFail(Exception):
    """Raised by FakeActor.fail in place of the real SDK's process exit."""


@dataclass(frozen=True)
class ChargeResult:
    event_charge_limit_reached: bool
    charged_count: int
    chargeable_within_limit: dict = field(default_factory=dict)


@dataclass
class ActorPricingInfo:
    is_pay_per_event: bool
    per_event_prices: dict
    max_total_charge_usd: Decimal = Decimal("inf")


class FakeChargingManager:
    """Budget-enforcing stand-in for the SDK ChargingManager."""

    def __init__(
        self,
        *,
        pay_per_event: bool = True,
        per_event_prices: dict | None = None,
        max_total_charge_usd: Decimal = Decimal("inf"),
    ) -> None:
        self.pay_per_event = pay_per_event
        self.per_event_prices = dict(per_event_prices or {})
        self.max_total_charge_usd = max_total_charge_usd
        self.total_charged = Decimal("0")
        self.charge_calls: list[dict] = []
        self._idempotent: dict[str, int] = {}

    async def charge(
        self, event_name: str, *, count: int = 1, idempotency_key: str | None = None
    ) -> ChargeResult:
        self.charge_calls.append(
            {"event_name": event_name, "count": count, "idempotency_key": idempotency_key}
        )
        if not self.pay_per_event:
            return ChargeResult(event_charge_limit_reached=False, charged_count=0)
        if idempotency_key is not None and idempotency_key in self._idempotent:
            return ChargeResult(
                event_charge_limit_reached=self.is_event_charge_limit_reached(event_name),
                charged_count=self._idempotent[idempotency_key],
            )
        price = self.per_event_prices.get(event_name)
        if price is None:
            return ChargeResult(event_charge_limit_reached=True, charged_count=0)
        if self.total_charged + price * count > self.max_total_charge_usd:
            charged = 0
        else:
            charged = count
            self.total_charged += price * count
        if idempotency_key is not None:
            self._idempotent[idempotency_key] = charged
        return ChargeResult(
            event_charge_limit_reached=self.is_event_charge_limit_reached(event_name),
            charged_count=charged,
        )

    def is_event_charge_limit_reached(self, event_name: str) -> bool:
        if not self.pay_per_event:
            return False
        price = self.per_event_prices.get(event_name)
        if price is None:
            return True
        return self.total_charged + price > self.max_total_charge_usd

    def get_pricing_info(self) -> ActorPricingInfo:
        return ActorPricingInfo(
            is_pay_per_event=self.pay_per_event,
            per_event_prices=dict(self.per_event_prices),
            max_total_charge_usd=self.max_total_charge_usd,
        )

    def calculate_total_charged_amount(self) -> Decimal:
        return self.total_charged


class FakeActor:
    """Singleton stand-in for the SDK's ``Actor`` object."""

    log = logging.getLogger("fake_apify.actor")

    def __init__(self) -> None:
        self.reset()

    def reset(self) -> None:
        self.input_value: object = None
        self.pushed_rows: list[dict] = []
        self.fail_calls: list[dict] = []
        self.status_messages: list[str] = []
        self.charging_manager = FakeChargingManager()

    async def __aenter__(self) -> FakeActor:
        return self

    async def __aexit__(self, *exc: object) -> None:
        return None

    async def get_input(self) -> object:
        return self.input_value

    async def push_data(self, data: dict | list[dict], *, charged_event_name: str | None = None):
        rows = data if isinstance(data, list) else [data]
        self.pushed_rows.extend(rows)
        return ChargeResult(event_charge_limit_reached=False, charged_count=0)

    async def fail(self, *, exit_code: int = 1, status_message: str | None = None, **kwargs):
        self.fail_calls.append({"exit_code": exit_code, "status_message": status_message})
        raise FakeActorFail(status_message or "Actor failed")

    async def set_status_message(self, status_message: str, **kwargs) -> None:
        self.status_messages.append(status_message)

    def get_charging_manager(self) -> FakeChargingManager:
        return self.charging_manager


Actor = FakeActor()
