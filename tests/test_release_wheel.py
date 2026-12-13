"""Behaviour of the two-build release wheel recipe.

``make release-wheel`` proves the wheel is deterministic: it builds the sdist
once, builds the wheel from that sdist twice, and compares the two SHA-256
digests. These tests drive each failure branch with fabricated build outputs,
so a broken comparison fails here rather than during a release. The recipe
receives its build runner, workspace, environment and cleanup step explicitly,
so no test replaces a module global.
"""

from __future__ import annotations

import os
import pathlib
import subprocess  # ruff: ignore[suspicious-subprocess-import] - runs fixed fixture commands
import typing as typ

import pytest

from scripts import release_wheel
from scripts.release_wheel import (
    BuildIsolationDisabledError,
    CommitTimeError,
    ReleaseBuildError,
    build_command,
    build_environment,
    build_release,
    compare_wheels,
    git_commit_time,
    main,
    run_build,
)
from scripts.verify_build_distributions import (
    DistributionVerificationError,
    sha256_of,
    single_distribution,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

WHEEL = "falcon_pachinko-0.1.0a3-py3-none-any.whl"
SDIST = "falcon_pachinko-0.1.0a3.tar.gz"
REQUIRED_OPTIONS = (
    "--build-constraint",
    "build-constraints.txt",
    "--require-build-hashes",
    "--no-cache",
)


@pytest.fixture
def wheels(tmp_path: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    """Provide two byte-identical wheel builds in separate directories."""
    paths = (tmp_path / "dist" / WHEEL, tmp_path / "repeat" / WHEEL)
    for path in paths:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"wheel bytes")
    return paths


def test_identical_wheels_share_a_digest(
    wheels: tuple[pathlib.Path, pathlib.Path],
) -> None:
    """Two builds of the same sdist pass and report their shared digest."""
    first, second = wheels
    assert compare_wheels(first, second) == sha256_of(first), (
        "the reported digest must be the wheel's own digest"
    )


def test_different_wheel_names_are_refused(tmp_path: pathlib.Path) -> None:
    """A renamed second wheel is not the same artefact."""
    first = tmp_path / "dist" / WHEEL
    second = tmp_path / "repeat" / "other.whl"
    for path in (first, second):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"wheel bytes")
    with pytest.raises(ReleaseBuildError, match="names differ"):
        compare_wheels(first, second)


def test_different_wheel_digests_are_refused(tmp_path: pathlib.Path) -> None:
    """Different bytes under the same name are not deterministic."""
    first = tmp_path / "dist" / WHEEL
    second = tmp_path / "repeat" / WHEEL
    first.parent.mkdir(parents=True)
    second.parent.mkdir(parents=True)
    first.write_bytes(b"first bytes")
    second.write_bytes(b"second bytes")
    with pytest.raises(ReleaseBuildError, match="digests differ"):
        compare_wheels(first, second)


def test_one_distribution_is_accepted(tmp_path: pathlib.Path) -> None:
    """A directory holding one match yields that file."""
    wheel = tmp_path / WHEEL
    wheel.write_bytes(b"wheel bytes")
    assert single_distribution(tmp_path, "*.whl", "wheel") == wheel, (
        "the only wheel in the directory must be returned"
    )


@pytest.mark.parametrize("names", [(), ("one.whl", "two.whl")], ids=["none", "two"])
def test_an_ambiguous_distribution_count_is_refused(
    tmp_path: pathlib.Path, names: tuple[str, ...]
) -> None:
    """Zero or two matches mean the build produced the wrong artefact."""
    for name in names:
        (tmp_path / name).write_bytes(b"wheel bytes")
    with pytest.raises(DistributionVerificationError, match="exactly one"):
        single_distribution(tmp_path, "*.whl", "wheel")


def test_every_build_command_is_verified() -> None:
    """Each build constrains, hashes and uncaches its isolated inputs."""
    command = build_command("--sdist", constraints="build-constraints.txt")
    missing = [option for option in REQUIRED_OPTIONS if option not in command]
    assert not missing, f"the build command lacks {missing}"
    assert "--no-build-isolation" not in command, "the release build must stay isolated"


