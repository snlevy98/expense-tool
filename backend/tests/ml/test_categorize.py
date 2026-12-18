"""
Unit tests for app.services.ml.categorize.

Each test that touches model state monkeypatches MODEL_DIR to a tmp_path,
so tests never write to the real backend/models/categorize/ directory.
"""

from __future__ import annotations

import uuid

import pytest

from app.services.ml import categorize


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _txn(merchant: str, raw: str | None = None, amount: str = "10.00", index: int = 0):
    return {
        "index": index,
        "merchant_name": merchant,
        "raw_description": raw or merchant,
        "amount": amount,
    }


def _cat(name: str, subs: list[str] | None = None) -> dict:
    return {
        "id": str(uuid.uuid4()),
        "name": name,
        "subcategories": [
            {"id": str(uuid.uuid4()), "name": s} for s in (subs or [])
        ],
    }


@pytest.fixture
def categories():
    return [
        _cat("Groceries", ["Produce", "Pantry"]),
        _cat("Dining Out", ["Coffee", "Restaurants"]),
        _cat("Gas"),
        _cat("Income"),
    ]


@pytest.fixture
def training_data(categories):
    g_id = categories[0]["id"]
    d_id = categories[1]["id"]
    gas_id = categories[2]["id"]
    inc_id = categories[3]["id"]

    g_produce = categories[0]["subcategories"][0]["id"]
    g_pantry = categories[0]["subcategories"][1]["id"]
    d_coffee = categories[1]["subcategories"][0]["id"]
    d_rest = categories[1]["subcategories"][1]["id"]

    rows = []
    # Groceries — three merchants, mixed subcategories
    for _ in range(8):
        rows.append({
            "merchant_name": "Whole Foods Market", "raw_description": "WHOLEFDS #123 AUSTIN TX",
            "amount": "85.42", "category_id": g_id, "subcategory_id": g_produce, "weight": 1.0,
        })
    for _ in range(8):
        rows.append({
            "merchant_name": "Trader Joe's", "raw_description": "TRADER JOE'S #456",
            "amount": "62.18", "category_id": g_id, "subcategory_id": g_pantry, "weight": 1.0,
        })
    for _ in range(7):
        rows.append({
            "merchant_name": "Kroger", "raw_description": "KROGER STORE 0421",
            "amount": "104.55", "category_id": g_id, "subcategory_id": g_pantry, "weight": 1.0,
        })

    # Dining — two merchants
    for _ in range(8):
        rows.append({
            "merchant_name": "Starbucks", "raw_description": "SQ *STARBUCKS #88",
            "amount": "5.85", "category_id": d_id, "subcategory_id": d_coffee, "weight": 1.0,
        })
    for _ in range(8):
        rows.append({
            "merchant_name": "Chipotle", "raw_description": "CHIPOTLE 1234 ORDER",
            "amount": "12.50", "category_id": d_id, "subcategory_id": d_rest, "weight": 1.0,
        })

    # Gas — no subcategories
    for _ in range(7):
        rows.append({
            "merchant_name": "Shell", "raw_description": "SHELL OIL 4321 DALLAS",
            "amount": "45.00", "category_id": gas_id, "subcategory_id": None, "weight": 1.0,
        })
    for _ in range(6):
        rows.append({
            "merchant_name": "Chevron", "raw_description": "CHEVRON 998 GAS",
            "amount": "52.00", "category_id": gas_id, "subcategory_id": None, "weight": 1.0,
        })

    # Income — negative amounts
    for _ in range(6):
        rows.append({
            "merchant_name": "Acme Corp Payroll", "raw_description": "ACME CORP DIRECT DEPOSIT",
            "amount": "-2500.00", "category_id": inc_id, "subcategory_id": None, "weight": 1.0,
        })

    return rows


@pytest.fixture
def trained(tmp_path, monkeypatch, training_data):
    """Train a model in an isolated MODEL_DIR. Returns the metadata dict."""
    monkeypatch.setattr(categorize, "MODEL_DIR", tmp_path)
    return categorize.train_sync(training_data)


# ---------------------------------------------------------------------------
# Training
# ---------------------------------------------------------------------------


def test_train_records_metadata(trained, training_data):
    assert trained["n_samples"] == len(training_data)
    assert "trained_at" in trained
    assert isinstance(trained["accuracy"], float)
    assert 0.0 <= trained["accuracy"] <= 1.0
    # 4 categories in training data
    assert len(trained["category_ids"]) == 4
    # Per-category metrics present for every category
    assert set(trained["per_category"].keys()) >= set(trained["category_ids"])


def test_train_min_rows_enforced(tmp_path, monkeypatch):
    monkeypatch.setattr(categorize, "MODEL_DIR", tmp_path)
    rows = [
        {
            "merchant_name": "x",
            "raw_description": "x",
            "amount": "1",
            "category_id": "a",
            "subcategory_id": None,
            "weight": 1.0,
        }
    ] * 10
    with pytest.raises(ValueError):
        categorize.train_sync(rows)


def test_train_overall_accuracy_reasonable(trained):
    # Synthetic data is highly separable — should easily clear 70%
    assert trained["accuracy"] >= 0.70, (
        f"Expected >=0.70 CV accuracy on synthetic data, got {trained['accuracy']}"
    )


