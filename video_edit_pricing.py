"""Server-side pricing for prompt edits inside an existing video."""
from decimal import Decimal, ROUND_CEILING

from pricing import CREDIT_PACKAGES

USD_PER_SECOND = {"aleph2": Decimal("0.28"), "gemini_omni_flash_1.2": Decimal("0.08")}


def quote_video_edit(
    *,
    duration: Decimal,
    usd_to_ngn: Decimal,
    payment_fee: Decimal,
    model: str = "aleph2",
) -> dict:
    """Quote one video edit using a verified duration and merchant-side rates.

    The caller provides the effective settlement exchange rate and the highest
    applicable payment fee. Round duration up so fractional clips are covered.
    """
    if not duration.is_finite() or not Decimal(5) <= duration <= (Decimal(5) if model == "gemini_omni_flash_1.2" else Decimal(30)):
        raise ValueError("The selected duration is outside this model’s supported range.")
    if not usd_to_ngn.is_finite() or usd_to_ngn <= 0:
        raise ValueError("A positive settlement exchange rate is required.")
    if not payment_fee.is_finite() or not Decimal(0) <= payment_fee < Decimal(1):
        raise ValueError("A valid payment fee is required.")
    if model not in USD_PER_SECOND:
        raise ValueError("Unsupported video edit model.")

    billed_seconds = int(duration.to_integral_value(rounding=ROUND_CEILING))
    provider_usd = USD_PER_SECOND[model] * billed_seconds
    buffered_cost_ngn = provider_usd * usd_to_ngn * Decimal("1.10")
    minimum_credit_value = min(
        Decimal(pack["price_ngn"]) / Decimal(pack["credits"])
        for pack in CREDIT_PACKAGES.values()
    )
    net_credit_value = minimum_credit_value * (1 - payment_fee)
    credit_cost = (buffered_cost_ngn / (net_credit_value * Decimal("0.50")))
    rounded_credits = int((credit_cost / 10).to_integral_value(rounding=ROUND_CEILING)) * 10
    return {
        "model": model,
        "billed_seconds": billed_seconds,
        "provider_usd": provider_usd,
        "credit_cost": rounded_credits,
    }
