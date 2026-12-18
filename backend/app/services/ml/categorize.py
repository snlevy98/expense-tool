"""
Local TF-IDF + LogReg category suggestion. No external API.

Two ways to use it:
  - train_in_memory() gives a Model that scores every category. Enrichment uses
    this one (see services/suggestions.py). Nothing is written to disk.
  - train_sync() trains, measures accuracy and saves to disk. Settings →
    Machine Learning uses this one, for its figures only.

Architecture (Stage 2 spec):

  Stage A — Category classifier
    Pipeline: ColumnTransformer(merchant_name char-ngrams, raw_description word-ngrams,
                                amount numeric features) → LogisticRegression
    Returns probability distribution over the user's category_ids.

  Stage B — Per-category subcategory classifiers
    One small pipeline per category that has >= 5 training examples AND >= 2 distinct
    subcategories. A category below that has nothing to score, so its most used
    subcategory is suggested without a score.

Persistence (train_sync only):
  backend/models/categorize/
    metadata.json
    category_clf.joblib
    subcat_<category_id>.joblib
"""

from __future__ import annotations

import json
import logging
import math
import threading
import time
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import joblib
import numpy as np
import pandas as pd
from sklearn.base import BaseEstimator, TransformerMixin
from sklearn.compose import ColumnTransformer
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.linear_model import LogisticRegression
from sklearn.model_selection import StratifiedKFold
from sklearn.pipeline import Pipeline

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

# backend/models/categorize/  (relative to this file: ../../../models/categorize)
MODEL_DIR: Path = (
    Path(__file__).resolve().parent.parent.parent.parent / "models" / "categorize"
)

# Under this, the classifier doesn't trust its own best category.
CATEGORY_CONFIDENCE_THRESHOLD = 0.40
MIN_TRAIN_ROWS = 30
SUBCATEGORY_MIN_EXAMPLES = 5

_FEATURES = ["merchant_name", "raw_description", "amount"]


# ---------------------------------------------------------------------------
# Feature transformer for amount
# ---------------------------------------------------------------------------


class AmountFeatures(BaseEstimator, TransformerMixin):
    """
    Turns a 1-D iterable of amount strings into 6 numeric features:
      [is_negative, log1p(|amount|),
       bucket_0_25, bucket_25_100, bucket_100_500, bucket_500_plus]
    """

    def fit(self, X, y=None):  # noqa: D401 — sklearn API
        return self

    def transform(self, X):
        # ColumnTransformer with a single string column key passes a 1-D pandas Series.
        # ColumnTransformer with a list passes a 2-D DataFrame. Handle both.
        if hasattr(X, "values"):
            arr = X.values
        else:
            arr = np.asarray(X)
        if arr.ndim > 1:
            arr = arr.ravel()

        rows = np.zeros((len(arr), 6), dtype=np.float32)
        for i, a in enumerate(arr):
            try:
                v = float(a)
            except (TypeError, ValueError):
                v = 0.0
            abs_v = abs(v)
            rows[i, 0] = 1.0 if v < 0 else 0.0
            rows[i, 1] = math.log1p(abs_v)
            rows[i, 2] = 1.0 if abs_v < 25 else 0.0
            rows[i, 3] = 1.0 if 25 <= abs_v < 100 else 0.0
            rows[i, 4] = 1.0 if 100 <= abs_v < 500 else 0.0
            rows[i, 5] = 1.0 if abs_v >= 500 else 0.0
        return rows


# ---------------------------------------------------------------------------
# Pipeline factory
# ---------------------------------------------------------------------------


def _build_pipeline() -> Pipeline:
    return Pipeline(
        [
            (
                "features",
                ColumnTransformer(
                    transformers=[
                        (
                            "merchant",
                            TfidfVectorizer(
                                analyzer="char_wb",
                                ngram_range=(3, 5),
                                min_df=1,
                                max_features=2000,
                                lowercase=True,
                            ),
                            "merchant_name",
                        ),
                        (
                            "desc",
                            TfidfVectorizer(
                                analyzer="word",
                                ngram_range=(1, 2),
                                min_df=1,
                                max_features=1000,
                                lowercase=True,
                            ),
                            "raw_description",
                        ),
                        ("amount", AmountFeatures(), "amount"),
                    ],
                    sparse_threshold=0.3,
                ),
            ),
            (
                "clf",
                LogisticRegression(
                    max_iter=1000,
                    class_weight="balanced",
                    C=1.0,
                    random_state=42,
                ),
            ),
        ]
    )


