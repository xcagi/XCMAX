"""Shared real SQL history lifecycle for application tests."""

import pytest

from tests.fixtures.backend_ci_isolation import dialogue_db as dialogue_db


@pytest.hookimpl(tryfirst=True)
def pytest_runtest_setup(item):
    """Close drain/runtime SQL connections after the test body, before unraisable collection.

    pytest's unraisable hook is a trylast pytest_runtest_call implementation, so a
    call hookwrapper cannot run between item.runtest() and that collection.
    Wrapping runtest itself releases checked-out connections first.
    """
    names = getattr(item, "fixturenames", ())
    if not {"runtime_entry", "dynamic_chat_runtime", "receipt_task"} & set(names):
        return
    original = item.runtest

    def runtest_and_close_runtime() -> None:
        try:
            original()
        finally:
            from tests.fixtures.xiaox_http_runtime import _close_fixture_runtime

            _close_fixture_runtime()

    item.runtest = runtest_and_close_runtime  # type: ignore[method-assign]
