"""
Part KASH1: money + status helpers shared by a gateway and the webhook view.

Kept out of the concrete gateway module so the webhook view (calling code)
never imports a provider, per payments/gateways/base.py.
"""

from decimal import ROUND_HALF_UP, Decimal, InvalidOperation

# data.status values Kashier documents on a webhook / status answer.
STATUS_SUCCESS = "SUCCESS"
STATUS_FAILURE = "FAILURE"
STATUS_PENDING = "PENDING"
STATUS_VOIDED = "VOIDED"
STATUS_REFUNDED = "REFUNDED"
# Anything else (CREATED, INITIATED, an empty string, ...) is not final.
NOT_FINAL_STATUSES = frozenset({"", "CREATED", "INITIATED", "PENDING", "IN_PROGRESS"})


def amount_to_cents(amount) -> int:
    """Decimal price -> integer minor units (x100), never via float."""
    cents = (Decimal(str(amount)) * 100).quantize(Decimal("1"), ROUND_HALF_UP)
    return int(cents)


def format_amount(amount) -> str:
    """Decimal price -> the "99.00" string a session body wants."""
    return f"{Decimal(str(amount)).quantize(Decimal('0.01'), ROUND_HALF_UP)}"


def normalize_amount_cents(raw, expected_cents=None):
    """
    Kashier's docs are inconsistent about whether an ``amount`` is in pounds
    ("99.00") or piasters ("9900"), so read it against the amount we expect
    for this payment.

    Returns (cents, unit) with unit "piasters", "pounds" or "unclear";
    ``cents`` is None when the value cannot be parsed at all. Callers log the
    raw value and the unit, and payments.webhooks still rejects a payment
    whose amount does not match the expected one.
    """
    if raw is None or raw == "":
        return None, "unclear"
    text = str(raw).strip()
    try:
        value = Decimal(text)
    except (InvalidOperation, TypeError, ValueError):
        return None, "unclear"
    if value < 0:
        return None, "unclear"

    if expected_cents:
        if value == expected_cents:
            return int(value), "piasters"
        if value * 100 == expected_cents:
            return int(value * 100), "pounds"

    # No usable expectation: the decimal point is the only signal that the
    # value is in pounds rather than piasters.
    if "." in text:
        return int((value * 100).quantize(Decimal("1"), ROUND_HALF_UP)), "pounds"
    return int(value), "unclear"
