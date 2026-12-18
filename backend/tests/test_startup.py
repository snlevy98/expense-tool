"""
The tracker has to start whatever state the AI settings are in, and without the
settings of the providers it used before.

Each case starts the app in a process of its own, in a folder without a .env,
with nothing in its environment but what the case gives it.
"""

import os
import subprocess
import sys

import pytest

from tests.conftest import BACKEND_DIR, TEST_DATABASE_URL

START = """
import sys
from fastapi.testclient import TestClient
from app.main import app
from app.services.claude_client import settings_problem

with TestClient(app) as client:  # runs the startup code too
    assert client.get("/health").json() == {"status": "ok"}
    assert client.get("/api/transactions").status_code in (401, 403)

old = {"groq", "cohere", "google.genai"} & set(sys.modules)
assert not old, old
print("PROBLEM:", settings_problem())
"""

GOOD = {
    "ANTHROPIC_API_KEY": "a-made-up-key",
    "CLAUDE_MODEL": "claude-haiku-5-5",
    "AI_MONTHLY_BUDGET_USD": "1",
}


def _start(cwd, **env) -> str:
    keep = {k: v for k, v in os.environ.items() if k.upper() in ("SYSTEMROOT", "PATH", "TEMP", "TMP", "HOME")}
    result = subprocess.run(
        [sys.executable, "-c", START],
        cwd=cwd, capture_output=True, text=True, timeout=120,
        env={
            **keep, "PYTHONPATH": str(BACKEND_DIR), "PYTHONDONTWRITEBYTECODE": "1",
            "DATABASE_URL": TEST_DATABASE_URL, "SUPABASE_URL": "http://127.0.0.1:1", **env,
        },
    )
    assert result.returncode == 0, result.stderr
    return result.stdout.strip().splitlines()[-1]


@pytest.mark.parametrize("env, problem", [
    ({}, "ANTHROPIC_API_KEY is not set"),
    ({name: "" for name in GOOD}, "ANTHROPIC_API_KEY is not set"),
    ({**GOOD, "CLAUDE_MODEL": ""}, "CLAUDE_MODEL is not set"),
    ({**GOOD, "AI_MONTHLY_BUDGET_USD": ""}, "AI_MONTHLY_BUDGET_USD is not set to a number"),
    ({**GOOD, "AI_MONTHLY_BUDGET_USD": "a dollar"}, "AI_MONTHLY_BUDGET_USD is not set to a number"),
    (GOOD, "None"),
], ids=["missing", "empty", "no model", "no cap", "bad cap", "all set"])
def test_the_app_starts_and_says_what_is_wrong(tmp_path, env, problem):
    assert _start(tmp_path, **env).startswith(f"PROBLEM: {problem}")


def test_old_provider_settings_left_behind_do_no_harm(tmp_path):
    """Render keeps them until someone deletes them."""
    old = {f"{name}_API_KEY": "old" for name in ("GEMINI", "GROQ", "COHERE")}
    assert _start(tmp_path, **GOOD, **old) == "PROBLEM: None"
