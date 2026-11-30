"""Synthetic CI fixtures explicitly choose their own source and event identity."""

import pytest


@pytest.fixture(scope="module", autouse=True)
def isolate_pr_scope():
    with pytest.MonkeyPatch.context() as patch:
        patch.delenv("CI_TEST_SCOPE", raising=False)
        patch.delenv("GITHUB_EVENT_NAME", raising=False)
        yield
