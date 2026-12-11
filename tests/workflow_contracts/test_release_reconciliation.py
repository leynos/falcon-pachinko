"""End-to-end behaviour of the release's asset reconciliation across its jobs.

Each test runs the checked-in steps of ``draft-release``, ``publish-pypi``, and
``publish-release`` in order, against ``gh`` and ``curl`` stand-ins whose
directories hold the GitHub Release's assets and PyPI's files. The one step
that cannot run here, pypa's upload action, is modelled as copying the staged
files to PyPI without overwriting, which is what ``skip-existing`` promises.
The assertions are about bytes: every name ends up identical on both sides,
taken from PyPI first, then GitHub, then this run, and nothing is replaced.
"""

from __future__ import annotations

import json
import re
import shutil
import sys
import typing as typ
from pathlib import PurePath

import pytest

from tests.helpers.release_workflow import (
    WORKFLOW,
    FakeRelease,
    fake_release,
    link_scripts,
    outputs,
    run_bash,
    step,
    step_script,
    steps,
)

if typ.TYPE_CHECKING:
    import pathlib as pth
    import subprocess

_TAG = "v1.2.3"
#: The bundle is named after the tag, not the run, so a re-run meets the name
#: the release already holds and uploads nothing.
_BUNDLE = f"falcon-pachinko-{_TAG}.sigstore.json"
#: One name per reconciliation case: PyPI only, GitHub only, neither, both.
_PYPI_ONLY, _GITHUB_ONLY, _NEITHER, _BOTH = (
    "p-1-py3-none-any.whl",
    "p-1-cp313-cp313-linux.whl",
    "p-1-cp313-cp313-macos.whl",
    "p-1.tar.gz",
)
_ARTEFACTS = (_PYPI_ONLY, _GITHUB_ONLY, _NEITHER, _BOTH)
_DRAFT_STEP = "Note whether the release is a draft"
_PROVENANCE_STEP = "Verify the staged assets' provenance"
_UPLOAD_STEP = "Upload the assets the release lacks"


def _declared_publish_steps() -> tuple[str, ...]:
    """Return the steps ``publish-release`` declares, in workflow order."""
    declared = tuple(
        str(item.get("name")) for item in steps(WORKFLOW, "publish-release")
    )
    for required in (_DRAFT_STEP, _PROVENANCE_STEP, _UPLOAD_STEP):
        assert required in declared, f"publish-release must declare {required!r}"
    return declared


def _steps_before_upload() -> tuple[str, ...]:
    """Return the declared steps that run before the upload command.

    Reading the order from the workflow means a YAML change that moves the
    upload ahead of provenance verification changes what this module executes.

    Returns
    -------
    tuple of str
        The declared step names from the draft step up to the upload step.
    """
    declared = _declared_publish_steps()
    provenance = declared.index(_PROVENANCE_STEP)
    upload = declared.index(_UPLOAD_STEP)
    assert provenance < upload, (
        f"publish-release must verify staged provenance before {_UPLOAD_STEP!r}"
    )
    return declared[declared.index(_DRAFT_STEP) : upload]


_PUBLISH_STEPS = _steps_before_upload()

pytestmark = pytest.mark.skipif(
    sys.platform == "win32",
    reason="The release workflow's steps run under Bash on Linux.",
)


def _local(name: str) -> bytes:
    """Return the bytes this run's build produced for ``name``."""
    return f"rebuilt {name}".encode()


def _job_directory(fake: FakeRelease, job: str) -> tuple[pth.Path, dict[str, str]]:
    """Stage one job's workspace with this run's artefacts and bundle."""
    cwd = fake.root / job
    for name in _ARTEFACTS:
        (cwd / "dist" / "publish").mkdir(parents=True, exist_ok=True)
        (cwd / "dist" / "publish" / name).write_bytes(_local(name))
    (cwd / "dist" / "attestations").mkdir(parents=True)
    (cwd / "dist" / "attestations" / _BUNDLE).write_bytes(b"bundle")
    link_scripts(cwd)
    return cwd, fake.env(GITHUB_REF_NAME=_TAG, GITHUB_OUTPUT=str(cwd / "output"))


_STEP_OUTPUT = re.compile(r"\$\{\{\s*steps\.([\w-]+)\.outputs\.([\w-]+)\s*\}\}")


