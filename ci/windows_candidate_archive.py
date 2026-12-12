"""Pin one successful Windows workflow job to the reviewed release checkout."""
from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import sys
import zipfile


sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from ci.reuse_qualified_native import validate_artifact
from ci.reuse_native import REPOSITORY as REPO

REPOSITORY_ID = 1427487253
WORKFLOW = ".github/workflows/native-platform-qualification.yml"
MANIFEST = "runtime-x86_64-pc-windows-msvc.json"
MAX_ARCHIVE = 1024**3


def sha(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def api(path, *, target=None):
    cmd = ["gh", "api", "--hostname", "github.com", f"repos/{REPO}/actions/{path}"]
    if target is None:
        return json.loads(subprocess.check_output(cmd, timeout=45, stderr=subprocess.DEVNULL))
    with target.open("xb") as stream:
        subprocess.run(cmd, check=True, timeout=300, stdout=stream, stderr=subprocess.DEVNULL)


def validate_producer(run, jobs, artifacts, run_id, commit):
    if (run["id"] != run_id or run["head_sha"] != commit or run["path"] != WORKFLOW
            or (run["status"], run["conclusion"]) not in {
                ("in_progress", None), ("completed", "success"), ("completed", "failure")}
            or type(run["run_attempt"]) is not int or run["run_attempt"] < 1
            or run["repository"]["id"] != REPOSITORY_ID or run["head_repository"]["id"] != REPOSITORY_ID
            or run["workflow_id"] != 393598628 or run["event"] != "workflow_dispatch"
            or run["repository"]["full_name"] != REPO or run["head_repository"]["full_name"] != REPO):
        raise ValueError("Unexpected native workflow, source or repository")
    attempt = run["run_attempt"]
    # Linux can still be building in the same run. Require the Windows producer's own success.
    windows = [job for job in jobs if job["name"] == "windows-native"]
    if (len(windows) != 1 or windows[0]["run_id"] != run_id or windows[0]["run_attempt"] != attempt
            or windows[0]["head_sha"] != commit or windows[0]["status"] != "completed"
            or windows[0]["conclusion"] != "success"):
        raise ValueError("Expected exactly one successful Windows job on the reviewed attempt")
    build = [s for s in windows[0]["steps"] if s["name"] == "Build the pinned Windows runtime on a disposable host"]
    if len(build) != 1 or build[0]["status"] != "completed" or build[0]["conclusion"] != "success":
        raise ValueError("Windows native build step must succeed")
    name = f"cds-windows-x64-{commit}-{attempt}"
    matches = [a for a in artifacts if a["name"] == name]
    if len(matches) != 1:
        raise ValueError("Expected one Windows artifact from the reviewed attempt")
    item, = matches
    if (type(item["id"]) is not int or item["id"] < 1 or not 0 < item["size_in_bytes"] <= MAX_ARCHIVE
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", item.get("digest") or "")):
        raise ValueError("Invalid Windows artifact ID, size or digest")
    validate_artifact(item, {"run_id": run_id, "producer_commit": commit, "repository_id": REPOSITORY_ID},
                      {"artifact_id": item["id"], "artifact_name": name,
                       "zip_sha256": item["digest"][7:], "zip_bytes": item["size_in_bytes"]})
    return {"workflow": WORKFLOW, "run": run_id, "attempt": attempt, "commit": commit,
            "job": windows[0]["id"], "job_conclusion": windows[0]["conclusion"],
            "run_conclusion": run["conclusion"], "run_status": run["status"],
            "artifact_id": item["id"], "artifact_sha256": item["digest"][7:],
            "zip_size": item["size_in_bytes"]}


def extract_verified(zip_path, destination, proof, manifest_path, manifest_sha, archive_sha):
    if zip_path.stat().st_size != proof["zip_size"] or sha(zip_path) != proof["artifact_sha256"]:
        raise ValueError("Windows artifact digest or size mismatch")
    if sha(manifest_path) != manifest_sha:
        raise ValueError("Candidate manifest digest mismatch")
    manifest = json.loads(manifest_path.read_bytes())
    name = manifest["archive"]["filename"]
    if (manifest.get("status") != "ready" or manifest.get("target") != "x86_64-pc-windows-msvc"
            or not re.fullmatch(r"[a-zA-Z0-9._-]+[.]tar[.]gz", name)
            or manifest["archive"]["sha256"] != archive_sha):
        raise ValueError("Wrong Windows target or archive pin")
    with zipfile.ZipFile(zip_path) as bundle:
        if sorted(bundle.namelist()) != sorted([MANIFEST, name, "build.log"]):
            raise ValueError("Unexpected or duplicate artifact members")
        for member in bundle.infolist():
            if stat.S_IFMT(member.external_attr >> 16) not in (0, stat.S_IFREG) or member.file_size > MAX_ARCHIVE:
                raise ValueError("Invalid artifact member")
        if (bundle.getinfo(MANIFEST).file_size != manifest_path.stat().st_size
                or bundle.read(MANIFEST) != manifest_path.read_bytes()):
            raise ValueError("Producer manifest differs from reviewed source")
        # Never unpack artifact-controlled paths or the producer log.
        with bundle.open(name) as src, destination.open("xb") as out:
            shutil.copyfileobj(src, out)
    if sha(destination) != archive_sha:
        raise ValueError("Candidate native archive digest mismatch")


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    out = args.output.resolve()
    run_id = os.environ["RELEASE_NATIVE_RUN_ID"]
    commit = os.environ["RELEASE_NATIVE_COMMIT"]
    if (sys.platform != "win32" or os.environ["RUNNER_ENVIRONMENT"] != "github-hosted"
            or os.environ["GITHUB_REPOSITORY"] != REPO
            or os.environ["GITHUB_SHA"] != os.environ["RELEASE_COMMIT"]
            or not os.environ["GITHUB_REF"].startswith("refs/heads/codex/")
            or os.environ["GITHUB_REF"] != "refs/heads/" + os.environ["RELEASE_CANDIDATE_BRANCH"]
            or out.parent != Path(os.environ["RUNNER_TEMP"]).resolve()
            or not re.fullmatch(r"[1-9][0-9]*", run_id) or not re.fullmatch(r"[0-9a-f]{40}", commit)):
        raise ValueError("Use the reviewed candidate branch on a disposable hosted Windows runner")
    out.mkdir()
    prefix = "runs/" + run_id
    run = api(prefix)
    jobs = api(f"{prefix}/attempts/{run['run_attempt']}/jobs?per_page=100")
    artifacts = api(prefix + "/artifacts?per_page=100")
    proof = validate_producer(run, jobs["jobs"], artifacts["artifacts"], int(run_id), commit)
    bundle = out / "producer.zip"
    api(f"artifacts/{proof['artifact_id']}/zip", target=bundle)
    extract_verified(bundle, out / "native.tar.gz", proof, Path(__file__).resolve().parents[1] / "native" / MANIFEST,
                     os.environ["RELEASE_MANIFEST_SHA256"], os.environ["RELEASE_ARCHIVE_SHA256"])
    bundle.unlink()
    proof.update(manifest_sha256=os.environ["RELEASE_MANIFEST_SHA256"],
                 archive_sha256=os.environ["RELEASE_ARCHIVE_SHA256"], consumer=os.environ["GITHUB_SHA"])
    (out / "producer.json").write_text(json.dumps(proof, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
