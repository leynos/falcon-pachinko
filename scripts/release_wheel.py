"""Build the release wheel twice and prove the two builds agree.

The release wheel is built from the sdist, so the sdist is the input a
consumer sees. Building the wheel twice from that same sdist and comparing the
two SHA-256 digests catches a recipe that embeds a timestamp, a random
identifier, or an ordering that varies between runs.

The recipe lives here rather than in the Makefile so each failure branch can be
tested without invoking a real build. Its dependencies — the build runner, the
workspace, the environment and the commit clock — are injected, so a test never
has to replace a module global to exercise the orchestration.
"""

from __future__ import annotations

import argparse
import dataclasses as dc
import os
import pathlib
import shutil
import subprocess  # ruff: ignore[suspicious-subprocess-import] - runs the repository's release build
import sys
import tempfile
import time
import typing as typ

from scripts.verify_build_distributions import (
    DistributionVerificationError,
    sha256_of,
    single_distribution,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
DEFAULT_CONSTRAINTS = "build-constraints.txt"
_BUILD_FLAGS = ("--no-cache", "--require-build-hashes")
#: uv reads this to run the backend from the project environment instead of an
#: isolated one, which would bypass the hash-checked build requirements.
_NO_BUILD_ISOLATION = "UV_NO_BUILD_ISOLATION"
_SOURCE_DATE_EPOCH = "SOURCE_DATE_EPOCH"


class ReleaseBuildError(RuntimeError):
    """A release build did not produce the artefact the recipe expects."""


class BuildIsolationDisabledError(ReleaseBuildError):
    """The environment asks uv to reuse installed build dependencies."""

    def __init__(self, value: str) -> None:
        """Build the exception message."""
        super().__init__(
            f"{_NO_BUILD_ISOLATION}={value!r} is set; the release build requires "
            "uv's isolated build environment so the hashed constraints apply"
        )


class CommitTimeError(ReleaseBuildError):
    """The workspace's commit timestamp could not be read."""


class StageLaunchError(ReleaseBuildError):
    """A build stage could not start its process."""

    def __init__(self, stage: str) -> None:
        """Build the exception message."""
        super().__init__(f"{stage} could not start the build command")


class WheelNameMismatchError(ReleaseBuildError):
    """The two wheel builds produced different file names."""

    def __init__(self, first: pathlib.Path, second: pathlib.Path) -> None:
        """Build the exception message."""
        super().__init__(f"wheel names differ: {first.name} != {second.name}")


class WheelDigestMismatchError(ReleaseBuildError):
    """The two wheel builds produced different bytes."""

    def __init__(
        self,
        first: pathlib.Path,
        first_digest: str,
        second: pathlib.Path,
        second_digest: str,
    ) -> None:
        """Build the exception message."""
        super().__init__(
            f"wheel digests differ: {first.name} {first_digest} != "
            f"{second.name} {second_digest}"
        )


class BuildRunner(typ.Protocol):
    """Run one isolated, hash-verified uv build in an explicit workspace."""

    def __call__(
        self,
        *arguments: str,
        constraints: str,
        environment: cabc.Mapping[str, str],
        workspace: pathlib.Path,
    ) -> None:
        """Run the build, raising on a non-zero exit status."""


@dc.dataclass(frozen=True, slots=True)
class StageRecord:
    """One measured build stage.

    ``error_name`` is set when the stage could not start or reported a
    release-build failure; ``exit_status`` is set when the build process exited
    non-zero. A stage with neither completed successfully.
    """

    stage: str
    seconds: float
    exit_status: int | None = None
    error_name: str | None = None


def report_stage(record: StageRecord) -> None:
    """Emit the GitHub Actions annotation for one measured build stage.

    Only the fixed stage label, the elapsed seconds, the outcome and — for a
    failure — its exit status or exception class are printed. Constraints
    contents, environment values, and filesystem paths stay out of the log.

    Parameters
    ----------
    record : StageRecord
        The measured stage to report.
    """
    if record.error_name is not None:
        print(
            f"::error::{record.stage} failed to start in {record.seconds:.3f}s "
            f"({record.error_name})",
            file=sys.stderr,
        )
    elif record.exit_status is not None:
        print(
            f"::error::{record.stage} failed in {record.seconds:.3f}s with "
            f"exit status {record.exit_status}",
            file=sys.stderr,
        )
    else:
        print(
            f"::notice::{record.stage} succeeded in {record.seconds:.3f}s",
            file=sys.stderr,
        )


def build_command(*arguments: str, constraints: str, uv: str = "uv") -> list[str]:
    """Return the uv command for one isolated, hash-verified build.

    Parameters
    ----------
    *arguments : str
        The build arguments, such as ``--sdist`` or the sdist path.
    constraints : str
        The constraints file naming and hashing every build requirement.
    uv : str
        The uv executable. Callers pass the environment's ``UV`` override so
        an explicitly selected uv is the one that runs.

    Returns
    -------
    list of str
        The command, including the constraint and integrity flags. Every
        build goes through this function, so a new invocation cannot quietly
        drop one of them.
    """
    return [
        uv,
        "build",
        *arguments,
        "--build-constraint",
        constraints,
        *_BUILD_FLAGS,
    ]


def build_environment(base: cabc.Mapping[str, str], *, epoch: str) -> dict[str, str]:
    """Return the build environment with ``SOURCE_DATE_EPOCH`` set.

    Parameters
    ----------
    base : collections.abc.Mapping[str, str]
        The inherited environment for the build.
    epoch : str
        The workspace commit time, as whole seconds since the Unix epoch.

    Returns
    -------
    dict of str to str
        A copy of ``base`` carrying ``SOURCE_DATE_EPOCH``.

    Raises
    ------
    BuildIsolationDisabledError
        If ``base`` sets ``UV_NO_BUILD_ISOLATION`` to a non-empty value. uv
        treats such a value as enabled and would run the backend from the
        project environment, where the hashed build constraints do not apply.
    """
    disabled = base.get(_NO_BUILD_ISOLATION, "")
    if disabled:
        raise BuildIsolationDisabledError(disabled)
    return {**base, _SOURCE_DATE_EPOCH: epoch}


def run_build(
    *arguments: str,
    constraints: str,
    environment: cabc.Mapping[str, str],
    workspace: pathlib.Path,
) -> None:
    """Run one isolated, hash-verified uv build in *workspace*.

    Parameters
    ----------
    *arguments : str
        The build arguments, such as ``--sdist`` or the sdist path.
    constraints : str
        The constraints file naming and hashing every build requirement.
    environment : collections.abc.Mapping[str, str]
        The environment for the build; it carries ``SOURCE_DATE_EPOCH``.
    workspace : pathlib.Path
        The directory the build runs in.

    Raises
    ------
    BuildIsolationDisabledError
        If ``environment`` sets ``UV_NO_BUILD_ISOLATION`` to a non-empty
        value.

    Notes
    -----
    A non-zero build exit status propagates as
    ``subprocess.CalledProcessError``.
    """
    disabled = environment.get(_NO_BUILD_ISOLATION, "")
    if disabled:
        raise BuildIsolationDisabledError(disabled)
    subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - executes only the configured uv command
        build_command(
            *arguments,
            constraints=constraints,
            uv=environment.get("UV", "uv"),
        ),
        check=True,
        cwd=workspace,
        env=dict(environment),
    )