def _reference(step_id: str, name: str, stated: dict[str, str]) -> str:
    """Return the value a ``steps.<id>.outputs.<name>`` reference resolves to.

    The workflow writes a step's outputs under whichever key the script chose,
    which is usually but not always ``<id>-<name>``; the bare key is the other
    form in use.

    Returns
    -------
    str
        The output value.

    Raises
    ------
    AssertionError
        If the preceding steps did not write the referenced output.
    """
    for key in (f"{step_id}-{name}", name):
        if key in stated:
            return stated[key]
    msg = f"no output {step_id}.{name} was written by the preceding steps"
    raise AssertionError(msg)


def _substitute(value: str, stated: dict[str, str]) -> str:
    """Replace each ``steps.<id>.outputs.<name>`` reference with its value."""
    return _STEP_OUTPUT.sub(
        lambda match: _reference(match.group(1), match.group(2), stated),
        value,
    )


def _run_step(
    job: str, name: str, cwd: pth.Path, env: dict[str, str]
) -> subprocess.CompletedProcess[str]:
    """Run one step with its declared ``env`` resolved as GitHub Actions does.

    Resolving the declaration rather than restating it means the test exercises
    the workflow's real wiring, including any variable a step opts into.

    Returns
    -------
    subprocess.CompletedProcess[str]
        The completed step with its output captured.
    """
    stated = outputs(cwd / "output")
    declared = typ.cast("dict[str, str]", step(job, name).get("env") or {})
    resolved = {
        variable: _substitute(str(value), stated)
        for variable, value in declared.items()
    }
    return run_bash(step_script(job, name), cwd, {**env, **resolved})


def _step(job: str, name: str, cwd: pth.Path, env: dict[str, str]) -> None:
    """Run one step and require it to succeed."""
    completed = _run_step(job, name, cwd, env)
    assert completed.returncode == 0, f"{job}/{name}: {completed.stderr}"


def _draft_and_publish_pypi(fake: FakeRelease) -> None:
    """Run the snapshot, the PyPI staging, and the modelled PyPI upload."""
    draft, env = _job_directory(fake, "draft-release")
    _step("draft-release", "Snapshot the release assets", draft, env)
    _step("draft-release", "Verify carried asset provenance", draft, env)
    pypi, env = _job_directory(fake, "publish-pypi")
    shutil.copytree(draft / "github-state", pypi / "github-state")
    _step("publish-pypi", "Fetch the PyPI index", pypi, env)
    _step("publish-pypi", "Skip artefacts already on PyPI", pypi, env)
    if outputs(pypi / "output")["remaining"] == "true":
        for staged in (pypi / "dist" / "pypi").iterdir():
            assert not (fake.pypi / staged.name).exists(), "PyPI never overwrites"
            shutil.copyfile(staged, fake.pypi / staged.name)


def _publish_release(fake: FakeRelease, *, verify: bool = True) -> pth.Path:
    """Run ``publish-release`` up to its digest check; return its workspace."""
    cwd, env = _job_directory(fake, "publish-release")
    for name in _PUBLISH_STEPS:
        _step("publish-release", name, cwd, env)
    _step("publish-release", _UPLOAD_STEP, cwd, env)
    # The index is re-read after the upload, so the digest check sees PyPI's
    # state now rather than the copy fetched before anything was published.
    _step("publish-release", "Re-fetch the PyPI index", cwd, env)
    if verify:
        _step(
            "publish-release", "Check both destinations hold the same bytes", cwd, env
        )
    return cwd


def _holdings(directory: pth.Path) -> dict[str, bytes]:
    """Return each file's bytes in one destination."""
    return {path.name: path.read_bytes() for path in directory.iterdir()}


@pytest.fixture
def fake(tmp_path: pth.Path) -> FakeRelease:
    """Return destinations seeded with one name per reconciliation case."""
    release = fake_release(tmp_path)
    (release.github / _BUNDLE).write_bytes(b"original bundle")
    (release.pypi / _PYPI_ONLY).write_bytes(b"pypi")
    (release.github / _GITHUB_ONLY).write_bytes(b"github")
    (release.pypi / _BOTH).write_bytes(b"both")
    (release.github / _BOTH).write_bytes(b"both")
    return release


