"""Offline provenance and rollback controls for the Windows pre-release installer."""
from hashlib import sha256
import json
import sys
import zipfile

import pytest

from ci import qualify_installed_release as installed
from ci import windows_candidate_archive as candidate


COMMIT = "1" * 40


def workflow():
    repo = {"full_name": candidate.REPO, "id": candidate.REPOSITORY_ID}
    run = {"id": 12, "head_sha": COMMIT, "path": candidate.WORKFLOW, "event": "workflow_dispatch",
           "workflow_id": 393598628, "repository": repo, "head_repository": dict(repo),
           "status": "in_progress", "conclusion": None, "run_attempt": 2}
    step = {"name": "Build the pinned Windows runtime on a disposable host", "status": "completed",
            "conclusion": "success"}
    job = {"id": 20, "name": "windows-native", "run_id": 12, "run_attempt": 2, "head_sha": COMMIT,
           "status": "completed", "conclusion": "success", "steps": [step]}
    artifact = {"id": 25, "name": f"cds-windows-x64-{COMMIT}-2", "size_in_bytes": 123,
                "expired": False, "digest": "sha256:" + "7" * 64,
                "workflow_run": {"id": 12, "head_sha": COMMIT, "repository_id": repo["id"],
                                 "head_repository_id": repo["id"]}}
    return run, job, artifact


def test_successful_windows_job_is_bound_to_its_attempt_while_linux_is_building():
    run, job, artifact = workflow()
    result = candidate.validate_producer(run, [job], [artifact], 12, COMMIT)
    assert result["job_conclusion"] == "success" and result["run_conclusion"] is None
    assert result["attempt"] == 2 and result["artifact_id"] == 25
    assert result["artifact_sha256"] == "7" * 64


@pytest.mark.parametrize("drift", [
    "repo", "commit", "path", "wrong_job", "attempt", "failure", "build_skipped",
    "expired", "fork", "old_artifact", "missing_digest", "duplicate",
])
def test_windows_candidate_rejects_incompatible_producers(drift):
    run, job, artifact = workflow()
    artifacts = [artifact]
    if drift == "repo":
        run["repository"]["id"] += 1
    elif drift == "commit":
        run["head_sha"] = "0" * 40
    elif drift == "path":
        run["path"] = ".github/workflows/other.yml"
    elif drift == "wrong_job":
        job["name"] = "linux-x64"
    elif drift == "attempt":
        job["run_attempt"] = 1
    elif drift == "failure":
        job["conclusion"] = "failure"
    elif drift == "build_skipped":
        job["steps"][0]["conclusion"] = "skipped"
    elif drift == "expired":
        artifact["expired"] = True
    elif drift == "fork":
        artifact["workflow_run"]["head_repository_id"] += 1
    elif drift == "old_artifact":
        artifact["name"] = f"cds-windows-x64-{COMMIT}-1"
    elif drift == "missing_digest":
        del artifact["digest"]
    else:
        artifacts.append(artifact)
    with pytest.raises(ValueError):
        candidate.validate_producer(run, [job], artifacts, 12, COMMIT)


@pytest.mark.parametrize("fault", ["ok", "zip_size", "zip_digest", "manifest", "tar", "extra", "missing"])
def test_zip_must_match_both_independent_pins(tmp_path, fault):
    archive = b"fixture bytes"
    digest = sha256(archive).hexdigest()
    manifest = tmp_path / candidate.MANIFEST
    manifest.write_bytes(json.dumps({"archive": {"filename": "test.tar.gz", "sha256": digest},
                                     "target": "x86_64-pc-windows-msvc", "status": "ready"}).encode())
    package = tmp_path / "producer.zip"
    target = tmp_path / "archive.tar.gz"
    with zipfile.ZipFile(package, "w") as bundle:
        if fault != "missing":
            bundle.writestr(candidate.MANIFEST, manifest.read_bytes() + (b" " if fault == "manifest" else b""))
        bundle.writestr("test.tar.gz", b"changed" if fault == "tar" else archive)
        bundle.writestr("build.log", b"do not extract")
        if fault == "extra":
            bundle.writestr("../other", b"extra")
    proof = {"zip_size": package.stat().st_size, "artifact_sha256": candidate.sha(package)}
    if fault == "zip_size":
        proof["zip_size"] += 1
    if fault == "zip_digest":
        proof["artifact_sha256"] = "0" * 64
    args = (package, target, proof, manifest, candidate.sha(manifest), digest)
    if fault == "ok":
        candidate.extract_verified(*args)
        assert target.read_bytes() == archive and not (tmp_path / "build.log").exists()
    else:
        with pytest.raises(ValueError):
            candidate.extract_verified(*args)


def test_windows_artifact_is_an_explicit_branch_gate_and_cannot_relax_public_install(monkeypatch):
    from types import SimpleNamespace
    import urllib.request

    monkeypatch.setattr(installed, "sys", SimpleNamespace(platform="win32"))
    monkeypatch.setattr(urllib.request, "getproxies", lambda: {})
    for name, value in {
        "RUNNER_ENVIRONMENT": "github-hosted", "GITHUB_REPOSITORY": candidate.REPO,
        "GITHUB_REF": "refs/heads/codex/fixture", "GITHUB_SHA": COMMIT, "RELEASE_COMMIT": COMMIT,
        "RELEASE_CANDIDATE_BRANCH": "codex/fixture", "RELEASE_NATIVE_RUN_ID": "12",
        "RELEASE_TAG": "v0.8.0", "RELEASE_ARCHIVE_TAG": "", "RELEASE_SOURCE_ID": "d" * 20,
        "RELEASE_MANIFEST_SHA256": "d" * 64, "RELEASE_ARCHIVE_SHA256": "e" * 64,
    }.items():
        monkeypatch.setenv(name, value)
    installed.check_direct_windows_runner(artifact=True)
    with pytest.raises(ValueError, match="trusted main"):
        installed.check_direct_windows_runner()
    monkeypatch.setenv("GITHUB_SHA", "0" * 40)
    with pytest.raises(ValueError, match="exact reviewed"):
        installed.check_direct_windows_runner(artifact=True)
    monkeypatch.setenv("GITHUB_REF", "refs/heads/main")
    installed.check_direct_windows_runner()
