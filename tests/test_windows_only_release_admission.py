"""Keep Windows-only release history distinct from the shared direct-platform build."""
import hashlib
import importlib.util
import json
import sys
import tomllib
from pathlib import Path

import pytest

import build_native as build

ROOT = Path(__file__).resolve().parents[1]
ARCHIVED_RECIPE = ROOT / "native/runtime-overlays-pre-direct-platform-p42.json"
PREVIOUS_RELEASE = ROOT / "native/rollback/0.7.22"
TARGETS = [
    ("Linux", "x86_64", "runtime-x86_64-unknown-linux-gnu.json"),
    ("Darwin", "arm64", "runtime.json"),
    ("Windows", "AMD64", "runtime-x86_64-pc-windows-msvc.json"),
]


def historical_identity(target):
    return build.native_recipe_identity(target, json.loads(ARCHIVED_RECIPE.read_bytes()))


@pytest.mark.parametrize("system,machine,filename", [
    ("Linux", "x86_64", "runtime-x86_64-unknown-linux-gnu.json"),
    ("Darwin", "arm64", "runtime.json"),
])
@pytest.mark.parametrize("entry", ["main", "install"])
def test_unix_candidate_stops_before_any_install_write_or_download(tmp_path, monkeypatch, system, machine, filename, entry):
    spec = importlib.util.spec_from_file_location("unix_candidate_install", ROOT / "install.py")
    installer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(installer)
    monkeypatch.setattr(installer.platform, "system", lambda: system)
    monkeypatch.setattr(installer.platform, "machine", lambda: machine)
    # Reproduce the original pending status check with the qualified Unix
    # recipe of the time. The current recipe rejects these files even earlier.
    monkeypatch.setattr(installer, "expected_native_recipe", historical_identity)
    root = tmp_path / "untouched-installation"
    historical = ROOT / "native/rollback/0.6.14" / filename
    monkeypatch.setattr(sys, "argv", ["install.py", "--root", str(root), "--native-manifest", str(historical)])
    writes = []
    def unexpected(*args, **kwargs):
        writes.append((args, kwargs))
        raise AssertionError("Unqualified Unix source must fail before writes or downloads")
    for name in ("native_storage", "private_directory", "native_package", "source_identity", "activate_windows"):
        monkeypatch.setattr(installer, name, unexpected)
    monkeypatch.setattr(installer.urllib.request, "urlopen", unexpected)
    monkeypatch.setattr(installer.subprocess, "run", unexpected)
    with pytest.raises(SystemExit, match="^The native release manifest is not ready; finish and verify the release build first$"):
        installer.main() if entry == "main" else installer.install(root, native_manifest_path=historical)
    assert not writes and not root.exists()
    manifest = json.loads(historical.read_bytes())
    previous = json.loads((ROOT / "native/rollback/0.6.13" / filename).read_bytes())
    assert manifest["status"] == "pending" and manifest["distribution_version"] == "0.6.14"
    assert previous["status"] == "ready" and previous["distribution_version"] == "0.6.13"
    for field in ("archive", "files", "native_recipe_id", "patch_sha256"):
        assert manifest[field] == previous[field]
    assert manifest["qualification"]["source_tag"] == "v0.6.13"


@pytest.mark.parametrize("filename", [row[2] for row in TARGETS[:2]])
def test_0722_unix_release_kept_the_entire_p35_component(filename):
    previous = json.loads((ROOT / "native/rollback/0.6.13" / filename).read_bytes())
    selected = json.loads((PREVIOUS_RELEASE / filename).read_bytes())
    assert previous["status"] == "ready" and previous["distribution_version"] == "0.6.13"
    assert selected == dict(previous, distribution_version="0.7.22")
    assert selected["native_recipe_id"] == historical_identity(selected["target"])


def test_0722_windows_release_kept_the_entire_p42_component():
    selected = json.loads((PREVIOUS_RELEASE / "runtime-x86_64-pc-windows-msvc.json").read_bytes())
    assert selected["status"] == "ready" and selected["distribution_version"] == "0.7.22"
    assert selected["archive"]["url"].endswith("/" + selected["archive"]["filename"])
    # Compare with the complete P42 producer manifest, excluding only release metadata
    # and the URL/name of the same SHA-256 archive.
    component = {key: value for key, value in selected.items() if key != "distribution_version"}
    component["archive"] = {"sha256": selected["archive"]["sha256"]}
    canonical = json.dumps(component, sort_keys=True, separators=(",", ":")).encode()
    assert hashlib.sha256(canonical).hexdigest() == "cecb04a5081943ba8bd40b51fef46ddc653b298cd62eba5804ddc1cc86861bcf"
    assert selected["native_recipe_id"] == historical_identity(selected["target"])
    rollback = json.loads((ROOT / "native/rollback/0.6.14/runtime-x86_64-pc-windows-msvc.json").read_bytes())
    assert rollback["status"] == "ready" and rollback["distribution_version"] == "0.6.14"
    assert rollback["archive"]["sha256"] == "5672435dbc8673ff18213cb61fd4e3e7d0f52208c2aa364ea7c0cfb67e529328"


@pytest.mark.parametrize("system,machine,filename", TARGETS)
def test_rebuilt_source_rejects_previous_packages_and_only_admits_fresh_matching_manifests(monkeypatch, system, machine, filename):
    spec = importlib.util.spec_from_file_location("direct_candidate_install", ROOT / "install.py")
    installer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(installer)
    monkeypatch.setattr(installer.platform, "system", lambda: system)
    monkeypatch.setattr(installer.platform, "machine", lambda: machine)
    old_path = ROOT / "native/rollback/0.8.3" / filename
    with pytest.raises(SystemExit, match="not qualified for this source/toolchain/patch combination"):
        installer.runtime_manifest(old_path)
    current = ROOT / "native" / filename
    if current.read_bytes() == old_path.read_bytes():
        # Source-only builds run this suite before the new archives exist.
        # Such a checkout must refuse even the default installation path.
        with pytest.raises(SystemExit, match="not qualified for this source/toolchain/patch combination"):
            installer.runtime_manifest()
        return
    selected = installer.runtime_manifest()
    assert selected == json.loads(current.read_bytes())
    previous = json.loads(old_path.read_bytes())
    version = tomllib.loads((ROOT / "pyproject.toml").read_text(encoding="utf-8"))["project"]["version"]
    assert selected["distribution_version"] == version
    assert selected["status"] == "ready"
    assert selected["native_recipe_id"] == build.native_recipe_identity(selected["target"])
    assert selected["upstream_commit"] == previous["upstream_commit"] == build.COMMIT
    assert selected["upstream_version"] == previous["upstream_version"] == build.VERSION
    assert selected["archive"]["url"].endswith("/" + selected["archive"]["filename"])
    assert selected["archive"]["sha256"] != previous["archive"]["sha256"]
    assert selected["patch_sha256"] != previous["patch_sha256"]
    assert selected["files"].keys() == previous["files"].keys()
    binary = "bin/codex.exe" if system == "Windows" else "bin/codex"
    assert selected["files"][binary] != previous["files"][binary]
    for file in ("build-receipt.json", "codex-package.json"):
        assert selected["files"][file] != previous["files"][file]