@pytest.mark.parametrize(
    ("variable", "value"),
    [
        ("FAKE_ATTESTATION_EXIT", "1"),
        ("FAKE_ATTESTATION_RECORD_NAME", "different-name.whl"),
        ("FAKE_ATTESTATION_RECORD_DIGEST", "f" * 64),
        ("FAKE_ATTESTATION_RECORD_RAW", "not JSON"),
    ],
)
def test_unverified_carried_bytes_fail_before_pypi_staging_mutation(
    fake: FakeRelease, monkeypatch: pytest.MonkeyPatch, variable: str, value: str
) -> None:
    """A compromised release asset cannot gain fresh publishing provenance."""
    monkeypatch.setenv(variable, value)
    before = _holdings(fake.pypi)
    with pytest.raises(AssertionError, match="cannot safely carry GitHub asset"):
        _draft_and_publish_pypi(fake)
    assert _holdings(fake.pypi) == before, "reject before publishing any carried file"
    staged = fake.root / "publish-pypi" / "dist" / "pypi"
    assert _holdings(staged) == {name: _local(name) for name in _ARTEFACTS}, (
        "validate every carry before deleting or replacing any staged build bytes"
    )


@pytest.mark.parametrize("same_bytes", [False, True])
def test_no_untrusted_carry_does_not_require_a_provenance_record(
    fake: FakeRelease, monkeypatch: pytest.MonkeyPatch, *, same_bytes: bool
) -> None:
    """Missing releases and identical current-attested bytes remain usable."""
    if same_bytes:
        (fake.github / _GITHUB_ONLY).write_bytes(_local(_GITHUB_ONLY))
    else:
        (fake.github / _GITHUB_ONLY).unlink()
    monkeypatch.setenv("FAKE_ATTESTATION_EXIT", "1")
    _draft_and_publish_pypi(fake)
    assert (fake.pypi / _GITHUB_ONLY).read_bytes() == _local(_GITHUB_ONLY), (
        "retain this run's trusted bytes without copying unverified GitHub bytes"
    )


def test_every_name_converges_on_its_canonical_bytes(fake: FakeRelease) -> None:
    """PyPI's bytes win, then GitHub's, then this run's, on both sides.

    This run's bundle is withheld: the run rebuilt ``_PYPI_ONLY`` and
    ``_GITHUB_ONLY``, so its attestation describes bytes the release does not
    ship. Attaching it would claim provenance for a different build.
    """
    _draft_and_publish_pypi(fake)
    _publish_release(fake, verify=False)

    expected = {
        _PYPI_ONLY: b"pypi",
        _GITHUB_ONLY: b"github",
        _NEITHER: _local(_NEITHER),
        _BOTH: b"both",
    }
    assert _holdings(fake.pypi) == expected, "Release contract failed"
    assert _holdings(fake.github) == {**expected, _BUNDLE: b"original bundle"}, (
        "Release contract failed"
    )


def test_each_destination_is_sent_only_what_it_lacks(fake: FakeRelease) -> None:
    """GitHub is sent the PyPI-only and new names, nothing else."""
    _draft_and_publish_pypi(fake)
    _publish_release(fake, verify=False)

    uploads = [call for call in fake.calls("gh") if call[:2] == ["release", "upload"]]
    assert len(uploads) == 1, uploads
    sent = sorted(PurePath(path).name for path in uploads[0][3:])
    assert sent == sorted((_PYPI_ONLY, _NEITHER)), "Release contract failed"
    assert not any("--clobber" in call for call in fake.calls("gh")), (
        "Release contract failed"
    )


def test_the_bundle_is_attached_when_every_artefact_is_this_runs_build(
    fake: FakeRelease,
) -> None:
    """A first release ships the attested bytes, so its bundle is truthful."""
    (fake.github / _BUNDLE).unlink()
    for name in _ARTEFACTS:
        (fake.pypi / name).unlink(missing_ok=True)
        (fake.github / name).unlink(missing_ok=True)

    _draft_and_publish_pypi(fake)
    _publish_release(fake)

    assert (fake.github / _BUNDLE).read_bytes() == b"bundle", (
        "the bundle attests exactly the bytes both destinations now hold"
    )


