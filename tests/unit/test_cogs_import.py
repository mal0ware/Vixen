"""Every cog module imports cleanly, so a missing dependency fails here, not at startup.

On 2026-12-17 cogs.fin_cog failed to load in the running bot because mplfinance imports
`six` without declaring it; no test imported the charts module, so CI stayed green.
"""

import importlib
from pathlib import Path

import pytest

COGS = sorted(
    p.stem for p in (Path(__file__).parents[2] / "cogs").glob("*.py") if p.stem != "__init__"
)


@pytest.mark.parametrize("name", COGS)
def test_cog_imports(name: str) -> None:
    importlib.import_module(f"cogs.{name}")


def test_charts_service_imports() -> None:
    importlib.import_module("vixen.services.charts")
