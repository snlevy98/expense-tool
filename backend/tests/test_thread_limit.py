"""
The math libraries under numpy and scikit-learn start one thread per core of
the machine, not per core the service may use. On Render's 0.1-CPU instance
the first classifier training stalled for over ten minutes until these were
set to 1 there (2026-12-29). The app sets them itself, so a service without
those settings can't stall the same way.

Each case imports an entry point in a fresh process, as uvicorn or
`python -m app.jobs...` would, with the three variables unset.
"""

import json
import os
import subprocess
import sys

import pytest

from tests.conftest import BACKEND_DIR

NAMES = ("OMP_NUM_THREADS", "OPENBLAS_NUM_THREADS", "MKL_NUM_THREADS")

PROBE = """
import importlib, json, os, sys
importlib.import_module(sys.argv[1])
import app.services.ml.categorize  # numpy, scipy and scikit-learn
from threadpoolctl import threadpool_info
print(json.dumps({
    "env": {name: os.environ.get(name) for name in %r},
    "pools": [pool["num_threads"] for pool in threadpool_info()],
}))
""" % (NAMES,)


def _probe(entry_point: str, **env) -> dict:
    clean = {k: v for k, v in os.environ.items() if k not in NAMES}
    result = subprocess.run(
        [sys.executable, "-c", PROBE, entry_point],
        cwd=str(BACKEND_DIR), capture_output=True, text=True, timeout=120,
        env={**clean, "PYTHONDONTWRITEBYTECODE": "1", **env},
    )
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout.strip().splitlines()[-1])


@pytest.mark.parametrize("entry_point", [
    "app.main", "app.jobs.backfill_suggestions", "app.jobs.backtest_suggestions",
])
def test_every_entry_point_runs_the_math_on_one_thread(entry_point):
    found = _probe(entry_point)
    assert found["env"] == {name: "1" for name in NAMES}
    assert found["pools"] and set(found["pools"]) == {1}


def test_a_value_set_for_the_service_wins():
    assert _probe("app.main", OMP_NUM_THREADS="2")["env"]["OMP_NUM_THREADS"] == "2"