def test_the_bundle_is_withheld_when_the_published_bytes_are_not_this_build(
    fake: FakeRelease,
) -> None:
    """An attestation must never describe bytes the release does not ship.

    A re-run rebuilds every artefact, and PyPI's immutable files stay
    canonical. The run's bundle attests the rebuild, so attaching it would put
    a provenance claim on the release that its own assets contradict. The
    attestation still reaches the repository's attestation store.
    """
    (fake.github / _BUNDLE).unlink()
    shutil.copyfile(fake.github / _GITHUB_ONLY, fake.pypi / _GITHUB_ONLY)
    _draft_and_publish_pypi(fake)
    cwd, env = _job_directory(fake, "publish-release")
    for name in _PUBLISH_STEPS[:5]:
        _step("publish-release", name, cwd, env)

    assert list((cwd / "github-upload").iterdir()), "artefacts are staged"
    assert not (cwd / "github-upload" / _BUNDLE).exists(), (
        "the run's bundle must not ride along with bytes it did not build"
    )

    # The staged PyPI bytes differ from this run's build, so they need the
    # original attestation, which this release does not hold.
    refused = _run_step("publish-release", _PROVENANCE_STEP, cwd, env)
    assert refused.returncode != 0, "unattested foreign bytes must be refused"
    assert _BUNDLE not in _holdings(fake.github), "Release contract failed"
    assert not any(call[:2] == ["release", "upload"] for call in fake.calls("gh")), (
        "no asset may reach the release before its provenance is verified"
    )


def test_interrupted_release_with_rebuilt_bytes_remains_draft(
    fake: FakeRelease,
) -> None:
    """Do not upload when the original attestation is unavailable."""
    (fake.github / _BUNDLE).unlink()
    for name in _ARTEFACTS:
        (fake.pypi / name).write_bytes(f"original {name}".encode())
        (fake.github / name).unlink(missing_ok=True)
    _draft_and_publish_pypi(fake)
    cwd, env = _job_directory(fake, "publish-release")
    for name in _PUBLISH_STEPS[:5]:
        _step("publish-release", name, cwd, env)

    completed = _run_step("publish-release", _PROVENANCE_STEP, cwd, env)

    assert completed.returncode != 0, "missing provenance must refuse the upload"
    assert "provenance" in completed.stderr.lower(), "explain the recovery failure"
    assert not any(call[:2] == ["release", "upload"] for call in fake.calls("gh")), (
        "the release must receive no unattested asset"
    )
    assert not any(call[:2] == ["release", "edit"] for call in fake.calls("gh")), (
        "the release must remain a draft"
    )


@pytest.mark.parametrize(
    ("variable", "value"),
    [
        ("FAKE_ATTESTATION_EXIT", "1"),
        ("FAKE_ATTESTATION_RECORD_DIGEST", "f" * 64),
        ("FAKE_ATTESTATION_RECORD_NAME", "other.whl"),
        ("FAKE_ATTESTATION_RECORD_RAW", "not JSON"),
    ],
    ids=["rejected-signature", "wrong-digest", "wrong-name", "malformed-record"],
)
def test_a_mismatched_attestation_blocks_the_upload(
    fake: FakeRelease, variable: str, value: str
) -> None:
    """A signature, subject, or record that disagrees stops the upload."""
    _draft_and_publish_pypi(fake)
    cwd, env = _job_directory(fake, "publish-release")
    for name in _PUBLISH_STEPS[:5]:
        _step("publish-release", name, cwd, env)

    completed = _run_step(
        "publish-release", _PROVENANCE_STEP, cwd, {**env, variable: value}
    )

    assert completed.returncode != 0, f"{variable}={value} must refuse the upload"
    assert not any(call[:2] == ["release", "upload"] for call in fake.calls("gh")), (
        "a failing provenance check must run before the upload"
    )
    assert _PYPI_ONLY not in _holdings(fake.github), "do not upload foreign bytes"


def test_the_workflow_declares_provenance_before_the_upload() -> None:
    """The declared order keeps verification ahead of the upload step."""
    declared = _declared_publish_steps()
    assert declared.index(_PROVENANCE_STEP) < declared.index(_UPLOAD_STEP), (
        "publish-release must verify staged provenance before the upload"
    )