# ---------------------------------------------------------------------------
# Scoring, with a model that lives in memory only
# ---------------------------------------------------------------------------


@pytest.fixture
def model(tmp_path, monkeypatch, training_data):
    monkeypatch.setattr(categorize, "MODEL_DIR", tmp_path)
    trained = categorize.train_in_memory(training_data)
    assert list(tmp_path.iterdir()) == []  # nothing written to disk
    return trained


def _top(suggestion):
    return suggestion["categories"][0]


def test_known_merchants_get_their_category_and_subcategory(model, categories):
    groceries, dining, gas, _ = categories
    results = model.score(
        [
            _txn("Whole Foods Market", "WHOLEFDS NEW STORE", "92.10"),
            _txn("Starbucks", "SQ *STARBUCKS DOWNTOWN", "6.50"),
            _txn("Shell", "SHELL OIL 777", "48.00"),
        ],
        categories,
    )
    assert [_top(r)["id"] for r in results] == [groceries["id"], dining["id"], gas["id"]]
    assert _top(results[1])["subs"][0]["id"] == dining["subcategories"][0]["id"]
    assert all(r["source"] == "model" for r in results)


def test_every_active_category_is_scored_best_first(model, categories):
    (result,) = model.score([_txn("Starbucks", "SQ *STARBUCKS", "5.50")], categories)
    entries = result["categories"]
    assert {e["id"] for e in entries} == {c["id"] for c in categories}
    scores = [e["p"] for e in entries]
    assert scores == sorted(scores, reverse=True)
    assert sum(scores) == pytest.approx(1, abs=0.001)
    dining = next(e for e in entries if e["id"] == categories[1]["id"])
    assert {s["id"] for s in dining["subs"]} == {s["id"] for s in categories[1]["subcategories"]}
    assert sum(s["p"] for s in dining["subs"]) == pytest.approx(1, abs=0.001)


def test_a_category_without_subcategories_gets_none(model, categories):
    (result,) = model.score([_txn("Shell", "SHELL OIL", "45.00")], categories)
    assert _top(result) == {"id": categories[2]["id"], "p": _top(result)["p"], "subs": []}


def test_only_one_subcategory_ever_used_is_suggested_without_a_score(training_data, categories):
    """Travel > Other today: there is nothing to score it against."""
    travel = _cat("Travel", ["Oktoberfest", "Other"])
    other = travel["subcategories"][1]["id"]
    rows = training_data + [
        {"merchant_name": "United Airlines", "raw_description": "UNITED 0162", "amount": "310.00",
         "category_id": travel["id"], "subcategory_id": other, "weight": 1.0}
    ] * 8
    model = categorize.train_in_memory(rows)
    (result,) = model.score([_txn("United Airlines", "UNITED 0163", "280.00")], [*categories, travel])
    assert _top(result)["id"] == travel["id"]
    assert _top(result)["p"] > 0
    assert _top(result)["subs"] == [{"id": other, "p": None}]


def test_inactive_categories_and_subcategories_are_never_suggested(model, categories):
    groceries, dining, gas, income = categories
    coffee, restaurants = dining["subcategories"]
    active = [groceries, {**dining, "subcategories": [restaurants]}, income]
    shell, starbucks = model.score(
        [_txn("Shell", "SHELL OIL 777", "48.00"), _txn("Starbucks", "SQ *STARBUCKS", "5.50")],
        active,
    )
    assert gas["id"] not in {e["id"] for e in shell["categories"]}
    assert [s["id"] for s in _top(starbucks)["subs"]] == [restaurants["id"]]
    assert model.score([_txn("Shell")], [_cat("Brand new")]) == [None]


def test_a_refund_stays_with_the_shop_and_pay_is_still_income(model, categories):
    """Money in used to be pushed into Income whenever Income made the top three."""
    groceries, dining, _gas, income = categories
    refund, pay = model.score(
        [
            _txn("Trader Joe's", "TRADER JOE'S #456 REFUND", "-62.18"),
            _txn("Acme Corp Payroll", "ACME PAYROLL", "-2500.00"),
        ],
        [groceries, dining, income],  # three, so Income is always in the top three
    )
    assert _top(refund)["id"] == groceries["id"]
    assert _top(pay)["id"] == income["id"]


def test_too_little_history_gives_no_model(training_data):
    assert categorize.train_in_memory(training_data[:29]) is None
    assert categorize.train_in_memory(training_data[:8] * 5) is None  # one category only


# ---------------------------------------------------------------------------
# Model lifecycle
# ---------------------------------------------------------------------------


def test_load_model_if_exists_with_no_model(tmp_path, monkeypatch):
    monkeypatch.setattr(categorize, "MODEL_DIR", tmp_path)
    monkeypatch.setattr(categorize, "_loaded_model", "stale_marker")  # type: ignore
    loaded = categorize.load_model_if_exists()
    assert loaded is False
    assert categorize.get_model_info() is None


def test_load_model_if_exists_after_train(trained):
    info = categorize.get_model_info()
    assert info is not None
    assert info["trained"] is True
    assert info["n_samples"] == trained["n_samples"]
    assert info["n_categories"] == len(trained["category_ids"])


def test_get_model_metadata_includes_per_category(trained):
    md = categorize.get_model_metadata()
    assert md is not None
    assert "per_category" in md
    assert isinstance(md["per_category"], dict)