def test_run_build_uses_the_verified_command(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The production adapter runs the verified command with the given cwd and env."""
    captured: dict[str, object] = {}

    def fake_run(
        command: list[str], **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        """Capture the command and settings the adapter supplies."""
        captured["command"] = command
        captured.update(kwargs)
        return subprocess.CompletedProcess(args=command, returncode=0)

    monkeypatch.setattr(release_wheel.subprocess, "run", fake_run)
    environment = {"SOURCE_DATE_EPOCH": "7", "UV": "/opt/uv"}
    run_build(
        "--sdist",
        constraints="build-constraints.txt",
        environment=environment,
        workspace=tmp_path,
    )

    command = typ.cast("list[str]", captured["command"])
    expected = build_command(
        "--sdist", constraints="build-constraints.txt", uv="/opt/uv"
    )
    missing = [option for option in REQUIRED_OPTIONS if option not in command]
    assert command == expected, "the adapter must run the verified command"
    assert command[0] == "/opt/uv", "the environment's UV override must be honoured"
    assert not missing, f"the build command lacks {missing}"
    assert "--no-build-isolation" not in command, "the release build must stay isolated"
    assert captured["cwd"] == tmp_path, "the injected workspace must be the cwd"
    assert captured["env"] == environment, "the supplied environment must be used"
    assert captured["check"] is True, "a non-zero build exit must raise"


def test_the_build_environment_sets_the_commit_time() -> None:
    """The commit time is injected into a copy of the inherited environment."""
    environment = build_environment({"PATH": "/bin"}, epoch="7")
    assert environment == {"PATH": "/bin", "SOURCE_DATE_EPOCH": "7"}, (
        "the build must see the injected commit time and the inherited variables"
    )


@pytest.mark.parametrize("value", ["1", "true", "yes", "on"])
def test_a_disabled_isolation_override_is_refused(value: str) -> None:
    """An inherited override would bypass the hash-checked build requirements."""
    with pytest.raises(BuildIsolationDisabledError, match="UV_NO_BUILD_ISOLATION"):
        build_environment({"UV_NO_BUILD_ISOLATION": value}, epoch="7")


def test_run_build_refuses_the_override_before_starting_uv(
    tmp_path: pathlib.Path,
) -> None:
    """The adapter checks the environment before it spawns anything."""
    with pytest.raises(BuildIsolationDisabledError, match="UV_NO_BUILD_ISOLATION"):
        run_build(
            "--sdist",
            constraints="build-constraints.txt",
            environment={"UV_NO_BUILD_ISOLATION": "1"},
            workspace=tmp_path,
        )


def test_a_missing_commit_time_is_an_explicit_error(tmp_path: pathlib.Path) -> None:
    """A workspace without Git history reports a named release-build error."""
    with pytest.raises(CommitTimeError, match="commit timestamp"):
        git_commit_time(tmp_path)


class SyntheticBuildFailureError(ReleaseBuildError):
    """The substituted build reports a deterministic refusal."""

    def __init__(self) -> None:
        """Build the exception message."""
        super().__init__("the two wheels differ")


def _out_dir(arguments: tuple[str, ...]) -> pathlib.Path:
    """Return the directory named by a build's ``--out-dir`` argument.

    Parameters
    ----------
    arguments : tuple of str
        The arguments passed to one build.

    Returns
    -------
    pathlib.Path
        The build's output directory.
    """
    return pathlib.Path(arguments[arguments.index("--out-dir") + 1])


_FIXED_EPOCH = "1700000000"
_COMMIT_EPOCH = 1700000000


def _leave_workspace_alone(_workspace: pathlib.Path) -> None:
    """Leave the workspace's build state as it is."""


def _fixed_commit_time(_workspace: pathlib.Path) -> str:
    """Return a fixed commit time for recipe tests."""
    return _FIXED_EPOCH


def _recipe(
    workspace: pathlib.Path,
    build: release_wheel.BuildRunner,
    clear: cabc.Callable[[pathlib.Path], None] = _leave_workspace_alone,
) -> release_wheel.BuildRecipe:
    """Assemble a recipe whose build and cleanup steps are test doubles."""
    return release_wheel.BuildRecipe(
        workspace=workspace,
        environment={"SOURCE_DATE_EPOCH": _FIXED_EPOCH},
        adapters=release_wheel.BuildAdapters(build, clear, _fixed_commit_time),
    )


def test_build_release_builds_the_wheel_twice_from_the_sdist(
    tmp_path: pathlib.Path,
) -> None:
    """The recipe builds the sdist, then compares two wheels built from it."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    (workspace / "dist").mkdir()
    (workspace / "dist" / "old.whl").write_bytes(b"stale wheel")
    calls: list[tuple[tuple[str, ...], str, dict[str, str], pathlib.Path]] = []
    cleared: list[pathlib.Path] = []

    def fake_build(
        *arguments: str,
        constraints: str,
        environment: cabc.Mapping[str, str],
        workspace: pathlib.Path,
    ) -> None:
        """Record the call and write the artefact the real build would."""
        calls.append((arguments, constraints, dict(environment), workspace))
        out_dir = _out_dir(arguments)
        name = SDIST if "--sdist" in arguments else WHEEL
        (out_dir / name).write_bytes(b"artefact bytes")

    digest = build_release(
        pathlib.Path("dist"), recipe=_recipe(workspace, fake_build, cleared.append)
    )

    assert not (workspace / "dist" / "old.whl").exists(), (
        "a stale wheel must not survive into the comparison"
    )
    assert len(calls) == 3, f"expected three builds, got {len(calls)}"
    sdist_call, first_wheel, second_wheel = calls
    assert sdist_call[0][0] == "--sdist", "the first build must create the sdist"
    assert not any(argument.endswith(".tar.gz") for argument in sdist_call[0]), (
        "the sdist build must not read an existing sdist"
    )
    for description, call in (("first", first_wheel), ("second", second_wheel)):
        assert call[0][0].endswith(".tar.gz"), (
            f"the {description} wheel build must read the sdist"
        )
        assert "--wheel" in call[0], f"the {description} build must create a wheel"
    assert _out_dir(first_wheel[0]) != _out_dir(second_wheel[0]), (
        "the two wheel builds need separate output directories"
    )
    assert all(call[2] == {"SOURCE_DATE_EPOCH": _FIXED_EPOCH} for call in calls), (
        "every build must share the injected environment"
    )
    assert all(call[3] == workspace for call in calls), (
        "every build must run in the injected workspace"
    )
    assert cleared == [workspace, workspace, workspace], (
        "stale state is cleared in the injected workspace before each build"
    )
    assert all(call[1] == "build-constraints.txt" for call in calls), (
        "every build must use the reviewed constraints file"
    )
    assert digest == sha256_of(workspace / "dist" / WHEEL), (
        "the function must report the shared wheel digest"
    )


def test_build_release_refuses_two_wheels_with_different_digests(
    tmp_path: pathlib.Path,
) -> None:
    """The orchestration itself fails when the two wheel builds disagree."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    def fake_build(
        *arguments: str,
        constraints: str,
        environment: cabc.Mapping[str, str],
        workspace: pathlib.Path,
    ) -> None:
        """Write a sdist, then different bytes for each wheel build."""
        out_dir = _out_dir(arguments)
        if "--sdist" in arguments:
            (out_dir / SDIST).write_bytes(b"sdist bytes")
        elif out_dir == workspace / "dist":
            (out_dir / WHEEL).write_bytes(b"first wheel")
        else:
            (out_dir / WHEEL).write_bytes(b"second wheel")

    with pytest.raises(ReleaseBuildError, match="digests differ"):
        build_release(pathlib.Path("dist"), recipe=_recipe(workspace, fake_build))