def test_staged_pypi_bytes_are_verified_before_upload(fake: FakeRelease) -> None:
    """The original attestation is checked before the upload command runs."""
    _draft_and_publish_pypi(fake)
    cwd, env = _job_directory(fake, "publish-release")
    for name in _PUBLISH_STEPS:
        _step("publish-release", name, cwd, env)
    _step("publish-release", _UPLOAD_STEP, cwd, env)

    calls = fake.calls("gh")
    verified = [
        index
        for index, call in enumerate(calls)
        if call[:2] == ["attestation", "verify"]
        and call[2] == f"github-upload/{_PYPI_ONLY}"
    ]
    uploaded = [
        index for index, call in enumerate(calls) if call[:2] == ["release", "upload"]
    ]
    assert len(verified) == 1, "verify the one foreign staged file exactly once"
    assert uploaded, "the verified asset must be uploaded"
    assert verified[0] < uploaded[0], (
        "provenance must be verified before the asset is uploaded"
    )
    call = calls[verified[0]]
    assert call[call.index("--repo") + 1] == "leynos/falcon-pachinko", (
        "scope provenance to this repository"
    )
    assert call[call.index("--bundle") + 1] == f"staged-provenance/{_BUNDLE}", (
        "verify against the release's original attestation"
    )
    assert call[call.index("--cert-identity") + 1] == (
        "https://github.com/leynos/falcon-pachinko/"
        f".github/workflows/release.yml@refs/tags/{_TAG}"
    ), "require the tag's release workflow certificate"
    assert call[call.index("--source-ref") + 1] == f"refs/tags/{_TAG}", (
        "bind provenance to the tag"
    )
    assert call[call.index("--source-digest") + 1] == "a" * 40, (
        "bind provenance to the tagged commit"
    )
    assert (fake.github / _PYPI_ONLY).read_bytes() == b"pypi", (
        "the verified canonical bytes are uploaded"
    )


def _prepare_completed_release_rerun(
    fake: FakeRelease,
) -> tuple[dict[str, bytes], dict[str, bytes]]:
    """Complete one release, then reset job workspaces for a differing rebuild."""
    for name in _ARTEFACTS:
        (fake.pypi / name).write_bytes(_local(name))
        (fake.github / name).write_bytes(_local(name))
    _draft_and_publish_pypi(fake)
    _publish_release(fake)
    for destination in (fake.pypi, fake.github):
        for name in _ARTEFACTS:
            (destination / name).write_bytes(f"original {name}".encode())
    for job in ("draft-release", "publish-pypi", "publish-release"):
        shutil.rmtree(fake.root / job)
    # Forget the first run's calls: the assertions below are about the second.
    (fake.root / "calls.jsonl").unlink()

    return _holdings(fake.pypi), _holdings(fake.github)


def test_a_rerun_after_success_uploads_nothing(fake: FakeRelease) -> None:
    """A second complete run finds every name on both sides and changes nothing."""
    before = _prepare_completed_release_rerun(fake)
    # The first run published the release, so the second one starts from a
    # public release; its own draft check is what keeps the bundle off it.
    _draft_and_publish_pypi(fake)
    cwd, env = _job_directory(fake, "publish-release")
    env.update(FAKE_RELEASE_DRAFT="false")
    for name in _PUBLISH_STEPS:
        _step("publish-release", name, cwd, env)
    _step("publish-release", _UPLOAD_STEP, cwd, env)
    _step("publish-release", "Re-fetch the PyPI index", cwd, env)
    _step("publish-release", "Check both destinations hold the same bytes", cwd, env)
    checks = [
        call
        for call in fake.calls("gh")
        if call[:2] == ["attestation", "verify"]
        and call[2].startswith("provenance-check/")
    ]
    assert len(checks) == len(_ARTEFACTS), "verify provenance for every canonical file"
    for call in checks:
        assert call[call.index("--repo") + 1] == "leynos/falcon-pachinko", (
            "scope provenance to this repository"
        )
        assert call[call.index("--source-digest") + 1] == "a" * 40, (
            "bind provenance to the tagged commit"
        )
        assert call[call.index("--cert-identity") + 1] == (
            "https://github.com/leynos/falcon-pachinko/"
            f".github/workflows/release.yml@refs/tags/{_TAG}"
        ), "require the tag's release workflow certificate"

    assert (_holdings(fake.pypi), _holdings(fake.github)) == before, (
        "Release contract failed"
    )
    assert outputs(fake.root / "publish-pypi" / "output")["remaining"] == "false", (
        "Release contract failed"
    )
    assert outputs(cwd / "output")["pending"] == "false", "Release contract failed"
    uploads = [call for call in fake.calls("gh") if call[:2] == ["release", "upload"]]
    assert uploads == [], "a complete re-run uploads nothing, bundle included"


