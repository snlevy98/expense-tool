"""The one place that talks to Claude: what it refuses to send, how it reads
each kind of failure, and that money spent is always written down."""

import asyncio
import json
from decimal import Decimal

import anthropic
import httpx2
import pytest

from app.config import settings
from app.services import ai_usage, claude_client
from app.services.claude_client import ClaudeNoAnswer, ClaudeStopped

SCHEMA = {
    "type": "object", "properties": {"x": {"type": "integer"}},
    "required": ["x"], "additionalProperties": False,
}


async def ask(**kw):
    return await claude_client.ask(
        feature="categories", system="Be brief.", prompt="What is x?", schema=SCHEMA, **kw
    )


# ---------------------------------------------------------------------------
# Before anything is sent
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("name, value, says", [
    ("ANTHROPIC_API_KEY", "", "ANTHROPIC_API_KEY is not set"),
    ("ANTHROPIC_API_KEY", "   ", "ANTHROPIC_API_KEY is not set"),
    ("CLAUDE_MODEL", "", "CLAUDE_MODEL is not set"),
    ("CLAUDE_MODEL", "claude-from-the-future", "No price is known"),
    ("AI_MONTHLY_BUDGET_USD", "", "AI_MONTHLY_BUDGET_USD is not set to a number"),
    ("AI_MONTHLY_BUDGET_USD", "one dollar", "AI_MONTHLY_BUDGET_USD is not set to a number"),
    ("AI_MONTHLY_BUDGET_USD", "NaN", "AI_MONTHLY_BUDGET_USD is not set to a number"),
    ("AI_MONTHLY_BUDGET_USD", "-1", "AI_MONTHLY_BUDGET_USD is not set to a number"),
])
async def test_a_missing_or_bad_setting_stops_the_call(claude, monkeypatch, name, value, says):
    monkeypatch.setattr(settings, name, value)
    with pytest.raises(ClaudeStopped, match=says) as caught:
        await ask()
    assert caught.value.temporary is False
    assert claude.questions == []


@pytest.mark.parametrize("spent, allowed", [
    ("0.999999", True), ("1.000000", False), ("1.5", False),
])
async def test_the_cap_is_checked_before_every_call(claude, ledger, spent, allowed):
    ledger._spent = Decimal(spent)
    if allowed:
        claude.hook = lambda q: {"x": 1}
        assert await ask() == {"x": 1}
        # That call used up what was left, so the next one isn't made.
        with pytest.raises(ClaudeStopped, match=r"cap is reached \(\$1.00 of \$1.00\)"):
            await ask()
        assert len(claude.questions) == 1
    else:
        with pytest.raises(ClaudeStopped, match="cap is reached"):
            await ask()
        assert claude.questions == []


# ---------------------------------------------------------------------------
# The request and the answer
# ---------------------------------------------------------------------------

async def test_what_is_sent(claude, ledger):
    claude.hook = lambda q: {"x": 1}
    await ask(timeout=12, retries=1)
    request = claude.questions[0].request
    assert request == {
        "model": "claude-haiku-5-5",
        "max_tokens": 16_000,
        "system": "Be brief.",
        "messages": [{"role": "user", "content": "What is x?"}],
        "output_config": {
            "effort": "low", "format": {"type": "json_schema", "schema": SCHEMA},
        },
    }
    assert claude.options == {"timeout": 12, "max_retries": 1}


async def test_the_cost_of_a_call_is_recorded(claude, ledger):
    claude.hook = lambda q: {"x": 1}
    claude.tokens.input_tokens = 1_000_000
    claude.tokens.output_tokens = 100_000
    claude.tokens.cache_creation_input_tokens = 100_000
    claude.tokens.cache_read_input_tokens = 1_000_000
    await ask()
    (row,) = ledger.rows
    # $0.10 + $0.05 + $0.0125 + $0.01
    assert row["cost"] == Decimal("0.172500")
    assert (row["feature"], row["model"], row["request_id"], row["outcome"]) == (
        "categories", "claude-haiku-5-5", "req_1", "ok",
    )


@pytest.mark.parametrize("reply, outcome", [
    (("", "refusal"), "refusal"),
    (('{"x": 1', "max_tokens"), "max_tokens"),
    (('{"x": 1}', "max_tokens"), "max_tokens"),  # even if it happens to parse
    (("Sure! Here it is", "end_turn"), "bad_answer"),
    (("[1]", "end_turn"), "bad_answer"),
])
async def test_an_unusable_answer_is_still_paid_for(claude, ledger, reply, outcome):
    claude.hook = lambda q: claude.reply(*reply)
    with pytest.raises(ClaudeNoAnswer):
        await ask()
    assert [r["outcome"] for r in ledger.rows] == [outcome]
    assert ledger.rows[0]["cost"] > 0


