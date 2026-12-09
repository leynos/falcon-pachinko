"""The pytest worker count the test targets hand to xdist.

``make test`` and ``make test-ci`` pass ``-n $(PYTEST_WORKERS) --dist loadfile``.
The default is two workers, the cores a billed runner has, and
``PYTEST_WORKERS=0`` is the documented serial opt-out. These tests read the
dry-run command line, so each fails if the default, the distribution mode or
the override stops reaching pytest. They do not test xdist's own scheduling.

Run with:

    uv run pytest tests/workflow_contracts/test_pytest_workers.py
"""

from __future__ import annotations

import shlex
import shutil
import subprocess  # ruff: ignore[suspicious-subprocess-import] - the tests drive make itself

import pytest

from .test_check_cv005_target import REPOSITORY_ROOT

MAKE = shutil.which("make")

pytestmark = pytest.mark.skipif(MAKE is None, reason="make is not installed")


def _runs_the_suite(words: list[str]) -> bool:
    """Report whether ``words`` is the ``uv run ... pytest -v`` suite command."""
    return words[:1] == ["uv"] and {"pytest", "-v"} <= set(words)


def _pytest_arguments(target: str, *overrides: str) -> list[str]:
    """Return the pytest arguments ``make -n <target>`` would run."""
    assert MAKE is not None, "make is required"
    completed = subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - fixed argv, no shell
        [MAKE, "--no-print-directory", "--silent", "-n", target, *overrides],
        cwd=REPOSITORY_ROOT,
        capture_output=True,
        text=True,
        check=False,
    )
    assert completed.returncode == 0, f"make -n {target} failed: {completed.stderr}"
    commands = [shlex.split(line) for line in completed.stdout.splitlines()]
    suite = [words for words in commands if _runs_the_suite(words)]
    assert suite, f"make {target} must run pytest: {completed.stdout}"
    words = suite[0]
    return words[words.index("pytest") + 1 :]


def _option_value(arguments: list[str], option: str) -> str | None:
    """Return the value following ``option``, or None when it is absent."""
    if option not in arguments:
        return None
    index = arguments.index(option)
    return arguments[index + 1] if index + 1 < len(arguments) else None


@pytest.mark.parametrize("target", ["test", "test-ci"])
def test_targets_default_to_two_workers_sharing_files(target: str) -> None:
    """With no override the targets run two workers, one module per worker."""
    arguments = _pytest_arguments(target)

    assert _option_value(arguments, "-n") == "2", (
        f"make {target} must default to two workers: {arguments!r}"
    )
    assert _option_value(arguments, "--dist") == "loadfile", (
        f"make {target} must keep each module on one worker: {arguments!r}"
    )


@pytest.mark.parametrize("target", ["test", "test-ci"])
@pytest.mark.parametrize("workers", ["0", "4"])
def test_targets_pass_the_worker_override_through(target: str, workers: str) -> None:
    """``PYTEST_WORKERS`` reaches pytest; ``0`` is the in-process serial run."""
    arguments = _pytest_arguments(target, f"PYTEST_WORKERS={workers}")

    assert _option_value(arguments, "-n") == workers, (
        f"PYTEST_WORKERS={workers} must reach make {target}'s pytest: {arguments!r}"
    )
    assert _option_value(arguments, "--dist") == "loadfile", (
        f"make {target} must keep --dist loadfile at {workers} workers: {arguments!r}"
    )
