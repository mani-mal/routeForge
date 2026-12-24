"""LLM judge call: one pinned chat model, strict answer, cost returned to the caller."""

from __future__ import annotations

import asyncio
import secrets

from app.config.schema import PriceCfg
from app.gateway.backends.base import InferenceBackend
from app.policy.guard.adapters import GuardProtocolError, GuardVerdict
from app.policy.guard.config import JudgeCfg
from app.policy.guard.judge_prompt import build_judge_messages, parse_judge


async def judge(model_slug: str, price: PriceCfg, cfg: JudgeCfg, text: str, *,
                backend: InferenceBackend, timeout_s: float) -> tuple[GuardVerdict, float]:
    messages = build_judge_messages(cfg.policy, cfg.prompt_categories or cfg.categories,
                                    text, secrets.token_hex(8))
    res = await asyncio.wait_for(
        backend.generate(model_slug, messages, price, tier="guard", hint={},
                         params={"temperature": 0, "max_tokens": 64, "timeout": timeout_s}),
        timeout_s)
    try:
        return parse_judge(res.text, cfg.categories, cfg.declared), res.cost_usd
    except GuardProtocolError as e:
        raise GuardProtocolError(str(e), cost_usd=res.cost_usd) from None
