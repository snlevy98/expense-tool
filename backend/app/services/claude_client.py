"""
The only module that talks to Claude.

Everything else asks `ask()` for a JSON answer in a fixed shape and gets one of
three things back: the answer, `ClaudeStopped` (nothing can be asked right now:
keep the work waiting and say why) or `ClaudeNoAnswer` (Claude replied, but not
with a usable answer to this question: ask a smaller one, or give up on it).

There is no other provider to fall back to. A caller that can do without an
answer says so itself.

Error texts are shown in the app and stored on transactions, so they are built
from the error's type and status only. They never carry what Anthropic said,
what was sent, or the key.
"""

import asyncio
import json
import logging
import re
from functools import lru_cache
from typing import Any

import anthropic

from app.config import settings
from app.services import ai_usage
from app.services.ai_usage import Ledger, MonthlyLedger, Tokens

logger = logging.getLogger(__name__)

# Room for twenty rows of answers plus the thinking that comes before them.
# Thinking is billed as output and counts towards this.
MAX_TOKENS = 16_000
TIMEOUT_SECONDS = 60.0
_RETRIES = 2  # the SDK's own, for connection errors, 429 and 5xx


class ClaudeStopped(Exception):
    """No call can succeed right now. `temporary` is whether waiting might help."""

    def __init__(self, text: str, *, temporary: bool) -> None:
        super().__init__(text)
        self.text = text
        self.temporary = temporary


class ClaudeNoAnswer(Exception):
    """Claude refused, was cut off, or didn't answer in the agreed shape."""


def settings_problem(ledger: Ledger | None = None) -> str | None:
    """Why no call can be made with the settings as they are, or None."""
    if not settings.ANTHROPIC_API_KEY.strip():
        return "ANTHROPIC_API_KEY is not set"
    model = settings.CLAUDE_MODEL.strip()
    if not model:
        return "CLAUDE_MODEL is not set"
    if model not in ai_usage.PRICES:
        return f"No price is known for the model in CLAUDE_MODEL ({model[:60]})"
    if (ledger or MonthlyLedger()).cap() is None:
        return "AI_MONTHLY_BUDGET_USD is not set to a number"
    return None


async def blocked_reason(ledger: Ledger | None = None) -> str | None:
    """Why the next call would be refused before it is made, or None."""
    ledger = ledger or MonthlyLedger()
    problem = settings_problem(ledger)
    if problem:
        return problem
    cap = ledger.cap()
    spent = await ledger.spent()
    if spent >= cap:
        return f"The AI spending cap is reached (${spent:.2f} of ${cap:.2f})"
    return None


@lru_cache(maxsize=1)
def _client(api_key: str) -> anthropic.AsyncAnthropic:
    """Kept for the life of the app. Tests replace this."""
    return anthropic.AsyncAnthropic(api_key=api_key)


async def ask(
    *,
    feature: str,
    system: str,
    prompt: str,
    schema: dict[str, Any],
    ledger: Ledger | None = None,
    timeout: float = TIMEOUT_SECONDS,
    retries: int = _RETRIES,
) -> dict[str, Any]:
    """Ask for one JSON object matching `schema`. Checks the cap first and
    records the cost after."""
    ledger = ledger or MonthlyLedger()
    reason = await blocked_reason(ledger)
    if reason:
        raise ClaudeStopped(reason, temporary=False)
    model = settings.CLAUDE_MODEL.strip()

    try:
        client = _client(settings.ANTHROPIC_API_KEY.strip()).with_options(
            timeout=timeout, max_retries=retries
        )
        response = await client.messages.create(
            model=model,
            max_tokens=MAX_TOKENS,
            system=system,
            messages=[{"role": "user", "content": prompt}],
            # Thinking is left on, which is this model's default, and kept
            # short: that is what "low" is for.
            output_config={
                "effort": "low",
                "format": {"type": "json_schema", "schema": schema},
            },
        )
    except anthropic.AnthropicError as exc:
        stopped = _stopped(exc)
        logger.warning("Claude call for %s failed: %s", feature, stopped.text)
        # `from None`: the original carries Anthropic's own message.
        raise stopped from None

    answer, outcome = _read(response)
    usage = response.usage
    tokens = Tokens(
        input=usage.input_tokens or 0,
        output=usage.output_tokens or 0,
        cache_write=usage.cache_creation_input_tokens or 0,
        cache_read=usage.cache_read_input_tokens or 0,
    )
    # Shielded: the money is spent, so being cancelled here (the budget page
    # gives up after a time) must not lose the record of it.
    await asyncio.shield(
        ledger.record(
            feature=feature,
            model=model,
            tokens=tokens,
            cost=ai_usage.cost_usd(model, tokens),
            request_id=getattr(response, "_request_id", None),
            outcome=outcome,
        )
    )
    if answer is None:
        logger.warning("Claude gave no usable answer for %s: %s", feature, outcome)
        raise ClaudeNoAnswer(outcome)
    return answer


def _read(response) -> tuple[dict[str, Any] | None, str]:
    """The answer, or None, and how the call is logged."""
    if response.stop_reason != "end_turn":
        # refusal, max_tokens: the format is only promised for a full answer.
        return None, str(response.stop_reason)
    text = "".join(b.text for b in response.content if b.type == "text")
    try:
        answer = json.loads(text)
    except ValueError:
        return None, "bad_answer"
    return (answer, "ok") if isinstance(answer, dict) else (None, "bad_answer")


def _stopped(exc: anthropic.AnthropicError) -> ClaudeStopped:
    # APITimeoutError is a kind of APIConnectionError, so it goes first.
    if isinstance(exc, anthropic.APITimeoutError):
        return ClaudeStopped("Claude took too long to answer", temporary=True)
    if isinstance(exc, anthropic.APIConnectionError):
        return ClaudeStopped("Claude could not be reached", temporary=True)
    if isinstance(exc, anthropic.APIStatusError):
        status = exc.status_code
        # Anthropic's own short name for the cause, when it gives one.
        code = re.sub(r"[^a-z_]", "", exc.error_code or "")[:60]
        label = f"{status}, {code}" if code else str(status)
        if status == 402 or "spend_limit" in code:
            return ClaudeStopped(
                f"The Claude account is out of credit or over its spend limit ({label})",
                temporary=False,
            )
        if status == 429:
            return ClaudeStopped(f"Claude's rate limit was reached ({label})", temporary=True)
        if status >= 500 or status in (408, 409):
            return ClaudeStopped(f"Claude is unavailable ({label})", temporary=True)
        text = {
            400: "Claude refused the request, which is also what a reached "
                 "workspace spend limit looks like",
            401: "Claude rejected the API key",
            403: "The API key isn't allowed to do this",
            404: "Claude doesn't know the model in CLAUDE_MODEL",
        }.get(status, "Claude refused the request")
        return ClaudeStopped(f"{text} ({label})", temporary=False)
    return ClaudeStopped(f"The Claude call failed ({type(exc).__name__})", temporary=False)
