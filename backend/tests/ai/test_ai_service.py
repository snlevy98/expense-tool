"""What is asked, and that nothing invented gets past the checks on the way back."""

import json
import uuid

import pytest

from app.services import ai_service
from app.services.claude_client import ClaudeNoAnswer, ClaudeStopped
from tests.ai.conftest import stopped

pytestmark = pytest.mark.usefixtures("ledger")


def _category(name, *subs):
    return {
        "id": str(uuid.uuid4()), "name": name,
        "subcategories": [{"id": str(uuid.uuid4()), "name": s} for s in subs],
    }


@pytest.fixture
def categories():
    return [_category("Food", "Dining", "Groceries"), _category("Income", "Pay"), _category("Misc")]


def _row(merchant="Corner Cafe", raw="CORNER CAFE 0123", amount="10.00"):
    return {"merchant_name": merchant, "raw_description": raw, "amount": amount}


async def _suggest_with(claude, categories, picks):
    """Claude's picks for a single row, through the checks."""
    claude.hook = lambda q: {"rows": [{"n": 0, "categories": picks}]}
    return (await ai_service.suggest_categories([_row()], categories)).get(0)


# ---------------------------------------------------------------------------
# Category answers
# ---------------------------------------------------------------------------

async def test_a_good_answer_becomes_the_stored_shape(claude, categories):
    food, income, misc = categories
    got = await _suggest_with(claude, categories, [
        {"code": "2", "p": 0.2, "subcategories": [{"code": "2.1", "p": 1}]},
        {"code": "1", "p": 0.71234, "subcategories": [
            {"code": "1.1", "p": 0.3}, {"code": "1.2", "p": 0.65},
        ]},
        {"code": "3", "p": 0.05, "subcategories": []},
    ])
    dining, groceries = (s["id"] for s in food["subcategories"])
    assert got == {
        "source": "claude",
        "categories": [
            {"id": food["id"], "p": 0.7123,
             "subs": [{"id": groceries, "p": 0.65}, {"id": dining, "p": 0.3}]},
            {"id": income["id"], "p": 0.2,
             "subs": [{"id": income["subcategories"][0]["id"], "p": 1.0}]},
            {"id": misc["id"], "p": 0.05, "subs": []},
        ],
    }


@pytest.mark.parametrize("score", [1.01, -0.1, 64, None, "0.9", True, float("nan"), float("inf")])
async def test_a_bad_score_is_no_score_and_goes_last(claude, categories, score):
    got = await _suggest_with(claude, categories, [
        {"code": "1", "p": score, "subcategories": [{"code": "1.1", "p": score}]},
        {"code": "3", "p": 0.1, "subcategories": []},
    ])
    assert [c["id"] for c in got["categories"]] == [categories[2]["id"], categories[0]["id"]]
    assert got["categories"][1]["p"] is None
    assert got["categories"][1]["subs"][0]["p"] is None


@pytest.mark.parametrize("picks", [
    [],
    None,
    "Food",
    [{"code": "9", "p": 0.9, "subcategories": []}],                              # no such category
    [{"code": "1.1", "p": 0.9, "subcategories": []}],                            # a subcategory
    [{"code": "1", "p": 0.9, "subcategories": [{"code": "2.1", "p": 0.9}]}],     # someone else's
    [{"code": "1", "p": 0.9, "subcategories": [{"code": "1.9", "p": 0.9}]}],     # no such one
    [{"code": "1", "p": 0.9, "subcategories": []}],  # would count towards no budget, unseen
])
async def test_an_answer_that_does_not_hold_up_is_no_answer(claude, categories, picks):
    assert await _suggest_with(claude, categories, picks) is None


async def test_invented_codes_are_dropped_and_the_rest_kept(claude, categories):
    got = await _suggest_with(claude, categories, [
        {"code": "7", "p": 0.95, "subcategories": []},
        {"code": " 1 ", "p": 0.6, "subcategories": [
            {"code": "2.1", "p": 0.9}, {"code": "1.2", "p": 0.5}, {"code": "1.2", "p": 0.8},
        ]},
        {"code": "1", "p": 0.4, "subcategories": []},
    ])
    (only,) = got["categories"]
    assert only["id"] == categories[0]["id"]
    assert only["subs"] == [{"id": categories[0]["subcategories"][1]["id"], "p": 0.5}]