# ---------------------------------------------------------------------------
# Singleton model state
# ---------------------------------------------------------------------------

_loaded_model: dict[str, Any] | None = None
_model_lock = threading.Lock()


def _load_from_disk() -> dict[str, Any] | None:
    """Read model artifacts from MODEL_DIR. Returns None if not present/corrupt."""
    meta_path = MODEL_DIR / "metadata.json"
    cat_path = MODEL_DIR / "category_clf.joblib"
    if not meta_path.exists() or not cat_path.exists():
        return None
    try:
        metadata = json.loads(meta_path.read_text())
        cat_clf = joblib.load(cat_path)
        subcat_clfs: dict[str, Any] = {}
        for path in MODEL_DIR.glob("subcat_*.joblib"):
            cat_id = path.stem.replace("subcat_", "")
            subcat_clfs[cat_id] = joblib.load(path)
        return {
            "metadata": metadata,
            "cat_clf": cat_clf,
            "subcat_clfs": subcat_clfs,
        }
    except Exception:
        logger.exception("Failed to load categorization model from %s", MODEL_DIR)
        return None


def load_model_if_exists() -> bool:
    """Load model into the singleton. Called on app startup. Idempotent."""
    global _loaded_model
    new_model = _load_from_disk()
    with _model_lock:
        _loaded_model = new_model
    if new_model is not None:
        logger.info(
            "Categorization model loaded: trained_at=%s n=%d accuracy=%.3f",
            new_model["metadata"].get("trained_at"),
            new_model["metadata"].get("n_samples", 0),
            new_model["metadata"].get("accuracy", 0.0),
        )
        return True
    logger.info("No categorization model on disk — running in keyword-fallback mode")
    return False


def get_model_info() -> dict[str, Any] | None:
    """Lightweight summary for UI badges / health checks."""
    with _model_lock:
        model = _loaded_model
    if model is None:
        return None
    md = model["metadata"]
    return {
        "trained": True,
        "trained_at": md.get("trained_at"),
        "accuracy": md.get("accuracy"),
        "n_samples": md.get("n_samples"),
        "n_categories": len(md.get("category_ids", [])),
        "n_subcategory_models": len(md.get("subcategory_models", [])),
        "version": md.get("version"),
    }


def get_model_metadata() -> dict[str, Any] | None:
    """Full metadata including per-category accuracy. Used by stats endpoint."""
    with _model_lock:
        model = _loaded_model
    if model is None:
        return None
    return dict(model["metadata"])


# ---------------------------------------------------------------------------
# Training
# ---------------------------------------------------------------------------


def _training_frame(rows: list[dict]) -> pd.DataFrame:
    df = pd.DataFrame(rows)
    # Defensive: ensure required columns exist and have sensible dtypes
    for col in ("merchant_name", "raw_description", "amount", "category_id", "weight"):
        if col not in df.columns:
            raise ValueError(f"Training rows missing required column: {col}")
    df["merchant_name"] = df["merchant_name"].fillna("").astype(str)
    df["raw_description"] = df["raw_description"].fillna("").astype(str)
    df["amount"] = df["amount"].fillna("0").astype(str)
    df["category_id"] = df["category_id"].astype(str)
    df["weight"] = df["weight"].astype(float)
    return df


def _fit_categories(df: pd.DataFrame) -> Pipeline:
    """Stage A."""
    clf = _build_pipeline()
    clf.fit(
        df[_FEATURES],
        df["category_id"].to_numpy(),
        clf__sample_weight=df["weight"].to_numpy(),
    )
    return clf


