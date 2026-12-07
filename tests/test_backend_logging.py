import os
import subprocess
import sys
from pathlib import Path

import pytest


@pytest.mark.parametrize("log_level, expect_info", [(None, True), ("warning", False)])
def test_backend_lifespan_configures_logging(tmp_path, log_level, expect_info):
    repo = Path(__file__).resolve().parents[1]
    env = {**os.environ, "PYTHONPATH": str(repo)}
    env.pop("LOG_LEVEL", None)
    if log_level is not None:
        env["LOG_LEVEL"] = log_level

    # Fresh process with no pytest log handlers or local .env. Stub index setup
    # and use auto-post's no-source branch, which never constructs a Jira client.
    script = """
import asyncio
import logging
from unittest.mock import AsyncMock

from src.app import main

async def check():
    main.ensure_indexes = AsyncMock()
    async with main.app.router.lifespan_context(main.app):
        await main.auto_post.queue_if_in_testing(None, "DEMO-1", {"no_source": True})
        logging.getLogger("httpx").info("dependency info")
        logging.getLogger("httpx").warning("dependency warning")

asyncio.run(check())
"""
    result = subprocess.run([sys.executable, "-c", script], cwd=tmp_path,
                            env=env, capture_output=True, text=True, check=True, timeout=20)
    assert ("INFO src.app.services.auto_post: auto-post: DEMO-1 not queued" in result.stderr) == expect_info
    assert "dependency info" not in result.stderr
    assert "WARNING httpx: dependency warning" in result.stderr