def git_commit_time(workspace: pathlib.Path) -> str:
    """Return *workspace*'s current commit timestamp.

    Parameters
    ----------
    workspace : pathlib.Path
        A Git working tree.

    Returns
    -------
    str
        The commit time as whole seconds since the Unix epoch.

    Raises
    ------
    CommitTimeError
        If Git cannot report the commit time or reports a non-numeric value.
    """
    try:
        completed = subprocess.run(
            # ruff: ignore[start-process-with-partial-path] - runs a fixed git query
            ["git", "log", "-1", "--format=%ct"],
            check=True,
            capture_output=True,
            text=True,
            cwd=workspace,
        )
    except (OSError, subprocess.CalledProcessError) as error:
        msg = f"cannot read the commit timestamp in {workspace}: {error}"
        raise CommitTimeError(msg) from error
    epoch = completed.stdout.strip()
    if not epoch.isdigit():
        msg = f"git reported a non-numeric commit timestamp: {epoch!r}"
        raise CommitTimeError(msg)
    return epoch


def clear_build_state(workspace: pathlib.Path) -> None:
    """Remove the working files a previous build may have left in *workspace*.

    A stale ``build`` tree or ``*.egg-info`` directory can change what the
    next build packages, which would make the comparison meaningless.

    Parameters
    ----------
    workspace : pathlib.Path
        The directory the build runs in.
    """
    shutil.rmtree(workspace / "build", ignore_errors=True)
    for egg_info in workspace.glob("*.egg-info"):
        shutil.rmtree(egg_info, ignore_errors=True)


