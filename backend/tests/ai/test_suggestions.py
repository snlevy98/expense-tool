"""Who settles a row, what counts as sure, and what happens when Claude fails."""

import uuid

import pytest

from app.services import ai_service, suggestions
from app.services.suggestions import Context, Filed, Outcome
from tests.ai.conftest import stopped

A, B, C = (str(uuid.uuid4()) for _ in range(3))
A1, A2, B1 = (str(uuid.uuid4()) for _ in range(3))


def _suggestion(source, category, p, sub=None, sub_p=0.9):
    return {
        "source": source,
        "categories": [{"id": category, "p": p, "subs": [{"id": sub, "p": sub_p}] if sub else []}],
    }


def model(p=0.8, category=A, sub=A1, sub_p=0.9):
    return _suggestion("model", category, p, sub, sub_p)


def claude_says(p=0.8, category=A, sub=A1, sub_p=0.9):
    return _suggestion("claude", category, p, sub, sub_p)


class FakeModel:
    def __init__(self, *scores):
        self.scores = list(scores)

    def score(self, rows, categories):
        return self.scores


@pytest.fixture
def answers(monkeypatch):
    """What Claude would answer, by merchant. An exception is raised instead."""
    class Answers(dict):
        asked: list[str] = []

    given = Answers()
    given.asked = []

    async def suggest_categories(rows, categories, *, history="", ledger=None):
        if isinstance(given.get("everything"), Exception):
            raise given["everything"]
        given.asked += [r["merchant_name"] for r in rows]
        return {i: given[r["merchant_name"]] for i, r in enumerate(rows) if r["merchant_name"] in given}

    monkeypatch.setattr(ai_service, "suggest_categories", suggest_categories)
    return given


def rows(*names, attempts=0):
    return [
        {"merchant_name": n, "raw_description": n, "amount": "1", "attempts": attempts} for n in names
    ]


async def settle(scores, *names, attempts=0, **kw):
    context = Context(categories=[], history="", model=FakeModel(*scores) if scores else None)
    return await suggestions.suggest(rows(*names, attempts=attempts), context, **kw)


# ---------------------------------------------------------------------------
# As the accuracy test of 2026-12-29 set it: Claude on every row, nothing sure
# ---------------------------------------------------------------------------

def test_the_values_the_accuracy_test_set():
    assert suggestions.CLAUDE_HANDLES == "all"
    assert suggestions.SURE_THRESHOLD is None


async def test_as_it_ships_claude_settles_even_a_confident_row(answers):
    answers["x"] = claude_says(category=B, sub=B1)
    outcomes, _ = await settle([model(0.99)], "x")
    assert outcomes == [Outcome(answers["x"], sure=False)]


# ---------------------------------------------------------------------------
# The other ways the test could have come out
# ---------------------------------------------------------------------------

@pytest.fixture
def doubted_rows_only(monkeypatch):
    monkeypatch.setattr(suggestions, "CLAUDE_HANDLES", "below_threshold")


async def test_claude_gets_only_the_rows_the_classifier_doubts(answers, doubted_rows_only):
    sure_pick, doubted, unscored = model(0.40), model(0.39), None
    answers.update(doubted=claude_says(category=B, sub=B1), unscored=claude_says(category=C, sub=None))
    outcomes, reason = await settle([sure_pick, doubted, unscored], "fine", "doubted", "unscored")
    assert answers.asked == ["doubted", "unscored"]
    assert [o.suggestion for o in outcomes] == [sure_pick, answers["doubted"], answers["unscored"]]
    assert not any(o.sure or o.failed for o in outcomes)
    assert reason is None


async def test_agreeing_is_not_sure_while_no_threshold_is_set(answers):
    answers["x"] = claude_says()
    outcomes, _ = await settle([model(0.39)], "x")
    assert outcomes == [Outcome(claude_says(), sure=False)]


async def test_claude_on_every_row(answers, monkeypatch):
    monkeypatch.setattr(suggestions, "CLAUDE_HANDLES", "all")
    answers["x"] = claude_says(category=B, sub=B1)
    outcomes, _ = await settle([model(0.99)], "x")
    assert outcomes[0].suggestion == answers["x"]
    # And then an outage leaves even a row the classifier is confident about.
    outcomes, reason = await settle([model(0.99)], "x", stopped=stopped())
    assert outcomes == [Outcome()]


async def test_claude_only_without_a_classifier(answers, monkeypatch):
    monkeypatch.setattr(suggestions, "CLAUDE_HANDLES", "fallback_only")
    answers["x"] = claude_says()
    outcomes, _ = await settle([model(0.01)], "x")
    assert outcomes == [Outcome(model(0.01))] and answers.asked == []
    outcomes, _ = await settle(None, "x")
    assert outcomes == [Outcome(claude_says())]


