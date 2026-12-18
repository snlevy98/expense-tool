"""The accuracy test's rules, as they were fixed before any result was seen, and
that it can't send, spend or write more than it says."""

import json
import uuid
from datetime import datetime, timezone
from decimal import Decimal

import pytest

from app.jobs import backtest_suggestions as job
from app.jobs.backtest_suggestions import Answer, Row
from app.services.suggestions import Filed
from tests.ai.conftest import MODEL, stopped

D = Decimal
F, F1, F2, H, H1 = (str(uuid.uuid4()) for _ in range(5))


def says(source, category, sub, p=0.5, sub_p=1.0):
    return {"source": source, "categories": [
        {"id": category, "p": p, "subs": [{"id": sub, "p": sub_p}] if sub else []}
    ]}


def answer(month, model="right", claude="right", p=0.5):
    """Filed as F > F1. A suggestion is right, has the wrong sub, or is wrong."""
    picks = {"right": (F, F1), "sub": (F, F2), "wrong": (H, H1)}
    return Answer(
        id=str(uuid.uuid4()), month=month, filed_as=(F, F1),
        model=says("model", *picks[model], p=p) if model else None,
        claude=says("claude", *picks[claude], p=0.9) if claude else None,
    )


def many(n, month="July", **kw):
    return [answer(month, **kw) for _ in range(n)]


# ---------------------------------------------------------------------------
# Who goes first
# ---------------------------------------------------------------------------

def rows_550(ahead_by, august_ahead=True):
    """550 confident rows with Claude right on `ahead_by` more of them."""
    august = many(1, "August", model="wrong") if august_ahead else many(1, "August")
    ahead = ahead_by - 1 if august_ahead else ahead_by
    return august + many(ahead, model="wrong") + many(549 - ahead)


@pytest.mark.parametrize("ahead_by, august_ahead, expected", [
    (28, True, "all"),             # 5.09 points
    (27, True, "fallback_only"),   # 4.91
    (28, False, "fallback_only"),  # level in August isn't ahead
])
def test_claude_gets_every_row_only_if_clearly_better(ahead_by, august_ahead, expected):
    answers = rows_550(ahead_by, august_ahead)
    assert len(answers) == 550
    assert job.who_goes_first(answers) == expected


def test_five_points_exactly_is_enough():
    answers = many(1, "August", model="wrong") + many(4, model="wrong") + many(95)
    assert job.who_goes_first(answers) == "all"


def test_the_subcategory_counts_for_every_row_but_not_for_the_low_ones():
    answers = many(10, "August", model="sub", p=0.5) + many(90)
    assert job.who_goes_first(answers) == "all"
    # On low rows only the category is compared, and there they are level.
    low = many(10, model="sub", p=0.39) + many(190)
    assert job.who_goes_first(low) == "fallback_only"


@pytest.mark.parametrize("p, expected", [(0.39, "below_threshold"), (0.40, "fallback_only")])
def test_claude_gets_the_low_rows_if_better_at_them(p, expected):
    """5 of 20 low rows, in 600: far too few to win overall."""
    answers = many(5, model="wrong", p=p) + many(15, p=p) + many(580)
    assert job.who_goes_first(answers) == expected


def test_a_row_neither_could_place_counts_as_low_and_wrong():
    assert job.low_scored([answer("July", model=None)])
    assert not job.right(None, answer("July"))


# ---------------------------------------------------------------------------
# Sure
# ---------------------------------------------------------------------------

def test_sure_passes_at_the_edges():
    answers = (
        many(19, "June") + many(1, "June", model="wrong", claude="wrong")
        + many(30, "July") + many(28, "August") + many(2, "August", model="wrong", claude="wrong")
    )  # June exactly 95%; 60 marked, 58 right (96.7%), August 28 of 30
    result = job.what_is_sure(answers)
    assert result.months == [("July", 0.0, 30, 30), ("August", 0.0, 30, 28)]
    assert result.passed and result.threshold == 0.0


@pytest.mark.parametrize("july, july_wrong, august, august_wrong", [
    (30, 0, 29, 0),    # 59 rows
    (60, 4, 30, 1),    # 94.4% over both
    (80, 0, 17, 2),    # 97.9%, but August alone 89.5%
    (60, 0, 0, 0),     # August has nothing to judge
])
def test_sure_fails(july, july_wrong, august, august_wrong):
    wrong = {"model": "wrong", "claude": "wrong"}
    answers = (
        many(100, "June") + many(july - july_wrong) + many(july_wrong, **wrong)
        + many(august, "August") + many(august_wrong, "August", **wrong)
    )
    result = job.what_is_sure(answers)
    assert not result.passed and result.threshold is None


