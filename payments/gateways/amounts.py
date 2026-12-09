"""
Part XPAY1: money helpers shared by a gateway and the webhook view.

Kept out of the concrete gateway module so the webhook view (calling code)
never imports a provider, per payments/gateways/base.py.

XPay speaks integer minor units everywhere (``unitAmount`` / ``amountTotal``
are piasters for EGP), so the only conversion this system needs is
price -> cents.
"""

from decimal import ROUND_HALF_UP, Decimal


def amount_to_cents(amount) -> int:
    """Decimal price -> integer minor units (x100), never via float."""
    cents = (Decimal(str(amount)) * 100).quantize(Decimal("1"), ROUND_HALF_UP)
    return int(cents)