def _fit_subcategories(df: pd.DataFrame) -> dict[str, Pipeline]:
    """Stage B, for each category with enough to learn from."""
    clfs: dict[str, Pipeline] = {}
    if "subcategory_id" not in df.columns:
        return clfs
    for cat_id in df["category_id"].unique():
        sub_df = df[
            (df["category_id"] == cat_id) & df["subcategory_id"].notna()
        ].copy()
        if len(sub_df) < SUBCATEGORY_MIN_EXAMPLES:
            continue
        sub_df["subcategory_id"] = sub_df["subcategory_id"].astype(str)
        if sub_df["subcategory_id"].nunique() < 2:
            continue
        pipe = _build_pipeline()
        try:
            pipe.fit(
                sub_df[_FEATURES],
                sub_df["subcategory_id"].to_numpy(),
                clf__sample_weight=sub_df["weight"].to_numpy(),
            )
            clfs[cat_id] = pipe
        except Exception:
            logger.exception("Subcategory classifier failed for category %s", cat_id)
    return clfs


def train_sync(rows: list[dict]) -> dict[str, Any]:
    """
    Synchronous training entry point. Call via ``asyncio.to_thread``.

    rows: list of dicts with keys:
      merchant_name, raw_description, amount (str), category_id (str),
      subcategory_id (str | None), weight (float)
    """
    if len(rows) < MIN_TRAIN_ROWS:
        raise ValueError(
            f"Need at least {MIN_TRAIN_ROWS} confirmed transactions to train; "
            f"got {len(rows)}"
        )

    df = _training_frame(rows)
    cat_clf = _fit_categories(df)

    # ---- Cross-validated per-category accuracy ----
    overall_accuracy, per_category = _evaluate_cv(
        df[_FEATURES], df["category_id"].to_numpy(), df["weight"].to_numpy()
    )

    subcat_clfs = _fit_subcategories(df)

    # ---- Persist ----
    MODEL_DIR.mkdir(parents=True, exist_ok=True)
    # Wipe stale subcat files from previous training runs
    for old in MODEL_DIR.glob("subcat_*.joblib"):
        try:
            old.unlink()
        except OSError:
            pass
    joblib.dump(cat_clf, MODEL_DIR / "category_clf.joblib", compress=3)
    for cat_id, clf in subcat_clfs.items():
        joblib.dump(clf, MODEL_DIR / f"subcat_{cat_id}.joblib", compress=3)

    metadata = {
        "version": int(time.time()),
        "trained_at": datetime.now(timezone.utc).isoformat(),
        "n_samples": int(len(df)),
        "n_user_corrections": int((df["weight"] >= 3.0).sum()),
        "category_ids": sorted(df["category_id"].unique().tolist()),
        "subcategory_models": sorted(subcat_clfs.keys()),
        "accuracy": float(overall_accuracy),
        "per_category": per_category,
    }
    (MODEL_DIR / "metadata.json").write_text(json.dumps(metadata, indent=2))

    # Atomic swap into the singleton
    load_model_if_exists()

    return metadata


def _evaluate_cv(
    X: pd.DataFrame, y: np.ndarray, weights: np.ndarray
) -> tuple[float, dict[str, dict]]:
    """
    Stratified 5-fold CV (or fewer folds if any class has <5 examples).
    Returns (overall_accuracy, per_category={cat_id: {n, accuracy}})

    Categories with <2 examples are excluded from the CV but still reported
    with accuracy=None so the UI can flag them as "too few to evaluate".
    """
    counts = pd.Series(y).value_counts()
    rare_classes = set(counts[counts < 2].index.tolist())

    keep_mask = ~pd.Series(y).isin(rare_classes).to_numpy()
    X_cv = X[keep_mask]
    y_cv = y[keep_mask]
    w_cv = weights[keep_mask]

    per_category: dict[str, dict] = {}
    # Pre-fill rare classes
    for cat in rare_classes:
        per_category[str(cat)] = {"n": int(counts[cat]), "accuracy": None}

    if len(set(y_cv)) < 2:
        # Not enough class diversity for any meaningful CV
        return 0.0, per_category

    n_splits = min(5, int(pd.Series(y_cv).value_counts().min()))
    if n_splits < 2:
        # Even the smallest CV-eligible class has only 1 example after filtering
        for cat, n in counts.items():
            per_category.setdefault(str(cat), {"n": int(n), "accuracy": None})
        return 0.0, per_category

    skf = StratifiedKFold(n_splits=n_splits, shuffle=True, random_state=42)

    correct: dict[str, int] = defaultdict(int)
    total: dict[str, int] = defaultdict(int)

    for train_idx, test_idx in skf.split(X_cv, y_cv):
        fold = _build_pipeline()
        fold.fit(
            X_cv.iloc[train_idx],
            y_cv[train_idx],
            clf__sample_weight=w_cv[train_idx],
        )
        preds = fold.predict(X_cv.iloc[test_idx])
        for true_label, pred_label in zip(y_cv[test_idx], preds):
            total[str(true_label)] += 1
            if true_label == pred_label:
                correct[str(true_label)] += 1

    overall = (
        sum(correct.values()) / sum(total.values()) if total else 0.0
    )
    for cat, n in total.items():
        per_category[cat] = {
            "n": int(n),
            "accuracy": (correct[cat] / n) if n else None,
        }
    return float(overall), per_category