def test_the_threshold_comes_from_earlier_months_only():
    """June alone needs 0.3. July shows that isn't enough, which August may use
    and July may not."""
    wrong = {"model": "wrong", "claude": "wrong"}
    answers = (
        many(5, "June", p=0.25, **wrong) + many(50, "June", p=0.9)
        + many(20, "July", p=0.35, **wrong) + many(50, "July", p=0.9)
        + many(40, "August", p=0.9) + many(10, "August", p=0.35)
    )
    july, august = job.what_is_sure(answers).months
    assert july == ("July", 0.3, 70, 50)
    assert august == ("August", 0.4, 40, 40)


def test_only_agreement_is_marked():
    answers = many(1) + many(1, claude="sub") + many(1, claude=None) + many(1, model=None)
    assert len(job.marked_sure(answers, 0.0)) == 1


def test_no_threshold_good_enough_means_nothing_is_sure():
    answers = [a for m in job.MONTHS for a in many(50, m, model="wrong", claude="wrong", p=0.95)]
    assert job.pick_threshold(answers) is None
    result = job.what_is_sure(answers)
    assert [n for _, _, n, _ in result.months] == [0, 0]
    assert not result.passed


# ---------------------------------------------------------------------------
# What each suggestion may have known
# ---------------------------------------------------------------------------

CATEGORIES = [
    {"id": F, "name": "Food", "subcategories": [{"id": F1, "name": "Dining"}, {"id": F2, "name": "Shop"}]},
    {"id": H, "name": "Home", "subcategories": [{"id": H1, "name": "Rent"}]},
]


def row(merchant, created, updated=None, sub=F1):
    created = datetime.fromisoformat(created).replace(tzinfo=timezone.utc)
    return Row(
        id=str(uuid.uuid4()), created_at=created,
        updated_at=created if updated is None
        else datetime.fromisoformat(updated).replace(tzinfo=timezone.utc),
        filed=Filed(merchant, merchant.upper(), "9.99", F if sub in (F1, F2) else H, sub, None),
    )


ROWS = [
    row("Old", "2026-05-01 12:00"),
    row("Filed Too Late", "2026-05-01 12:00", updated="2026-06-20 12:00"),
    row("June First", "2026-06-12 05:30"),   # 00:30 in Chicago
    row("June Last", "2026-07-01 04:00", updated="2026-07-02 12:00"),  # 23:00 on 30 June
    row("July", "2026-07-21 12:00"),
    row("August One", "2026-08-11 12:00"),
    row("August Two", "2026-08-17 12:00"),
]


def test_each_import_knows_only_what_was_filed_before_it():
    found = [
        (month, [r.filed.merchant_name for r in tested], [f.merchant_name for f in earlier])
        for month, tested, earlier in job.folds(ROWS)
    ]
    assert found == [
        ("June", ["June First", "June Last"], ["Old"]),
        ("July", ["July"], ["Old", "Filed Too Late", "June First", "June Last"]),
        ("August", ["August One"], ["Old", "Filed Too Late", "June First", "June Last", "July"]),
        ("August", ["August Two"],
         ["Old", "Filed Too Late", "June First", "June Last", "July", "August One"]),
    ]


# ---------------------------------------------------------------------------
# Running it, with a fake Claude
# ---------------------------------------------------------------------------

async def test_without_the_flag_nothing_is_asked_or_written(claude, tmp_path):
    answers, characters, stopped_by = await job.run(
        CATEGORIES, ROWS, ask_claude=False, out=tmp_path / "x"
    )
    assert claude.questions == [] and not (tmp_path / "x").exists()
    assert len(answers) == 5 and characters > 0 and stopped_by is None


async def test_asking_keeps_answers_and_costs_but_no_names(claude, tmp_path):
    claude.otherwise = "Food > Dining"
    answers, _, _ = await job.run(CATEGORIES, ROWS, ask_claude=True, out=tmp_path)
    assert [a.claude["source"] for a in answers] == ["claude"] * 5
    assert "June First" not in claude.questions[0].prompt.split("\n\n")[1]
    assert "Old | 1.1 x1" in claude.questions[0].prompt
    usage = [json.loads(x) for x in (tmp_path / "usage.jsonl").read_text("utf-8").splitlines()]
    assert len(usage) == 4 and all(u["cost_usd"] == "0.000200" for u in usage)
    assert all(u["model"] == MODEL for u in usage)
    written = "".join(f.read_text("utf-8") for f in tmp_path.iterdir())
    assert not any(r.filed.merchant_name in written for r in ROWS)


