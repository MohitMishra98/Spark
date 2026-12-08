"""
Token cost estimation helper for Spark LLM turns.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any

# USD per 1M tokens: (input_per_1m, output_per_1m)
_MODEL_PRICING_PER_1M: dict[str, tuple[Decimal, Decimal]] = {
    "anthropic:claude-sonnet-4-5": (Decimal("3.00"), Decimal("15.00")),
    "anthropic:claude-haiku-4-5": (Decimal("0.80"), Decimal("4.00")),
    "anthropic:claude-opus-4-1": (Decimal("15.00"), Decimal("75.00")),
    "openai:gpt-4.1": (Decimal("2.00"), Decimal("8.00")),
    "openai:gpt-4o": (Decimal("2.50"), Decimal("10.00")),
    "google-gla:gemini-2.5-pro": (Decimal("1.25"), Decimal("10.00")),
}
_DEFAULT_PRICING = (Decimal("3.00"), Decimal("15.00"))


def estimate_cost_usd(model_name: str, usage: Any) -> Decimal:
    """Estimate USD cost for a single turn's token usage."""
    if usage is None:
        return Decimal("0.0")
    input_tokens = int(getattr(usage, "input_tokens", 0) or 0)
    output_tokens = int(getattr(usage, "output_tokens", 0) or 0)

    input_rate, output_rate = _MODEL_PRICING_PER_1M.get(model_name, _DEFAULT_PRICING)
    one_million = Decimal("1000000")
    cost = (Decimal(input_tokens) * input_rate / one_million) + (
        Decimal(output_tokens) * output_rate / one_million
    )
    return cost.quantize(Decimal("0.000001"))