@pytest.mark.parametrize("failure", ["signature", "subject", "download"])
def test_existing_bundle_must_verify_against_canonical_bytes(
    fake: FakeRelease, failure: str
) -> None:
    """A pre-existing bundle is no substitute for successful verification."""
    _draft_and_publish_pypi(fake)
    cwd = _publish_release(fake, verify=False)
    env = fake.env(GITHUB_REF_NAME=_TAG)
    match failure:
        case "signature":
            env["FAKE_ATTESTATION_EXIT"] = "1"
        case "subject":
            env["FAKE_ATTESTATION_SUBJECTS"] = "{}"
        case _:
            env["FAKE_GITHUB_DOWNLOAD_TAMPER"] = "true"
    result = run_bash(
        step_script("publish-release", "Check both destinations hold the same bytes"),
        cwd,
        env,
    )
    assert result.returncode != 0, "invalid existing provenance must stop publication"
    assert not any(call[:2] == ["release", "edit"] for call in fake.calls("gh")), (
        "verification failure must leave the draft unpublished"
    )


def test_the_check_fails_when_the_destinations_disagree(fake: FakeRelease) -> None:
    """Differing bytes under one name stop the release before it is visible."""
    (fake.github / _BOTH).write_bytes(b"clobbered by an earlier workflow")
    _draft_and_publish_pypi(fake)
    cwd = _publish_release(fake, verify=False)

    completed = run_bash(
        step_script("publish-release", "Check both destinations hold the same bytes"),
        cwd,
        fake.env(GITHUB_REF_NAME=_TAG, GITHUB_OUTPUT=str(cwd / "output")),
    )

    assert completed.returncode != 0, "a digest mismatch must fail the release"
    assert f"{_BOTH} differs" in completed.stderr, "Release contract failed"
    assert (fake.github / _BOTH).read_bytes() == b"clobbered by an earlier workflow", (
        "Release contract failed"
    )


def test_bytes_that_do_not_match_the_index_are_never_uploaded(
    fake: FakeRelease,
) -> None:
    """A PyPI download whose digest differs from the index stops the upload."""
    _draft_and_publish_pypi(fake)
    cwd, env = _job_directory(fake, "publish-release")
    for name in _PUBLISH_STEPS[:3]:
        _step("publish-release", name, cwd, env)
    (fake.pypi / _PYPI_ONLY).write_bytes(b"tampered in transit")
    _step("publish-release", _PUBLISH_STEPS[3], cwd, env)

    completed = run_bash(step_script("publish-release", _PUBLISH_STEPS[4]), cwd, env)

    assert completed.returncode != 0, "a download must match PyPI's digest"
    assert _PYPI_ONLY in completed.stderr, "Release contract failed"
    assert _PYPI_ONLY not in _holdings(fake.github), "Release contract failed"


def test_initial_index_waits_for_pypi_before_staging(fake: FakeRelease) -> None:
    """A stale first index must not stage rebuilt bytes as canonical."""
    _draft_and_publish_pypi(fake)
    cwd, env = _job_directory(fake, "publish-release")
    env.update(
        FAKE_CURL_STALE_AFTER="1",
        FAKE_CURL_STALE_CALLS="1",
        FAKE_CURL_STALE_NAMES=_PYPI_ONLY,
    )
    _step("publish-release", _DRAFT_STEP, cwd, env)
    before = len(fake.calls("curl"))

    _step("publish-release", "Fetch the PyPI index", cwd, env)
    assert len(fake.calls("curl")) - before == 2, "retry the stale first listing"
    _step("publish-release", "List the release assets", cwd, env)
    _step("publish-release", "Stage the assets the release lacks", cwd, env)
    _step("publish-release", "Check the fetched PyPI bytes", cwd, env)

    assert (cwd / "github-upload" / _PYPI_ONLY).read_bytes() == b"pypi", (
        "stage PyPI's canonical bytes rather than the different rebuilt bytes"
    )


