"""Behaviour of the release distribution verification helper.

The helper is the gate between the build job's digest report and every job
that publishes the distributions. These tests drive both the happy path and
each way a directory can disagree with that report.
"""

from __future__ import annotations

import shutil
import typing as typ

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from scripts.verify_build_distributions import (
    DistributionIdentity,
    DistributionVerificationError,
    UnexpectedEntriesError,
    main,
    sha256_of,
    verify,
)

if typ.TYPE_CHECKING:
    import pathlib

WHEEL = "falcon_pachinko-0.1.0a3-py3-none-any.whl"
SDIST = "falcon_pachinko-0.1.0a3.tar.gz"


@pytest.fixture
def publish_dir(tmp_path: pathlib.Path) -> pathlib.Path:
    """Provide a publish directory holding one wheel and one sdist."""
    directory = tmp_path / "publish"
    directory.mkdir()
    (directory / WHEEL).write_bytes(b"wheel bytes")
    (directory / SDIST).write_bytes(b"sdist bytes")
    return directory


def _identity(path: pathlib.Path) -> DistributionIdentity:
    """Return the name and digest of *path* as the build job reports them.

    Parameters
    ----------
    path : pathlib.Path
        A distribution file.

    Returns
    -------
    DistributionIdentity
        The file's name and SHA-256 digest.
    """
    return DistributionIdentity(path.name, sha256_of(path))


def _verify(directory: pathlib.Path, *, wheel_name: str = WHEEL) -> None:
    """Verify *directory* against the digests it currently holds.

    Parameters
    ----------
    directory : pathlib.Path
        The directory to verify.
    wheel_name : str
        The wheel name to report as expected.
    """
    verify(
        directory,
        wheel=DistributionIdentity(wheel_name, sha256_of(directory / WHEEL)),
        sdist=_identity(directory / SDIST),
    )


def test_matching_distributions_are_accepted(publish_dir: pathlib.Path) -> None:
    """The exact files the build reported pass the check."""
    verify(
        publish_dir,
        wheel=_identity(publish_dir / WHEEL),
        sdist=_identity(publish_dir / SDIST),
    )


def test_a_different_wheel_name_is_refused(publish_dir: pathlib.Path) -> None:
    """A renamed wheel is not the artefact the build job measured."""
    with pytest.raises(DistributionVerificationError, match="expected"):
        _verify(publish_dir, wheel_name="other.whl")


def test_a_different_digest_is_refused(publish_dir: pathlib.Path) -> None:
    """Different bytes under the same name are refused."""
    directory = publish_dir
    with pytest.raises(DistributionVerificationError, match="sha256"):
        verify(
            directory,
            wheel=DistributionIdentity(WHEEL, "0" * 64),
            sdist=_identity(directory / SDIST),
        )


def test_a_different_sdist_name_is_refused(publish_dir: pathlib.Path) -> None:
    """A renamed sdist is not the artefact the build job measured."""
    directory = publish_dir
    with pytest.raises(DistributionVerificationError, match="expected"):
        verify(
            directory,
            wheel=_identity(directory / WHEEL),
            sdist=DistributionIdentity("other.tar.gz", sha256_of(directory / SDIST)),
        )


@pytest.mark.parametrize(
    ("case", "message"),
    [("wrong-digest", "sha256"), ("missing", "source distribution")],
    ids=["wrong-digest", "missing"],
)
def test_an_sdist_that_disagrees_with_the_report_is_refused(
    publish_dir: pathlib.Path, case: str, message: str
) -> None:
    """The sdist's presence and bytes are both checked against the report."""
    directory = publish_dir
    if case == "missing":
        (directory / SDIST).unlink()
    with pytest.raises(DistributionVerificationError, match=message):
        verify(
            directory,
            wheel=_identity(directory / WHEEL),
            sdist=DistributionIdentity(SDIST, "0" * 64),
        )


def test_an_extra_distribution_is_refused(publish_dir: pathlib.Path) -> None:
    """A second wheel is an entry the build report never named."""
    directory = publish_dir
    (directory / "extra.whl").write_bytes(b"extra")
    with pytest.raises(UnexpectedEntriesError, match="unexpected entries"):
        _verify(directory)


def test_an_unexpected_file_is_refused(publish_dir: pathlib.Path) -> None:
    """A non-distribution beside the pair is also a handoff failure."""
    directory = publish_dir
    (directory / "notes.txt").write_text("unexpected", encoding="utf-8")
    with pytest.raises(DistributionVerificationError, match="unexpected entries"):
        _verify(directory)


def test_an_unexpected_directory_is_refused(publish_dir: pathlib.Path) -> None:
    """A directory beside the pair is an entry this gate did not expect."""
    directory = publish_dir
    (directory / "notes").mkdir()
    with pytest.raises(DistributionVerificationError, match="unexpected entries"):
        _verify(directory)


_EXTRA_ENTRIES = (
    "extra.whl",
    "extra.tar.gz",
    "other.whl",
    "notes",
    "notes.txt",
    "pkg.egg-info",
)


def _write_entry(path: pathlib.Path, *, is_directory: bool) -> None:
    """Create one unexpected entry as a directory or a regular file."""
    if is_directory:
        path.mkdir()
    else:
        path.write_bytes(b"extra")


@settings(
    max_examples=25,
    deadline=None,
    suppress_health_check=[HealthCheck.function_scoped_fixture],
)
@given(
    entries=st.dictionaries(st.sampled_from(_EXTRA_ENTRIES), st.booleans(), min_size=1)
)
def test_every_unexpected_entry_kind_is_refused(
    tmp_path: pathlib.Path, entries: dict[str, bool]
) -> None:
    """Any entry the report did not name is refused, as a file or directory."""
    root = tmp_path / "case"
    shutil.rmtree(root, ignore_errors=True)
    root.mkdir()
    (root / WHEEL).write_bytes(b"wheel bytes")
    (root / SDIST).write_bytes(b"sdist bytes")
    for name, is_directory in entries.items():
        _write_entry(root / name, is_directory=is_directory)
    with pytest.raises(UnexpectedEntriesError, match="unexpected entries"):
        verify(
            root,
            wheel=_identity(root / WHEEL),
            sdist=_identity(root / SDIST),
        )


@pytest.mark.parametrize(
    ("wheel_name", "expected"),
    [(WHEEL, (0, None)), ("other.whl", (1, "::error::"))],
    ids=["matching", "refused"],
)
def test_the_cli_reports_the_verification_outcome(
    publish_dir: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    wheel_name: str,
    expected: tuple[int, str | None],
) -> None:
    """A matching pair exits zero; a refusal exits one with an annotation."""
    directory = publish_dir
    expected_status, expected_annotation = expected
    status = main([
        "--directory",
        str(directory),
        "--wheel-name",
        wheel_name,
        "--wheel-sha256",
        sha256_of(directory / WHEEL),
        "--sdist-name",
        SDIST,
        "--sdist-sha256",
        sha256_of(directory / SDIST),
    ])
    error = capsys.readouterr().err
    is_annotated = "::error::" in error
    assert status == expected_status, f"unexpected exit status: {status}"
    assert is_annotated == (expected_annotation is not None), (
        f"error annotation {is_annotated} does not match the expected outcome"
    )