async def test_it_stops_before_passing_the_limit_and_carries_on_later(claude, tmp_path):
    claude.otherwise = "Food > Dining"
    claude.tokens.output_tokens = 16_000  # the most a call can return: $0.0081
    limit = D("0.026")
    _, _, reason = await job.run(CATEGORIES, ROWS, ask_claude=True, out=tmp_path, stop_at=limit)
    assert "cap is reached" in reason.text
    spent = job.FileLedger(tmp_path / "usage.jsonl", limit).total()
    assert spent < limit and len(claude.questions) == 2
    # Starting again doesn't reset what was spent...
    await job.run(CATEGORIES, ROWS, ask_claude=True, out=tmp_path, stop_at=limit)
    assert len(claude.questions) == 2
    # ...and doesn't ask about the same rows again.
    answers, _, reason = await job.run(CATEGORIES, ROWS, ask_claude=True, out=tmp_path)
    assert reason is None and len(claude.questions) == 4
    assert all(a.claude for a in answers)


async def test_an_outage_ends_it_without_a_verdict(claude, tmp_path):
    def stop(q):
        raise stopped()

    claude.hook = stop
    _, _, reason = await job.run(CATEGORIES, ROWS, ask_claude=True, out=tmp_path)
    assert reason.text == "Claude is unavailable (529)"
    assert len(claude.questions) == 1


async def test_without_a_key_it_stops_at_once(claude, tmp_path, monkeypatch):
    monkeypatch.setattr("app.config.settings.ANTHROPIC_API_KEY", "")
    _, _, reason = await job.run(CATEGORIES, ROWS, ask_claude=True, out=tmp_path)
    assert reason.text == "ANTHROPIC_API_KEY is not set" and claude.questions == []


async def test_the_hard_stop_is_fifty_cents(tmp_path):
    assert job.STOP_AT == D("0.50")
    assert job.FileLedger(tmp_path / "x", job.STOP_AT).cap() < job.STOP_AT


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------

async def test_it_reads_confirmed_rows_without_amazon(house, ai_database):
    await house.add("Corner Cafe", filed="Food > Dining")
    await house.add("Corner Cafe")
    await house.add("Amazon", filed="Home > Rent")
    await house.add("Whole Foods", raw="AMAZON GROCE", filed="Food > Groceries")
    categories, rows = await job.read(ai_database, role="postgres")
    assert [r.filed.merchant_name for r in rows] == ["Corner Cafe"]
    assert rows[0].filed.subcategory_id == str(house.ids["Food > Dining"])
    assert categories[0]["name"] == "Food"


async def test_it_refuses_any_login_but_the_read_only_one(ai_database):
    with pytest.raises(SystemExit, match="read-only login assistant_ro"):
        await job.read(ai_database)


async def test_the_command_line(house, ai_database, tmp_path, monkeypatch, capsys, claude):
    env = tmp_path / ".env"
    env.write_text(f"EXPENSE_DATABASE_URL={ai_database}\n", encoding="utf-8")
    read = job.read
    monkeypatch.setattr(job, "read", lambda url: read(url, role="postgres"))
    with pytest.raises(SystemExit, match="outside the repository"):
        await job.main(["--env", str(env), "--out", str(job.REPO)])
    with pytest.raises(SystemExit, match="Stopping before anything is sent"):
        await job.main(["--env", str(env), "--ask-claude", "--out", str(tmp_path / "o")])
    assert claude.questions == []

    async def rows(url):
        return CATEGORIES, ROWS

    monkeypatch.setattr(job, "read", rows)
    claude.otherwise = "Food > Dining"
    base = ["--env", str(env), "--other-rows", "--out", str(tmp_path / "o")]
    assert await job.main(base) == 0
    assert "Nothing was sent" in capsys.readouterr().out and claude.questions == []
    assert await job.main([*base, "--ask-claude"]) == 0
    out = capsys.readouterr().out
    assert 'CLAUDE_HANDLES = "' in out and "SURE_THRESHOLD = None" in out
    assert "Cost: $0.0008 over 4 calls" in out
    assert ai_database not in out