def test_build_release_refuses_two_wheels_with_different_names(
    tmp_path: pathlib.Path,
) -> None:
    """A renamed second wheel is not a deterministic rebuild."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()

    def fake_build(
        *arguments: str,
        constraints: str,
        environment: cabc.Mapping[str, str],
        workspace: pathlib.Path,
    ) -> None:
        """Write a sdist, then a differently named wheel for the repeat."""
        out_dir = _out_dir(arguments)
        if "--sdist" in arguments:
            (out_dir / SDIST).write_bytes(b"sdist bytes")
        elif out_dir == workspace / "dist":
            (out_dir / WHEEL).write_bytes(b"wheel bytes")
        else:
            (out_dir / "other.whl").write_bytes(b"wheel bytes")

    with pytest.raises(ReleaseBuildError, match="names differ"):
        build_release(pathlib.Path("dist"), recipe=_recipe(workspace, fake_build))


def test_a_failed_wheel_stage_names_the_stage_and_exit_status(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A failed second wheel build reports its stage, outcome and status."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    wheel_builds = 0

    def fake_build(
        *arguments: str,
        constraints: str,
        environment: cabc.Mapping[str, str],
        workspace: pathlib.Path,
    ) -> None:
        """Succeed for the sdist, then fail the second wheel build."""
        nonlocal wheel_builds
        out_dir = _out_dir(arguments)
        if "--sdist" in arguments:
            (out_dir / SDIST).write_bytes(b"sdist bytes")
            return
        wheel_builds += 1
        if wheel_builds == 2:
            raise subprocess.CalledProcessError(returncode=3, cmd=["uv", "build"])
        (out_dir / WHEEL).write_bytes(b"wheel bytes")

    with pytest.raises(subprocess.CalledProcessError):
        build_release(pathlib.Path("dist"), recipe=_recipe(workspace, fake_build))

    annotation = capsys.readouterr().err
    expected = ("wheel-2", "failed", "exit status 3")
    missing = [text for text in expected if text not in annotation]
    assert not missing, f"the annotation lacks {missing}: {annotation!r}"


def test_main_reports_a_refusal(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A comparison failure is a non-zero exit with an Actions annotation."""

    def fail(*_args: object, **_kwargs: object) -> None:
        """Stand in for a build whose two wheels disagree."""
        raise SyntheticBuildFailureError

    status = main(
        ["--output-dir", str(tmp_path)],
        environ={},
        adapters=release_wheel.BuildAdapters(
            fail, _leave_workspace_alone, _fixed_commit_time
        ),
    )
    annotation = capsys.readouterr().err
    expected = ("::error::", "the two wheels differ")
    missing = [text for text in expected if text not in annotation]
    assert status == 1, f"unexpected exit status: {status}"
    assert not missing, f"the annotation lacks {missing}: {annotation!r}"