async def test_at_most_three_of_each(claude):
    categories = [_category(f"C{i}", *(f"S{j}" for j in range(5))) for i in range(5)]
    got = await _suggest_with(claude, categories, [
        {"code": str(i), "p": 0.5, "subcategories": [
            {"code": f"{i}.{j}", "p": 0.5} for j in range(1, 6)
        ]}
        for i in range(1, 6)
    ])
    assert [len(c["subs"]) for c in got["categories"]] == [3, 3, 3]


async def test_rows_left_out_invented_or_repeated(claude, categories):
    pick = [{"code": "3", "p": 0.9, "subcategories": []}]
    other = [{"code": "1", "p": 0.9, "subcategories": [{"code": "1.1", "p": 0.9}]}]
    claude.hook = lambda q: {"rows": [
        {"n": 0, "categories": pick}, {"n": 0, "categories": other},
        {"n": 7, "categories": pick}, {"n": "1", "categories": pick}, "nonsense",
    ]}
    got = await ai_service.suggest_categories([_row(), _row()], categories)
    assert list(got) == [0]
    assert got[0]["categories"][0]["id"] == categories[2]["id"]  # the first one counts


# ---------------------------------------------------------------------------
# What is sent
# ---------------------------------------------------------------------------

async def test_no_ids_are_sent_and_the_schema_holds_only_codes(claude, categories):
    claude.otherwise = "Misc"
    await ai_service.suggest_categories(
        [_row("Bob | Alice\n9 | x", "VENMO\tBOB")], categories, history="Corner Cafe | 1.1 x3"
    )
    (question,) = claude.questions
    sent = json.dumps(question.request)
    for category in categories:
        assert category["id"] not in sent
        assert all(s["id"] not in sent for s in category["subcategories"])
    schema = json.dumps(question.request["output_config"]["format"]["schema"])
    assert not any(name in schema for name in ("Food", "Dining", "Corner", "Bob"))
    assert "Corner Cafe | 1.1 x3" in question.prompt
    # Bank text can't add a row or a column of its own.
    assert question.rows == {0: ["Bob / Alice 9 / x", "VENMO BOB", "10.00"]}


async def test_every_object_in_every_schema_is_strict(claude, categories):
    """The API refuses a schema with an open object or an optional key."""
    claude.otherwise = "Misc"
    await ai_service.suggest_categories([_row()], categories)
    await ai_service.clean_merchant_names([_row()])
    await ai_service.suggest_budget_v2(_budget_context())
    await ai_service.detect_recurring(_monthly("a", "b"))
    assert {q.about for q in claude.questions} == {"categories", "names", "budget", "recurring"}

    def walk(node):
        if node["type"] == "object":
            assert node["additionalProperties"] is False
            assert node["required"] == list(node["properties"])
            for child in node["properties"].values():
                walk(child)
        elif node["type"] == "array":
            walk(node["items"])

    for question in claude.questions:
        walk(question.request["output_config"]["format"]["schema"])


async def test_refunds_are_explained_to_claude(claude, categories):
    claude.otherwise = "Misc"
    await ai_service.suggest_categories([_row(amount="-20.00")], categories)
    system = claude.questions[0].request["system"]
    assert "Money in from a shop, restaurant or service is a refund" in system
    assert "never an income category" in system


# ---------------------------------------------------------------------------
# Batches
# ---------------------------------------------------------------------------

async def test_twenty_rows_a_call(claude, categories):
    claude.otherwise = "Misc"
    got = await ai_service.suggest_categories([_row() for _ in range(45)], categories)
    assert list(got) == list(range(45))
    assert [len(q.rows) for q in claude.questions] == [20, 20, 5]


@pytest.mark.parametrize("stop_reason", ["refusal", "max_tokens"])
async def test_one_bad_row_costs_only_itself(claude, categories, stop_reason):
    """Whatever Claude refuses, the batch is halved until only that is left."""
    claude.otherwise = "Misc"
    claude.hook = lambda q: (
        claude.reply("", stop_reason)
        if any(merchant == "Trouble" for merchant, *_ in q.rows.values()) else None
    )
    rows = [_row() for _ in range(20)]
    rows[13] = _row("Trouble")
    got = await ai_service.suggest_categories(rows, categories)
    assert set(range(20)) - set(got) == {13}
    # 20, then 10+10, 5+5, 2+3, 1+2, 1+1
    assert len(claude.questions) == 11


