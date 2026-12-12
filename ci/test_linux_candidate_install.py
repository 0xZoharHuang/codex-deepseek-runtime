"""Linux candidate provenance and retained TAR verification without a GitHub token."""
from __future__ import annotations

import json
from pathlib import Path
import sys
import tomllib
import zipfile

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from ci import qualify_installed_release as gate
from ci.retain_native_build import retain
from ci.reuse_native import REPOSITORY
from package_native import manifest_from_existing_archive, expected_native_recipe

HEAD = "a" * 40


def producer():
    repo = {"full_name": REPOSITORY, "id": 1427487253}
    run = {"id": 43, "head_sha": HEAD, "path": gate.NATIVE_WORKFLOW, "event": "workflow_dispatch",
           "workflow_id": 393598628,
           "run_attempt": 2, "status": "in_progress", "conclusion": None,
           "repository": repo, "head_repository": dict(repo)}
    job = {"id": 9, "name": "linux-x64", "run_id": 43, "head_sha": HEAD, "run_attempt": 2,
           "status": "completed", "conclusion": "failure", "steps": [
               {"name": name, "status": "completed", "conclusion": "success"}
               for name in gate.LINUX_PRODUCER_STEPS]}
    job["steps"].append({"name": "Check adapter and platform regressions",
                         "status": "completed", "conclusion": "failure"})
    artifact = {"id": 88, "name": f"cds-linux-x64-{HEAD}-2", "expired": False,
                "size_in_bytes": 1520, "digest": "sha256:" + "b" * 64, "workflow_run": {
                    "id": 43, "head_sha": HEAD, "repository_id": repo["id"], "head_repository_id": repo["id"]}}
    return run, job, artifact


def test_original_failures_stay_attached_to_the_exact_completed_linux_job():
    run, job, artifact = producer()
    origin = gate.linux_producer(run, [job], [artifact], 43, HEAD)
    assert origin["producer_job_conclusion"] == "failure"
    assert origin["producer_steps"]["Check adapter and platform regressions"] == "failure"
    assert origin["artifact_id"] == 88
    with pytest.raises(ValueError):
        gate.linux_producer(run, [job], [artifact, artifact], 43, HEAD)


@pytest.mark.parametrize("field", [
    "wrong_workflow", "workflow_id", "fork", "wrong_head", "wrong_run", "unqualified", "attempt",
    "not_completed", "expired", "foreign_origin", "changed_name", "unsigned_zip",
])
def test_undeclared_producer_does_not_reach_download(field):
    run, job, artifact = producer()
    if field == "wrong_workflow":
        run["path"] = ".github/workflows/installed-release-qualification.yml"
    elif field == "workflow_id":
        run["workflow_id"] += 1
    elif field == "fork":
        run["head_repository"]["id"] += 1
    elif field == "wrong_head":
        run["head_sha"] = "f" * 40
    elif field == "wrong_run":
        run["id"] += 1
    elif field == "unqualified":
        job["steps"][0]["conclusion"] = "failure"
    elif field == "attempt":
        job["run_attempt"] -= 1
    elif field == "not_completed":
        job["status"] = "in_progress"
    elif field == "expired":
        artifact["expired"] = True
    elif field == "foreign_origin":
        artifact["workflow_run"]["repository_id"] += 1
    elif field == "changed_name":
        artifact["name"] = f"cds-linux-x64-{HEAD}-1"
    elif field == "unsigned_zip":
        artifact["digest"] = ""
    with pytest.raises(ValueError):
        gate.linux_producer(run, [job], [artifact], 43, HEAD)


def retained_fixture(root):
    package, evidence = root / "package", root / "evidence"
    package.mkdir(mode=0o755)
    package.chmod(0o755)
    recipe, toolchain = expected_native_recipe(gate.LINUX_TARGET)
    metadata = {"distribution": "codex-deepseek-runtime", "target": gate.LINUX_TARGET,
                "variant": "codex", "resourcesDir": "codex-resources", "pathDir": "codex-path",
                "version": "fixture", "upstreamCommit": "upstream", "patchSha256": "patch", "recipeId": recipe}
    (package / "codex-package.json").write_text(json.dumps(metadata))
    (package / "codex-package.json").chmod(0o644)
    for name in ("bin/codex", "bin/codex-code-mode-host", "bin/codex-http-transport",
                 "codex-path/rg", "codex-resources/bwrap"):
        path = package / name
        path.parent.mkdir(exist_ok=True)
        path.parent.chmod(0o755)
        path.write_bytes(name.encode())
        path.chmod(0o755)
    files = {p.relative_to(package).as_posix(): gate.sha(p) for p in package.rglob("*") if p.is_file()}
    receipt = {"profile": "release", "upstream_commit": "upstream", "patch_sha256": "patch",
               "native_recipe_id": recipe, "build_toolchain_pin": toolchain, "files": files}
    (package / "build-receipt.json").write_text(json.dumps(receipt))
    (package / "build-receipt.json").chmod(0o644)
    retain(package, root / "work", evidence)
    version = tomllib.loads((ROOT / "pyproject.toml").read_text())["project"]["version"]
    filename = f"codex-deepseek-native-{version}-{gate.LINUX_TARGET}.tar.gz"
    archive = (evidence / "native-package.tar.gz").rename(evidence / filename)
    url = f"https://github.com/{REPOSITORY}/releases/download/v{version}/{filename}"
    manifest = manifest_from_existing_archive(archive, root / "reviewed.json", url,
                                              expected_target=gate.LINUX_TARGET,
                                              archive_sha256=gate.sha(archive), archive_size=archive.stat().st_size)
    return archive, manifest


@pytest.mark.parametrize("problem", [None, "tar", "zip", "inventory", "recipe", "head"])
def test_retained_bytes_are_identical_and_the_checked_in_inventory_is_authoritative(tmp_path, problem):
    archive, manifest = retained_fixture(tmp_path.resolve())
    recipe = ROOT / "native/runtime-overlays.json"
    bundle = tmp_path / "artifact.zip"
    with zipfile.ZipFile(bundle, "x") as z:
        z.writestr("native-package.tar.gz", b"modified" if problem == "tar" else archive.read_bytes())
        z.writestr("source-commit.txt", ("f" * 40 if problem == "head" else HEAD) + "\n")
        z.writestr("runtime-overlays.json", b"{}" if problem == "recipe" else recipe.read_bytes())
    origin = {"producer_commit": HEAD, "zip_bytes": bundle.stat().st_size,
              "zip_sha256": "0" * 64 if problem == "zip" else gate.sha(bundle)}
    if problem == "inventory":
        manifest["files"].pop("codex-resources/bwrap")
    if problem:
        with pytest.raises(ValueError):
            gate.linux_archive(tmp_path, origin, manifest, recipe)
    else:
        verified = gate.linux_archive(tmp_path, origin, manifest, recipe)
        assert verified.read_bytes() == archive.read_bytes()
        assert json.loads((tmp_path / "verified-manifest.json").read_bytes()) == manifest