def test_a_stage_that_cannot_start_is_an_annotated_refusal(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A process launch failure reports the stage without leaking its details."""

    def fail(*_args: object, **_kwargs: object) -> None:
        """Stand in for a build command that cannot be started."""
        raise FileNotFoundError("/secret/path/to/uv")

    status = main(
        ["--output-dir", str(tmp_path)],
        environ={},
        adapters=release_wheel.BuildAdapters(
            fail, _leave_workspace_alone, _fixed_commit_time
        ),
    )
    annotation = capsys.readouterr().err
    expected = ("::error::", "sdist", "failed to start", "FileNotFoundError")
    missing = [text for text in expected if text not in annotation]
    assert status == 1, f"unexpected exit status: {status}"
    assert not missing, f"the annotation lacks {missing}: {annotation!r}"
    assert "/secret/path/to/uv" not in annotation, (
        "the annotation must not disclose the command path"
    )


def _git_workspace(tmp_path: pathlib.Path) -> pathlib.Path:
    """Create a Git repository with one commit at a fixed timestamp."""
    repository = tmp_path / "repository"
    repository.mkdir()
    subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - runs fixed fixture commands
        # ruff: ignore[start-process-with-partial-path] - runs a fixed git command
        ["git", "init", "-q", str(repository)],
        check=True,
    )
    identity = {
        "GIT_AUTHOR_NAME": "Release Test",
        "GIT_AUTHOR_EMAIL": "release@example.com",
        "GIT_COMMITTER_NAME": "Release Test",
        "GIT_COMMITTER_EMAIL": "release@example.com",
        "GIT_AUTHOR_DATE": f"{_COMMIT_EPOCH} +0000",
        "GIT_COMMITTER_DATE": f"{_COMMIT_EPOCH} +0000",
    }
    subprocess.run(  # ruff: ignore[subprocess-without-shell-equals-true] - runs fixed fixture commands
        # ruff: ignore[start-process-with-partial-path] - runs a fixed git command
        [
            "git",
            "-C",
            str(repository),
            "commit",
            "-q",
            "--allow-empty",
            "-m",
            "fixture",
        ],
        check=True,
        env={**os.environ, **identity},
    )
    return repository


def test_git_commit_time_reads_the_commit_timestamp(tmp_path: pathlib.Path) -> None:
    """The commit clock adapter returns the repository's exact commit time."""
    repository = _git_workspace(tmp_path)
    assert git_commit_time(repository) == str(_COMMIT_EPOCH), (
        "the adapter must return the commit's timestamp"
    )


def test_git_commit_time_rejects_non_numeric_output(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A git that reports something other than seconds is an explicit error."""
    fake_bin = tmp_path / "bin"
    fake_bin.mkdir()
    fake_git = fake_bin / "git"
    script = "#!/bin/sh" + chr(10) + "printf 'not-a-number'" + chr(10)
    fake_git.write_text(script, encoding="utf-8")
    fake_git.chmod(0o755)
    monkeypatch.setenv("PATH", f"{fake_bin}{os.pathsep}{os.environ.get('PATH', '')}")
    with pytest.raises(CommitTimeError, match="non-numeric"):
        git_commit_time(tmp_path)


def test_clear_build_state_removes_only_build_outputs(
    tmp_path: pathlib.Path,
) -> None:
    """Stale build trees and egg-info are removed; other files remain."""
    workspace = tmp_path / "workspace"
    (workspace / "build").mkdir(parents=True)
    (workspace / "pkg.egg-info").mkdir()
    (workspace / "keep.txt").write_text("keep", encoding="utf-8")

    release_wheel.clear_build_state(workspace)

    assert not (workspace / "build").exists(), "the build tree must be removed"
    assert not (workspace / "pkg.egg-info").exists(), (
        "the egg-info directory must be removed"
    )
    assert (workspace / "keep.txt").read_text(encoding="utf-8") == "keep", (
        "unrelated files must remain"
    )


def test_main_reports_success_with_the_injected_commit_time(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A successful run prints the digest and builds at the injected commit time."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    calls: list[dict[str, str]] = []

    def fake_build(
        *arguments: str,
        constraints: str,
        environment: cabc.Mapping[str, str],
        workspace: pathlib.Path,
    ) -> None:
        """Record the environment and write the artefact the real build would."""
        calls.append(dict(environment))
        out_dir = _out_dir(arguments)
        name = SDIST if "--sdist" in arguments else WHEEL
        (out_dir / name).write_bytes(b"artefact bytes")

    status = main(
        ["--output-dir", "dist"],
        workspace=workspace,
        environ={},
        adapters=release_wheel.BuildAdapters(
            fake_build, _leave_workspace_alone, _fixed_commit_time
        ),
    )
    output = capsys.readouterr()
    digest = sha256_of(workspace / "dist" / WHEEL)
    assert status == 0, f"unexpected exit status: {status}"
    assert f"release wheel sha256: {digest}" in output.out, (
        "the success path must print the shared digest"
    )
    assert calls, "the build adapter must have run"
    assert all(call.get("SOURCE_DATE_EPOCH") == _FIXED_EPOCH for call in calls), (
        "every build must receive the injected commit time"
    )


def test_a_non_zero_build_exit_is_annotated_without_paths(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """A failed build reports its stage and status, never its command paths."""
    command = [
        "/secret/uv",
        "build",
        "--build-constraint",
        "/secret/constraints.txt",
    ]

    def fail(*_args: object, **_kwargs: object) -> None:
        """Stand in for a build that exits non-zero."""
        raise subprocess.CalledProcessError(returncode=7, cmd=command)

    status = main(
        ["--output-dir", str(tmp_path)],
        environ={},
        adapters=release_wheel.BuildAdapters(
            fail, _leave_workspace_alone, _fixed_commit_time
        ),
    )
    annotation = capsys.readouterr().err
    expected = ("::error::", "sdist", "exit status 7")
    missing = [text for text in expected if text not in annotation]
    leaked = [path for path in command if path in annotation]
    assert status == 1, f"unexpected exit status: {status}"
    assert not missing, f"the annotation lacks {missing}: {annotation!r}"
    assert not leaked, f"the annotation discloses command paths: {leaked}"


def test_stage_records_carry_the_injected_timings(tmp_path: pathlib.Path) -> None:
    """The reported seconds come from the injected monotonic timer."""
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    times = iter([10.0, 11.0, 20.0, 22.0, 30.0, 30.5])
    records: list[release_wheel.StageRecord] = []

    def fake_build(
        *arguments: str,
        constraints: str,
        environment: cabc.Mapping[str, str],
        workspace: pathlib.Path,
    ) -> None:
        """Write the artefact the real build would."""
        out_dir = _out_dir(arguments)
        name = SDIST if "--sdist" in arguments else WHEEL
        (out_dir / name).write_bytes(b"artefact bytes")

    adapters = release_wheel.BuildAdapters(
        fake_build,
        _leave_workspace_alone,
        _fixed_commit_time,
        report=records.append,
        timer=lambda: next(times),
    )
    recipe = release_wheel.BuildRecipe(
        workspace=workspace,
        environment={"SOURCE_DATE_EPOCH": _FIXED_EPOCH},
        adapters=adapters,
    )

    build_release(pathlib.Path("dist"), recipe=recipe)

    assert [record.stage for record in records] == ["sdist", "wheel-1", "wheel-2"], (
        "each stage must be reported once, in order"
    )
    assert [record.seconds for record in records] == [1.0, 2.0, 0.5], (
        "the reported seconds must come from the injected timer"
    )
