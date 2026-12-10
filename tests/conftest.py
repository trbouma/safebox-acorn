from pathlib import Path
import pytest
import os
import time


REPO_ROOT = Path(__file__).resolve().parents[1]
try:
    from dotenv import load_dotenv
except ModuleNotFoundError:
    load_dotenv = None

if load_dotenv:
    load_dotenv(REPO_ROOT / ".env")


_last_live_finished = None


@pytest.fixture(autouse=True)
def pace_live_checks(request):
    """Space live tests, including external payment tests sharing the mints."""
    global _last_live_finished
    if request.node.get_closest_marker('live') is None:
        yield
        return
    interval = float(os.getenv('ACORN_LIVE_TEST_PAUSE', '10'))
    if not 0 <= interval <= 60:
        raise ValueError('ACORN_LIVE_TEST_PAUSE must be between 0 and 60 seconds')
    if _last_live_finished is not None:
        delay = interval - (time.monotonic() - _last_live_finished)
        if delay > 0:
            time.sleep(delay)
    try:
        yield
    finally:
        _last_live_finished = time.monotonic()


@pytest.hookimpl(hookwrapper=True)
def pytest_runtest_makereport(item, call):
    outcome = yield
    report = outcome.get_result()
    scenario = getattr(item, 'callspec', None)
    scenario = scenario.params.get('relay_scenario') if scenario else None
    if not scenario or item.get_closest_marker('live') is None:
        return
    from tests.helpers import record_suitability_outcome
    record_suitability_outcome(
        scenario, item.originalname or item.name, report.when, report.outcome,
        call.excinfo.value if call.excinfo else None,
    )


def pytest_terminal_summary(terminalreporter, exitstatus, config):
    from tests.helpers import relay_suitability_summary_rows

    rows = relay_suitability_summary_rows()
    if exitstatus in {2, 3, 4, 5}:
        for row in rows:
            if row['status'] == 'Suitable':
                row['status'] = 'Incomplete; test session did not finish normally'
    if not rows:
        return

    terminalreporter.section("Acorn relay suitability summary")
    for row in rows:
        elapsed = f"{row['elapsed']:.1f}s"
        terminalreporter.write_line(
            f"{row['status']}: {row['relay']} "
            f"({row['scenario']}, {elapsed})"
        )
        terminalreporter.write_line(f"  Observed: {row['observed']}")
        terminalreporter.write_line(
            "  Ledger row: "
            f"| `{row['relay']}` | {row['status']} | {row['observed']} | "
            f"~{elapsed} |  |"
        )
