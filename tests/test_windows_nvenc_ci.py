"""Static Windows media package and workflow checks; never load a native library."""

import hashlib

import pytest
import yaml

from scripts import verify_client_artifacts as verify


def test_native_dll_and_upstream_notice_are_required_at_exact_paths(tmp_path):
    license_path = tmp_path / "agent_nexus" / "native" / verify.NVENC_LICENSE
    license_path.parent.mkdir(parents=True)
    license_path.write_bytes(b"NVIDIA notice fixture")
    dll = tmp_path / verify.NVENC_DLL
    dll.write_bytes(b"compiled fixture")
    archive_dll = verify.NVENC_NATIVE + verify.NVENC_DLL
    archive_license = verify.NVENC_NATIVE + verify.NVENC_LICENSE
    good = {archive_dll: dll.read_bytes(), archive_license: license_path.read_bytes()}
    checked = verify.verify_windows_nvenc(good, tmp_path, dll)
    assert checked == {
        "sha256": hashlib.sha256(dll.read_bytes()).hexdigest(),
        "archive_path": archive_dll,
        "license": archive_license,
    }
    wrong = [
        {},
        {archive_dll: dll.read_bytes()},
        dict(good, **{archive_dll: b"a different valid-looking DLL"}),
        dict(good, **{archive_license: b"a different notice"}),
        dict(good, **{"stage/" + verify.NVENC_DLL: dll.read_bytes()}),
        dict(good, **{archive_dll.upper(): dll.read_bytes()}),
    ]
    for entries in wrong:
        with pytest.raises(ValueError):
            verify.verify_windows_nvenc(entries, tmp_path, dll)


def test_windows_ci_and_release_compile_and_verify_same_explicit_dll():
    root = verify.ROOT
    for file, job_name in (("ci.yml", "installer-smoke"), ("release.yml", "windows")):
        data = yaml.load((root / ".github" / "workflows" / file).read_text(encoding="utf-8"),
                         Loader=yaml.BaseLoader)
        steps = data["jobs"][job_name]["steps"]
        build_index = next(i for i, s in enumerate(steps) if "prepare_windows_nvenc_ci.ps1" in s.get("run", ""))
        freeze_index = next(i for i, s in enumerate(steps) if "--dxgi-nvenc-dll" in s.get("run", ""))
        verify_index = next(i for i, s in enumerate(steps) if "--expect-dxgi-nvenc" in s.get("run", ""))
        artifact = "build/dxgi-nvenc/out/anx_dxgi_nvenc.dll"
        assert build_index < freeze_index < verify_index
        assert artifact in steps[freeze_index]["run"]
        assert artifact in steps[verify_index]["run"]
        assert "ANX_DESKTOP_GPU_DIRECT" not in str(steps)
        if file == "ci.yml":
            assert steps[build_index]["if"] == steps[verify_index]["if"] == "runner.os == 'Windows'"
            assert data["permissions"] == {"contents": "read"}
            # macOS runner Bash 3.2 treats an empty array as unset with set -u.
            freeze = steps[freeze_index]["run"]
            assert "[@]" not in freeze
            windows, other = freeze.split("\nelse\n")
            assert "--dxgi-nvenc-dll" in windows and "--dxgi-nvenc-dll" not in other
            assert "scripts/freeze.py --out build/frozen" in other
        else:
            assert "--require-signature" in steps[verify_index]["run"]
            assert data["on"]["push"]["tags"] == ["v*"]
