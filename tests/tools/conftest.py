"""The tools' test settings: the suite's `test` profile, running the catalogued chat model.

Every harness here prices each call it records at the catalogued rate of the model it ran
(`tools.spend`), exactly as the deployment it measures does — and a deployment always
configures one. The suite's base `test` profile configures none, so the tools see the model
the product's own tests run as (`tests.conftest.CATALOGUED_CHAT_MODEL`).
"""

from __future__ import annotations

import pytest

from config import Environment, load_settings
from config.base import AppSettings
from tests.conftest import CATALOGUED_CHAT_MODEL


@pytest.fixture
def settings() -> AppSettings:
    """Settings for the `test` profile, with the catalogued chat model configured."""
    return load_settings(Environment.TEST).model_copy(
        update={"inference_model": CATALOGUED_CHAT_MODEL}
    )