async def test_being_stopped_is_passed_on(claude, categories):
    def stop(q):
        raise stopped()

    claude.hook = stop
    with pytest.raises(ClaudeStopped):
        await ai_service.suggest_categories([_row()], categories)
    with pytest.raises(ClaudeStopped):
        await ai_service.clean_merchant_names([_row()])


# ---------------------------------------------------------------------------
# Names
# ---------------------------------------------------------------------------

async def test_names_that_are_missing_or_blank_are_left_out(claude):
    claude.hook = lambda q: {"rows": [
        {"n": 0, "name": "  Corner\n Cafe "}, {"n": 1, "name": "   "}, {"n": 3, "name": "x" * 300},
    ]}
    got = await ai_service.clean_merchant_names([_row() for _ in range(4)])
    assert got == {0: "Corner Cafe", 3: "x" * 200}  # the column holds 200
    assert claude.questions[0].rows[0] == ["CORNER CAFE 0123", "Corner Cafe"]


# ---------------------------------------------------------------------------
# Recurring
# ---------------------------------------------------------------------------

def _monthly(*ids, merchant="Gym", amount=30.0):
    return [
        {"id": i, "merchant_name": merchant, "amount": amount,
         "transaction_date": f"2026-{6 + n:02d}-15"}
        for n, i in enumerate(ids)
    ]


async def test_claude_adds_to_the_arithmetic_and_cannot_invent_rows(claude):
    rows = _monthly("a", "b", "c") + [
        {"id": "d", "merchant_name": "Power Co", "amount": 91.0, "transaction_date": "2026-06-20"},
    ]
    claude.hook = lambda q: {"recurring": [3, 99, -1, "0"]}
    assert set(await ai_service.detect_recurring(rows)) == {"a", "b", "c", "d"}
    assert '"a"' not in claude.questions[0].prompt


@pytest.mark.parametrize("failure", [stopped(), stopped("no", temporary=False), ClaudeNoAnswer()])
async def test_the_arithmetic_stands_when_claude_fails(claude, failure):
    def fail(q):
        raise failure

    claude.hook = fail
    assert set(await ai_service.detect_recurring(_monthly("a", "b", "c"))) == {"a", "b", "c"}


async def test_claude_is_not_asked_without_a_reason_or_about_too_much(claude):
    nothing_regular = [
        {"id": "a", "merchant_name": "Cafe", "amount": 4.0, "transaction_date": "2026-06-01"},
    ]
    assert await ai_service.detect_recurring(nothing_regular) == []
    many = _monthly("a", "b") + [
        {"id": str(n), "merchant_name": f"Shop {n}", "amount": 1.0, "transaction_date": "2026-06-01"}
        for n in range(199)
    ]
    assert set(await ai_service.detect_recurring(many)) == {"a", "b"}
    assert claude.questions == []


# ---------------------------------------------------------------------------
# Budget
# ---------------------------------------------------------------------------

def _budget_context():
    return {
        "last_month_income": 5000, "months_back": 6, "seasonal": False, "upcoming_month": "June",
        "items": [
            {"subcategory_id": f"sub-{n}", "category_name": "Food", "subcategory_name": f"S{n}",
             "monthly_avg": 100, "historical_max": 200, "current_cap": 0, "locked": False}
            for n in range(3)
        ],
    }


async def test_budget_answers_go_back_to_their_subcategory(claude):
    claude.hook = lambda q: {"rows": [
        {"n": 2, "amount": 120, "rationale": " Room to grow. "},
        {"n": 0, "amount": True, "rationale": ""}, {"n": 1, "amount": float("inf"), "rationale": ""},
        {"n": 8, "amount": 5, "rationale": ""},
    ]}
    got, provider = await ai_service.suggest_budget_v2(_budget_context())
    assert got == {"sub-2": {"amount": 120, "rationale": "Room to grow."}}
    assert provider == "claude"
    assert "sub-" not in claude.questions[0].prompt


async def test_a_budget_answer_with_nothing_usable_is_a_failure(claude):
    claude.hook = lambda q: {"rows": []}
    with pytest.raises(ClaudeNoAnswer):
        await ai_service.suggest_budget_v2(_budget_context())