@dc.dataclass(frozen=True, slots=True)
class BuildAdapters:
    """The process boundary the release recipe runs through."""

    build: BuildRunner
    clear: cabc.Callable[[pathlib.Path], None]
    commit_time: cabc.Callable[[pathlib.Path], str]
    report: cabc.Callable[[StageRecord], None] = report_stage


@dc.dataclass(frozen=True, slots=True)
class BuildRecipe:
    """The workspace, environment and adapters one release build uses."""

    workspace: pathlib.Path
    environment: cabc.Mapping[str, str]
    adapters: BuildAdapters
    constraints: str = DEFAULT_CONSTRAINTS


#: The production process boundary, resolved once so ``main`` keeps a
#: reference rather than calling constructors in its parameter defaults.
DEFAULT_ADAPTERS = BuildAdapters(run_build, clear_build_state, git_commit_time)


def compare_wheels(first: pathlib.Path, second: pathlib.Path) -> str:
    """Require two independently built wheels to be identical.

    Parameters
    ----------
    first : pathlib.Path
        The wheel built into the output directory.
    second : pathlib.Path
        The wheel built into the repeat directory.

    Returns
    -------
    str
        The shared SHA-256 digest.

    Raises
    ------
    WheelDigestMismatchError
        If the bytes differ.
    WheelNameMismatchError
        If the file names differ.
    """
    if first.name != second.name:
        raise WheelNameMismatchError(first, second)
    first_digest = sha256_of(first)
    second_digest = sha256_of(second)
    if first_digest != second_digest:
        raise WheelDigestMismatchError(first, first_digest, second, second_digest)
    return first_digest


def _run_stage(stage: str, arguments: tuple[str, ...], *, recipe: BuildRecipe) -> None:
    """Run one named build stage and record its time and outcome.

    Only the fixed stage label, the elapsed seconds, and — on a non-zero exit —
    the status are reported. Constraints contents, environment values, and
    filesystem paths stay out of the annotation.

    Parameters
    ----------
    stage : str
        A fixed label from ``sdist``, ``wheel-1`` or ``wheel-2``.
    arguments : tuple of str
        The build arguments for this stage.
    recipe : BuildRecipe
        The workspace, environment and adapters for the build.

    Raises
    ------
    subprocess.CalledProcessError
        If the build exits non-zero.
    StageLaunchError
        If the build process cannot be started.
    ReleaseBuildError
        If the build runner reports a release-build failure.
    DistributionVerificationError
        If the build runner reports a verification failure.
    """
    started = time.perf_counter()
    try:
        recipe.adapters.build(
            *arguments,
            constraints=recipe.constraints,
            environment=recipe.environment,
            workspace=recipe.workspace,
        )
    except OSError as error:
        recipe.adapters.report(
            StageRecord(
                stage,
                time.perf_counter() - started,
                error_name=type(error).__name__,
            )
        )
        raise StageLaunchError(stage) from error
    except subprocess.CalledProcessError as error:
        recipe.adapters.report(
            StageRecord(
                stage,
                time.perf_counter() - started,
                exit_status=error.returncode,
            )
        )
        raise
    except (ReleaseBuildError, DistributionVerificationError) as error:
        recipe.adapters.report(
            StageRecord(
                stage,
                time.perf_counter() - started,
                error_name=type(error).__name__,
            )
        )
        raise
    recipe.adapters.report(StageRecord(stage, time.perf_counter() - started))