async def test_giving_up_waiting_does_not_lose_the_record(claude, ledger):
    """The budget page cancels after a time. The money is spent by then."""
    claude.hook = lambda q: {"x": 1}
    recording, record = asyncio.Event(), ledger.record

    async def slow_record(**row):
        recording.set()
        await asyncio.sleep(0.05)
        await record(**row)

    ledger.record = slow_record
    task = asyncio.create_task(ask())
    await recording.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    await asyncio.sleep(0.1)
    assert len(ledger.rows) == 1


# ---------------------------------------------------------------------------
# Failures, as the real SDK reports them
# ---------------------------------------------------------------------------

SECRET = "MERCHANT-NAME-FROM-THE-PROMPT"


@pytest.fixture
def server(ai_settings, ledger, monkeypatch):
    """The real SDK talking to a made-up server. Counts what reaches it."""
    class Server:
        requests = 0
        answer = staticmethod(lambda request: httpx2.Response(500))

    def handle(request):
        Server.requests += 1
        assert request.url.host == "api.anthropic.com"
        return Server.answer(request)

    client = anthropic.AsyncAnthropic(
        api_key="a-made-up-key",
        http_client=anthropic.DefaultAsyncHttpxClient(transport=httpx2.MockTransport(handle)),
    )
    monkeypatch.setattr(claude_client, "_client", lambda api_key: client)
    return Server


@pytest.mark.parametrize("status, code, temporary, says, requests", [
    (400, None, False, "refused the request", 1),
    (401, None, False, "rejected the API key (401)", 1),
    (402, None, False, "out of credit or over its spend limit (402)", 1),
    (403, None, False, "isn't allowed", 1),
    (404, None, False, "doesn't know the model", 1),
    (413, None, False, "refused the request (413)", 1),
    (429, None, True, "rate limit was reached (429)", 3),
    # A spend limit also comes as a 429, and waiting a minute won't lift it.
    (429, "enforced_spend_limit_reached", False, "over its spend limit", 3),
    (500, None, True, "unavailable (500)", 3),
    (529, None, True, "unavailable (529)", 3),
])
async def test_each_error_says_what_it_is_and_nothing_else(
    server, ledger, status, code, temporary, says, requests
):
    details = {"details": {"error_code": code}} if code else {}
    server.answer = lambda request: httpx2.Response(
        status,
        headers={"retry-after-ms": "1"},
        json={"type": "error", "error": {"type": "some_error", "message": SECRET, **details}},
    )
    with pytest.raises(ClaudeStopped) as caught:
        await ask()
    assert says in caught.value.text
    assert caught.value.temporary is temporary
    assert server.requests == requests
    assert SECRET not in caught.value.text
    assert "a-made-up-key" not in caught.value.text
    assert len(caught.value.text) <= 200
    assert ledger.rows == []


@pytest.mark.parametrize("error, says", [
    (httpx2.ConnectError("no route"), "could not be reached"),
    (httpx2.ReadTimeout("too slow"), "took too long"),
])
async def test_no_connection_and_no_reply_are_temporary(server, monkeypatch, error, says):
    def fail(request):
        raise error

    server.answer = fail
    with pytest.raises(ClaudeStopped, match=says) as caught:
        await ask(retries=0)
    assert caught.value.temporary is True


async def test_the_real_sdk_accepts_the_request_and_the_answer_is_read(server, ledger):
    """The thinking block comes first, so the answer isn't simply content[0]."""
    sent = {}

    def reply(request):
        sent.update(json.loads(request.content))
        return httpx2.Response(
            200,
            headers={"request-id": "req_real"},
            json={
                "id": "msg_1", "type": "message", "role": "assistant", "model": "claude-haiku-5-5",
                "content": [
                    {"type": "thinking", "thinking": "...", "signature": "s"},
                    {"type": "text", "text": '{"x": 7}'},
                ],
                "stop_reason": "end_turn", "stop_sequence": None,
                "usage": {"input_tokens": 100, "output_tokens": 10,
                          "cache_creation_input_tokens": None, "cache_read_input_tokens": None},
            },
        )

    server.answer = reply
    assert await ask() == {"x": 7}
    assert sent["output_config"]["effort"] == "low"
    assert not {"temperature", "top_p", "top_k", "thinking"} & set(sent)
    (row,) = ledger.rows
    assert row["request_id"] == "req_real"
    assert row["tokens"] == ai_usage.Tokens(input=100, output=10)