# ---------------------------------------------------------------------------
# In memory: train and score
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Model:
    cat_clf: Pipeline
    subcat_clfs: dict[str, Pipeline]
    # Most used subcategory of each category that has no classifier of its own
    usual_subcategory: dict[str, str]

    def score(self, rows: list[dict], categories: list[dict]) -> list[dict | None]:
        """One suggestion per row, in the shape described in
        services/suggestions.py, holding every category in `categories` that
        was in the training data. None if there isn't one.

        rows: {"merchant_name", "raw_description", "amount"}
        """
        if not rows:
            return []
        df = pd.DataFrame(
            [
                {
                    "merchant_name": r.get("merchant_name") or r.get("raw_description") or "",
                    "raw_description": r.get("raw_description") or "",
                    "amount": str(r.get("amount", "0")),
                }
                for r in rows
            ]
        )
        active = {
            str(c["id"]): {str(s["id"]) for s in c.get("subcategories", [])}
            for c in categories
        }
        cat_probs = self.cat_clf.predict_proba(df)
        sub_probs = {
            cat_id: clf.predict_proba(df)
            for cat_id, clf in self.subcat_clfs.items() if cat_id in active
        }

        def subcategories(i: int, cat_id: str) -> list[dict]:
            if cat_id in sub_probs:
                scored = zip(self.subcat_clfs[cat_id].classes_, sub_probs[cat_id][i])
                return _best_first(scored, active[cat_id])
            usual = self.usual_subcategory.get(cat_id)
            return [{"id": usual, "p": None}] if usual in active[cat_id] else []

        results: list[dict | None] = []
        for i in range(len(rows)):
            entries = [
                {**entry, "subs": subcategories(i, entry["id"])}
                for entry in _best_first(zip(self.cat_clf.classes_, cat_probs[i]), active)
            ]
            results.append({"source": "model", "categories": entries} if entries else None)
        return results


def _best_first(scored, allowed) -> list[dict]:
    entries = [
        {"id": str(id_), "p": round(float(p), 4)} for id_, p in scored if str(id_) in allowed
    ]
    return sorted(entries, key=lambda e: -e["p"])


def train_in_memory(rows: list[dict]) -> Model | None:
    """Same rows as train_sync. None if there is too little to learn from.
    Blocking: call it in a thread."""
    if len(rows) < MIN_TRAIN_ROWS or len({r["category_id"] for r in rows}) < 2:
        logger.info("Too little history to train the classifier on (%d rows)", len(rows))
        return None
    started = time.monotonic()
    df = _training_frame(rows)
    cat_clf, subcat_clfs = _fit_categories(df), _fit_subcategories(df)
    usual = {
        str(cat_id): str(subs.value_counts().sort_index().idxmax())
        for cat_id, subs in df.dropna(subset=["subcategory_id"]).groupby("category_id")[
            "subcategory_id"
        ]
        if cat_id not in subcat_clfs
    }
    # Render's free plan has 512 MB. If the peak gets near 400, keep the
    # trained model in the database instead of training on every restart.
    peak = _peak_memory_mb()
    logger.info(
        "Classifier trained in memory: %d rows, %.1f s, peak memory %s",
        len(rows), time.monotonic() - started, f"{peak:.0f} MB" if peak else "unknown",
    )
    return Model(cat_clf, subcat_clfs, usual)


def _peak_memory_mb() -> float | None:
    try:
        import resource  # Linux only
    except ImportError:
        return None
    return resource.getrusage(resource.RUSAGE_SELF).ru_maxrss / 1024
