"""
webapps/payments.py - payment provider interface.

No payment gateway is built yet: orders use the "manual" provider (the order stays pending until an
admin presses Approve in the bot). To add Razorpay, UPI or anything else later:

  1. subclass PaymentProvider and implement create_checkout() (and handle_webhook() if the provider
     calls back),
  2. register_provider(MyProvider()),
  3. set WEB_PAYMENT_PROVIDER=<its name>.

create_checkout() may return a redirect_url - the site then sends the buyer there. A webhook route
would call handle_webhook() and mark the order paid (the bot's grant code is
services/database.py -> set_timed_premium).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass


@dataclass
class Checkout:
    provider: str
    reference: str = ""                 # the provider's own id for this payment (stored as provider_ref)
    redirect_url: str | None = None     # where to send the buyer (hosted payment page), if any


@dataclass
class WebhookResult:
    order_id: str
    status: str                         # "paid" | "rejected" | "pending"
    reference: str = ""


class PaymentProvider(ABC):
    name: str = ""

    @abstractmethod
    async def create_checkout(self, order: dict) -> Checkout:
        """Start a payment for a new (pending) order."""

    async def handle_webhook(self, headers: dict, body: bytes) -> WebhookResult | None:
        """Verify and read a provider callback. Providers without callbacks keep this default."""
        raise NotImplementedError(f"{self.name} has no webhook")


class ManualProvider(PaymentProvider):
    """No online payment: the admin approves the order inside the bot."""
    name = "manual"

    async def create_checkout(self, order: dict) -> Checkout:
        return Checkout(provider=self.name)


_PROVIDERS: dict[str, PaymentProvider] = {}


def register_provider(provider: PaymentProvider) -> None:
    _PROVIDERS[provider.name] = provider


def get_provider(name: str) -> PaymentProvider:
    return _PROVIDERS.get(name) or _PROVIDERS["manual"]


register_provider(ManualProvider())