def build_release(output_dir: pathlib.Path, *, recipe: BuildRecipe) -> str:
    """Build the sdist, then build its wheel twice and compare the digests.

    Parameters
    ----------
    output_dir : pathlib.Path
        Where the sdist and the first wheel are written. A relative path
        resolves against the recipe's workspace.
    recipe : BuildRecipe
        The workspace, environment and adapters for every build.

    Returns
    -------
    str
        The shared SHA-256 digest of the two wheels.

    Notes
    -----
    The function deletes every ``*.whl`` and ``*.tar.gz`` file already in
    *output_dir* before it builds, so the directory must hold only release
    artefacts. It also creates the repeat directory beside *output_dir* and
    clears build state in the recipe's workspace; those are the only filesystem
    effects, and they stay within the injected workspace and output directory.
    """
    directory = (
        output_dir if output_dir.is_absolute() else recipe.workspace / output_dir
    )
    directory.mkdir(parents=True, exist_ok=True)
    for artefact in (*directory.glob("*.whl"), *directory.glob("*.tar.gz")):
        artefact.unlink()
    recipe.adapters.clear(recipe.workspace)
    _run_stage("sdist", ("--sdist", "--out-dir", str(directory)), recipe=recipe)
    sdist = single_distribution(directory, "*.tar.gz", "source distribution")
    with tempfile.TemporaryDirectory(
        prefix=f"{directory.name}-repeat.", dir=directory.parent
    ) as repeat:
        repeat_dir = pathlib.Path(repeat)
        recipe.adapters.clear(recipe.workspace)
        _run_stage(
            "wheel-1",
            (str(sdist), "--wheel", "--out-dir", str(directory)),
            recipe=recipe,
        )
        recipe.adapters.clear(recipe.workspace)
        _run_stage(
            "wheel-2",
            (str(sdist), "--wheel", "--out-dir", str(repeat_dir)),
            recipe=recipe,
        )
        first = single_distribution(directory, "*.whl", "wheel")
        second = single_distribution(repeat_dir, "*.whl", "wheel")
        return compare_wheels(first, second)


def _parser() -> argparse.ArgumentParser:
    """Return the command-line parser for the release build."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--output-dir", type=pathlib.Path, default=pathlib.Path("dist"))
    parser.add_argument("--constraints", default=DEFAULT_CONSTRAINTS)
    return parser


def main(
    argv: list[str] | None = None,
    *,
    workspace: pathlib.Path = REPO_ROOT,
    environ: cabc.Mapping[str, str] | None = None,
    adapters: BuildAdapters = DEFAULT_ADAPTERS,
) -> int:
    """Build the release wheel twice and report the shared digest.

    Parameters
    ----------
    argv : list of str, optional
        The command-line arguments; defaults to ``sys.argv[1:]``.
    workspace : pathlib.Path
        The Git working tree to build in.
    environ : collections.abc.Mapping[str, str], optional
        The inherited environment; defaults to ``os.environ``. The commit
        timestamp is added by :func:`build_environment`.
    adapters : BuildAdapters
        The process boundary for the builds and their cleanup.

    Returns
    -------
    int
        Zero when both builds agree, otherwise one.
    """
    arguments = _parser().parse_args(argv)
    base = os.environ if environ is None else environ
    try:
        environment = build_environment(base, epoch=adapters.commit_time(workspace))
        recipe = BuildRecipe(
            workspace=workspace,
            environment=environment,
            adapters=adapters,
            constraints=arguments.constraints,
        )
        digest = build_release(arguments.output_dir, recipe=recipe)
    except (ReleaseBuildError, DistributionVerificationError) as error:
        print(f"::error::{error}", file=sys.stderr)
        return 1
    except subprocess.CalledProcessError as error:
        print(f"::error::build command failed: {error.cmd}", file=sys.stderr)
        return 1
    print(f"release wheel sha256: {digest}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