def test_initial_index_stays_bounded_when_cache_never_catches_up(
    fake: FakeRelease,
) -> None:
    """Exhausting index retries stops the job before release assets are staged."""
    _draft_and_publish_pypi(fake)
    cwd, env = _job_directory(fake, "publish-release")
    env.update(
        FAKE_CURL_STALE_AFTER="1",
        FAKE_CURL_STALE_CALLS="99",
        FAKE_CURL_STALE_NAMES=_PYPI_ONLY,
    )
    _step("publish-release", _DRAFT_STEP, cwd, env)
    before = len(fake.calls("curl"))

    completed = _run_step("publish-release", "Fetch the PyPI index", cwd, env)

    assert completed.returncode != 0, "a stale initial index must stop the job"
    assert len(fake.calls("curl")) - before == 6, "index retries must be bounded"
    assert not (cwd / "github-upload").exists(), "do not stage with an incomplete index"
    assert _PYPI_ONLY not in _holdings(fake.github), "do not publish rebuilt bytes"


def test_the_re_fetch_polls_past_a_cached_index(fake: FakeRelease) -> None:
    """A CDN cache that still predates the upload must not fail the release.

    PyPI serves its Simple index through a cache, so the first response after
    ``publish-pypi`` uploads a file can omit that file even though it has been
    published. The re-fetch therefore keeps asking, for a bounded number of
    attempts, until every name this run staged is listed; otherwise a
    successful release would stay a draft until the cache expired.
    """
    for name in _ARTEFACTS:
        for destination in (fake.pypi, fake.github):
            if (destination / name).exists():
                (destination / name).write_bytes(_local(name))
    _draft_and_publish_pypi(fake)
    cwd, env = _job_directory(fake, "publish-release")
    for name in _PUBLISH_STEPS:
        _step("publish-release", name, cwd, env)
    _step("publish-release", _UPLOAD_STEP, cwd, env)
    just_published = ",".join((_PYPI_ONLY, _NEITHER))
    # Index readings so far: one in `publish-pypi`, one at the start of this
    # job. The next response is the stale cache, the one after it is current.
    env = {
        **env,
        "FAKE_CURL_STALE_AFTER": "2",
        "FAKE_CURL_STALE_CALLS": "1",
        "FAKE_CURL_STALE_NAMES": just_published,
    }
    before = len(fake.calls("curl"))

    refetch = _run_step("publish-release", "Re-fetch the PyPI index", cwd, env)
    assert refetch.returncode == 0, refetch.stderr
    _step("publish-release", "Check both destinations hold the same bytes", cwd, env)

    listed = json.loads((cwd / "pypi-index.json").read_text(encoding="utf-8"))
    assert {entry["filename"] for entry in listed["files"]} == set(_ARTEFACTS), (
        "the re-fetch must end on a response that shows the upload"
    )
    index_url = "https://pypi.org/simple/falcon-pachinko/"
    indexes = [call for call in fake.calls("curl")[before:] if call[-1] == index_url]
    assert len(indexes) == 2, "a stale response, then the one that shows the upload"
    assert "::error" not in refetch.stderr, (
        "a cache that is merely behind must not paint an error annotation"
    )


def test_the_re_fetch_stays_bounded_when_the_index_never_catches_up(
    fake: FakeRelease,
) -> None:
    """A cache that never shows the upload fails the step, not the job forever."""
    _draft_and_publish_pypi(fake)
    cwd, env = _job_directory(fake, "publish-release")
    for name in _PUBLISH_STEPS:
        _step("publish-release", name, cwd, env)
    _step("publish-release", _UPLOAD_STEP, cwd, env)
    env = {
        **env,
        "FAKE_CURL_STALE_AFTER": "1",
        "FAKE_CURL_STALE_CALLS": "99",
        "FAKE_CURL_STALE_NAMES": ",".join(_ARTEFACTS),
    }
    before = len(fake.calls("curl"))

    completed = _run_step("publish-release", "Re-fetch the PyPI index", cwd, env)

    assert completed.returncode != 0, "a permanently stale index must fail"
    assert "still does not list" in completed.stderr, "Release contract failed"
    assert len(fake.calls("curl")) - before <= 6, "the poll must stay bounded"