async def test_with_a_threshold_claude_sees_every_row_but_settles_only_its_own(
    answers, monkeypatch, doubted_rows_only
):
    monkeypatch.setattr(suggestions, "SURE_THRESHOLD", 0.5)
    answers.update(agree=claude_says(), differ=claude_says(category=B, sub=B1))
    outcomes, _ = await settle([model(0.8), model(0.8), model(0.8)], "agree", "differ", "no answer")
    assert answers.asked == ["agree", "differ", "no answer"]
    # The classifier's pick is kept on all three, and a missing second opinion
    # isn't a failure: the row was settled without it.
    assert outcomes == [Outcome(model(0.8), sure=True), Outcome(model(0.8)), Outcome(model(0.8))]


@pytest.mark.parametrize("mine, theirs, threshold, sure", [
    (model(0.8, sub_p=0.9), claude_says(), 0.7, True),          # 0.72
    (model(0.8, sub_p=0.9), claude_says(), 0.8, False),
    (model(0.8, sub_p=0.9), claude_says(), None, False),
    (model(0.8, sub_p=0.9), claude_says(), 0.0, True),
    (model(), claude_says(sub=A2), 0.0, False),                  # another subcategory
    (model(), claude_says(category=B, sub=B1), 0.0, False),
    (model(sub_p=None), claude_says(), 0.0, False),              # Travel > Other: no score
    (model(sub=None), claude_says(sub=None), 0.0, False),        # no subcategory at all
    (model(), None, 0.0, False),
    (None, claude_says(p=1.0, sub_p=1.0), 0.0, False),           # Claude's own word never counts
    (model(0.1, sub_p=0.1), claude_says(p=1.0, sub_p=1.0), 0.5, False),
    (model(), claude_says(p=None, sub_p=None), 0.5, True),       # its score isn't used either way
])
def test_what_counts_as_sure(mine, theirs, threshold, sure):
    assert suggestions.is_sure(mine, theirs, threshold) is sure


# ---------------------------------------------------------------------------
# When Claude fails
# ---------------------------------------------------------------------------

async def test_an_outage_keeps_what_the_classifier_settled(answers, doubted_rows_only):
    answers["everything"] = stopped()
    outcomes, reason = await settle([model(0.9), model(0.1)], "fine", "doubted")
    assert outcomes == [Outcome(model(0.9)), Outcome()]  # no attempt used
    assert reason is answers["everything"]


async def test_after_stopping_claude_is_not_asked_again(answers):
    answers["x"] = claude_says()
    outcomes, reason = await settle([model(0.1)], "x", stopped=(first := stopped()))
    assert outcomes == [Outcome()] and reason is first and answers.asked == []


@pytest.mark.parametrize("attempts, scores, expected", [
    (0, [model(0.1)], Outcome(failed=True)),
    (1, [model(0.1)], Outcome(failed=True)),
    (2, [model(0.1)], Outcome(model(0.1), sure=False, failed=True)),  # the low score, at last
    (2, None, Outcome(failed=True)),                                   # nothing to fall back on
])
async def test_three_tries_then_the_low_score(answers, attempts, scores, expected):
    outcomes, reason = await settle(scores, "unanswered", attempts=attempts)
    assert outcomes == [expected] and reason is None


# ---------------------------------------------------------------------------
# What the household already filed
# ---------------------------------------------------------------------------

def filed(merchant, category, sub=None, suggested=None):
    return Filed(merchant, merchant.upper(), "1.00", category, sub, suggested)


CATEGORIES = [
    {"id": A, "name": "Food", "subcategories": [{"id": A1, "name": "Dining"}, {"id": A2, "name": "Groceries"}]},
    {"id": B, "name": "Home", "subcategories": [{"id": B1, "name": "Rent"}]},
]


def test_history_lists_every_merchant_with_how_often_it_was_filed_where():
    history = suggestions.filing_history(
        [
            filed("Corner Cafe", A, A1), filed("corner cafe ", A, A1), filed("Corner Cafe", A, A2),
            filed("Landlord | Co", B, B1), filed("Old Shop", C), filed("No Sub", A), filed(" ", A, A1),
        ],
        CATEGORIES,
    )
    assert history.splitlines() == [
        "Corner Cafe | 1.1 x2, 1.2 x1",
        "Landlord / Co | 2.1 x1",
        "No Sub | 1 x1",
    ]


def test_overruling_a_suggestion_counts_three_times_unless_it_named_a_dead_category():
    rows = suggestions.training_rows(
        [
            filed("followed", A, A1, suggested=A), filed("overruled", A, A1, suggested=B),
            filed("dead", A, A1, suggested=C), filed("none", A, A1),
        ],
        {A, B},
    )
    assert [(r["merchant_name"], r["weight"]) for r in rows] == [
        ("followed", 1.0), ("overruled", 3.0), ("dead", 1.0), ("none", 1.0),
    ]