def test_the_index_is_read_again_after_the_upload(fake: FakeRelease) -> None:
    """The digest check reads PyPI's state after the upload, not before it.

    PyPI serves the Simple index through a CDN cache, so the copy fetched at
    the start of ``publish-release`` can still omit a file ``publish-pypi``
    has just published. The re-fetch replaces that copy before the check
    compares the two destinations.
    """
    _draft_and_publish_pypi(fake)
    cwd, env = _job_directory(fake, "publish-release")
    stale = json.dumps({"name": "falcon-pachinko", "files": []})
    (cwd / "pypi-index.json").write_text(stale, encoding="utf-8")

    _step("publish-release", "Re-fetch the PyPI index", cwd, env)

    listed = json.loads((cwd / "pypi-index.json").read_text(encoding="utf-8"))
    assert {entry["filename"] for entry in listed["files"]} == set(_ARTEFACTS), (
        "the re-fetch must replace a pre-upload copy of the index"
    )


def test_pypi_downloads_retry_and_are_bounded(fake: FakeRelease) -> None:
    """Every PyPI file download keeps the retry and timeout flags."""
    _draft_and_publish_pypi(fake)
    _publish_release(fake, verify=False)

    downloads = [call for call in fake.calls("curl") if "--fail" in call]
    assert downloads, "the PyPI-only name must be fetched from PyPI"
    for call in downloads:
        joined = " ".join(call)
        for flag in ("--retry 5", "--retry-all-errors", "--connect-timeout 10"):
            assert flag in joined, f"a PyPI download must pass {flag}"


def test_a_pypi_only_name_uploads_when_the_bundle_is_already_attached(
    fake: FakeRelease,
) -> None:
    """A re-run of ``publish-release`` alone still fetches PyPI's missing bytes."""
    for name in _ARTEFACTS:
        (fake.pypi / name).write_bytes(f"published {name}".encode())
        if name != _PYPI_ONLY:
            shutil.copyfile(fake.pypi / name, fake.github / name)
    (fake.github / _BUNDLE).write_bytes(b"bundle")

    cwd = _publish_release(fake, verify=False)

    assert outputs(cwd / "output")["pending"] == "true", "Release contract failed"
    assert (
        fake.github / _PYPI_ONLY
    ).read_bytes() == f"published {_PYPI_ONLY}".encode(), "Release contract failed"


def test_a_complete_rerun_uploads_nothing_even_though_it_staged_the_bundle(
    fake: FakeRelease,
) -> None:
    """A second run reaches a published release and leaves its assets alone.

    The run still builds and attests a bundle, so the staging step always
    offers one; with the release already public, the upload step must decline
    it. This is the acceptance criterion that a repeated tag uploads nothing.
    """
    for name in _ARTEFACTS:
        (fake.pypi / name).write_bytes(f"published {name}".encode())
        shutil.copyfile(fake.pypi / name, fake.github / name)
    (fake.github / _BUNDLE).write_bytes(b"bundle")
    before = _holdings(fake.github)

    cwd, env = _job_directory(fake, "publish-release")
    env.update(FAKE_RELEASE_DRAFT="false")
    for name in _PUBLISH_STEPS:
        _step("publish-release", name, cwd, env)
    assert not list((cwd / "github-upload").iterdir()), (
        "a published release has nothing lacking, the bundle included"
    )
    _step("publish-release", _UPLOAD_STEP, cwd, env)

    assert _holdings(fake.github) == before, "the bundle name must not be added again"
    uploads = [call for call in fake.calls("gh") if call[:2] == ["release", "upload"]]
    assert uploads == [], uploads


def test_the_upload_step_refuses_a_staged_bundle_for_a_published_release(
    fake: FakeRelease,
) -> None:
    """The guard, not only the staging step, keeps a published release unchanged.

    ``publish-release``'s staging step can only offer a bundle when the index
    it read still lacks it, and PyPI's CDN can serve such a stale index. The
    upload step must therefore decline on its own once the release is public.
    """
    cwd, env = _job_directory(fake, "publish-release")
    staged = cwd / "github-upload"
    staged.mkdir()
    (staged / _BUNDLE).write_bytes(b"bundle")
    before = _holdings(fake.github)
    # The draft check is what records the published state the upload reads.
    _step(
        "publish-release",
        "Note whether the release is a draft",
        cwd,
        {**env, "FAKE_RELEASE_DRAFT": "false"},
    )

    _step("publish-release", _UPLOAD_STEP, cwd, env)

    assert _holdings(fake.github) == before, "Release contract failed"
    uploads = [call for call in fake.calls("gh") if call[:2] == ["release", "upload"]]
    assert uploads == [], uploads
