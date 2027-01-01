"""Release regression tests use tiny fixtures and a fake compiler, never services or keys."""
from __future__ import annotations

import base64
import contextlib
import datetime
import importlib.util
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import types
import unittest
from unittest.mock import patch
import zipfile

import pytest


SOURCE = Path(os.environ.get("ANX_BUILD_TEST_ROOT") or os.environ.get("MCPM_BUILD_TEST_ROOT") or Path(__file__).resolve().parents[1])


def load_script(name):
    spec = importlib.util.spec_from_file_location(name, SOURCE / "scripts" / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


release = load_script("build_release")
wheels = load_script("build_wheels")
with patch.dict(sys.modules, {"build_release": release}):
    desktop = load_script("build_desktop")
    ubuntu = load_script("build_ubuntu")


class BuildPipelineTests(unittest.TestCase):
    def setUp(self):
        self.stack = contextlib.ExitStack()
        self.addCleanup(self.stack.close)
        # These fixtures model the Windows build (uv.exe, MZ executables, NSIS) on any host.
        self.stack.enter_context(patch.object(release, "TARGET", "win32"))
        self.stack.enter_context(patch.object(desktop, "MACOS", False))
        temporary = self.stack.enter_context(tempfile.TemporaryDirectory(prefix="anx build tests "))
        self.root = Path(temporary).resolve()
        self.out = self.root / "new output"
        self.key = "fixture-only-not-a-real-key-" + "x" * 40
        for name, content in {
            "pyproject.toml": '[project]\nname = "fixture"\nversion = "0.0.0"\n',
            "uv.lock": "fixture lock\n", "README.md": "fixture source\n",
            "build_hooks.py": "# fixture\n", "bundle_files.py": "# fixture\n",
            "agent_nexus/agent.py": "# current agent\n", "agent_nexus/federation.py": "# current peer\n",
            "agent_nexus/static/index.html": "<html>fixture</html>",
            "agent_nexus/static/icon.png": "fixture icon",
            "mcpm/cli.py": "# compatibility shim\n",
            "desktop/dist/index.html": "<html>startup</html>",
            "packaging/ubuntu/ubuntu_launcher.py": "# current launcher\n", "packaging/ubuntu/remote_windows.py": "# its windows\n",
            "packaging/ubuntu/agent-nexus": "#!/bin/sh\nexit 0\n",
            "packaging/ubuntu/agent-nexus.desktop": "[Desktop Entry]\nName=fixture\n",
            "packaging/ubuntu/agent-nexus.service": "[Unit]\n", "packaging/ubuntu/agent-nexus-session.desktop": "[Desktop Entry]\n",
            "packaging/ubuntu/postinst": "#!/bin/sh\nexit 0\n", "packaging/ubuntu/prerm": "#!/bin/sh\nexit 0\n",
            "config/client.example.json": json.dumps({"cloud": {"enabled": True}, "services": {"device": {}}}),
            "config/server.example.json": "{}",
            "desktop/src-tauri/Cargo.toml": '[package]\nname = "agent-nexus-desktop"\nversion = "0.2.0"\n',
        }.items():
            self.write(name, content.encode())
        for name in release.bundle.BUILTINS:
            self.write("builtins/" + name + "/README.md", b"fixture builtin\n")
        self.uv = self.write("custom tools/custom uv.exe", b"MZfixture-selected-uv")
        self.uv.chmod(0o755)
        self.profile = self.write("secrets/build-enrollment.json", json.dumps({
            "url": "wss://hub.example.test", "agent_prefix": "portable-", "token": self.key,
        }).encode())
        # Private builds pin an endpoint given independently of the profile.
        self.stack.enter_context(patch.dict(os.environ, {"ANX_ENROLLMENT_ENDPOINT": "wss://hub.example.test"}))
        os.environ.pop("MCPM_ENROLLMENT_ENDPOINT", None)
        self.old = self.write("artifacts/agent-nexus.exe", b"MZold-default-executable")
        # scripts/freeze.py's output stands in as a stub tree (the frozen layout, programs that are not real).
        self.frozen = release.stub_frozen(self.root / "build/frozen/stub", windows=True)
        self.stack.enter_context(patch.dict(os.environ, {"ANX_FROZEN": str(self.frozen), "ANX_FORWARDER": "",
                                                         "ANX_P2P_TOOLS": ""}))
        for module in (release, desktop, ubuntu, wheels):
            self.stack.enter_context(patch.object(module, "ROOT", self.root))
        self.protected = []
        config = types.ModuleType("mcpkit.config")
        config.protect = lambda path: self.protected.append(Path(path))
        self.stack.enter_context(patch.dict(sys.modules, {"mcpkit": types.ModuleType("mcpkit"), "mcpkit.config": config}))
        self.output = self.stack.enter_context(contextlib.redirect_stdout(io.StringIO()))

    def write(self, name, data):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        return path

    def zip_files(self, path):
        with zipfile.ZipFile(path) as archive:
            return {name: archive.read(name) for name in archive.namelist()}

    def test_client_uses_executable_and_uv_from_selected_paths(self):
        executable = self.write("new output/agent-nexus.exe", b"MZnew-selected-executable")
        release.build("client", self.out, uv=self.uv)
        files = self.zip_files(self.out / "agent-nexus-client.zip")
        self.assertEqual(files["agent-nexus.exe"], executable.read_bytes())
        # The frozen program: no source, no project to sync, no launcher scripts that would run uv.
        self.assertEqual(files["core/anx.exe"], (self.frozen / "core/anx.exe").read_bytes())
        self.assertIn("builtins/device/bin/anx-device.exe", files)
        for name in ("mcpm/cli.py", "agent_nexus/agent.py", "pyproject.toml", "uv.lock", "anx.ps1", "anx.sh",
                     "default-config.json"):
            self.assertNotIn(name, files)
        self.assertIn("agent-nexus.json", files)  # the portable folder is its own root
        self.assertEqual(files["tools/uv.exe"], self.uv.read_bytes())
        self.assertEqual(self.old.read_bytes(), b"MZold-default-executable")
        self.assertFalse((self.root / "artifacts/agent-nexus-client.zip").exists())

    def test_client_missing_selected_executable_does_not_fall_back_to_old(self):
        with self.assertRaises(FileNotFoundError):
            release.build("client", self.out, uv=self.uv)
        self.assertFalse((self.out / "agent-nexus-client.zip").exists())
        self.assertTrue(self.old.is_file())

    def test_both_wheels_use_the_same_absolute_output_with_spaces(self):
        destination = self.out / "python wheels"
        calls = []

        def fake_uv(command, *, cwd, check):
            project = Path(command[command.index("--project") + 1])
            target = Path(command[command.index("--out-dir") + 1])
            calls.append((project, target))
            self.assertEqual(command[0], str(self.uv))
            self.assertEqual(cwd, self.root)
            self.assertTrue(check)
            name = "manager.whl" if project == self.root else "mcpkit.whl"
            (target / name).write_bytes(b"fixture wheel")

        with patch.object(wheels.subprocess, "run", side_effect=fake_uv):
            wheels.build(destination, self.uv)
        self.assertEqual(calls, [(self.root, destination.resolve()),
                                 (self.root / "builtins/mcpkit", destination.resolve())])
        self.assertEqual({path.name for path in destination.iterdir()}, {"manager.whl", "mcpkit.whl"})

    def test_private_profile_is_only_in_private_runtime(self):
        release.build("runtime", self.out, uv=self.uv)
        release.build("runtime", self.out / "private", self.profile, uv=self.uv)
        release.build("server", self.out)
        for archive in (self.out / "agent-nexus-runtime.zip", self.out / "agent-nexus-server.zip"):
            files = self.zip_files(archive)
            self.assertFalse(any(".private" in Path(name).parts for name in files))
            self.assertFalse(any(self.key.encode() in data for data in files.values()))
        private = self.zip_files(self.out / "private/agent-nexus-runtime.zip")
        self.assertEqual(private[".private/enrollment.json"], self.profile.read_bytes())
        self.assertEqual([name for name, data in private.items() if self.key.encode() in data], [".private/enrollment.json"])
        self.assertNotIn(self.key, self.output.getvalue())

    def test_invalid_enrollment_does_not_echo_credential_contents(self):
        valid = json.loads(self.profile.read_bytes())
        cases = [[], {**valid, "url": "wrong"}, {**valid, "agent_prefix": "wrong"},
                 {**valid, "token": 32}, {**valid, "token": "x" * 31}]
        for profile in cases:
            with self.subTest(profile_type=type(profile).__name__):
                self.profile.write_text(json.dumps(profile), encoding="utf-8")
                with self.assertRaises(ValueError) as error:
                    release.load_enrollment(self.profile)
                self.assertNotIn(self.key, str(error.exception))
        self.profile.write_text('{"token":"' + self.key, encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "Invalid private enrollment JSON") as error:
            release.load_enrollment(self.profile)
        self.assertNotIn(self.key, str(error.exception))

    def test_desktop_editions_isolate_runtime_and_compiler_outputs(self):
        calls = []

        def compile_fixture(command, *, cwd, env, check):
            target = Path(command[command.index("--target-dir") + 1])
            runtime = Path(env["ANX_RUNTIME_ARCHIVE"])
            self.assertEqual(env["MCPM_RUNTIME_ARCHIVE"], env["ANX_RUNTIME_ARCHIVE"])
            calls.append((target, runtime, env["CARGO_TARGET_DIR"], command[1]))
            self.assertEqual(command[0], "selected-cargo")
            self.assertTrue(check)
            if command[1] == "tauri":
                # Public edition: the Tauri CLI builds the exe and the NSIS installer.
                self.assertEqual(command[1:6], ["tauri", "build", "--bundles", "nsis", "--ci"])
                self.assertEqual(cwd, self.root / "desktop/src-tauri")
                self.assertIn("--locked", command[command.index("--"):])
                nsis = target / "release/bundle/nsis"
                nsis.mkdir(parents=True, exist_ok=True)
                (nsis / "Agent Nexus_0.2.0_x64-setup.exe").write_bytes(b"MZfixture-setup")
            else:
                self.assertEqual(command[command.index("--bin") + 1], "agent-nexus")
                self.assertEqual(cwd, self.root)
            compiled = target / "release/agent-nexus.exe"
            compiled.parent.mkdir(parents=True, exist_ok=True)
            compiled.write_bytes(b"MZfixture-compiled-" + runtime.read_bytes())

        with patch.dict(os.environ, {"ANX_RUNTIME_ARCHIVE": "WRONG-PRIVATE-RUNTIME", "MCPM_RUNTIME_ARCHIVE": "WRONG-PRIVATE-RUNTIME", "CARGO_TARGET_DIR": "WRONG-TARGET", "CARGO_BUILD_TARGET": "",
                                     "TAURI_SIGNING_PRIVATE_KEY": "", "TAURI_SIGNING_PRIVATE_KEY_PASSWORD": ""}), \
                patch.object(desktop.subprocess, "run", side_effect=compile_fixture):
            ordinary = desktop.build(self.out, uv=self.uv, cargo="selected-cargo")
            private = desktop.build(self.out, self.profile, uv=self.uv, cargo="selected-cargo")
        expected_targets = [self.root / "desktop/src-tauri/target", self.root / "desktop/src-tauri/target-portable"]
        self.assertEqual([item[0] for item in calls], expected_targets)
        self.assertEqual([item[1] for item in calls], [self.out / "agent-nexus-runtime.zip", self.out / "private/agent-nexus-runtime.zip"])
        self.assertTrue(all(str(target) == environment for target, _, environment, _ in calls))
        self.assertEqual([item[3] for item in calls], ["tauri", "build"])
        # Unsigned public build: installer without updater artifacts; the private one has none.
        self.assertEqual((self.out / "agent-nexus_0.2.0_x64-setup.exe").read_bytes(), b"MZfixture-setup")
        self.assertFalse((self.out / "agent-nexus_0.2.0_x64-setup.exe.sig").exists())
        self.assertFalse(list((self.out / "private").glob("*setup*")))
        for executable, (_, runtime, _, _) in zip((ordinary, private), calls):
            self.assertIn(runtime.read_bytes(), executable.read_bytes())
        self.assertEqual(self.old.read_bytes(), b"MZold-default-executable")
        self.assertFalse((self.root / "WRONG-TARGET").exists())
        self.assertIn(self.out / "private", self.protected)
        self.assertNotIn(self.key, self.output.getvalue())

    def test_signed_installer_publishes_signature_without_echoing_the_key(self):
        secret = "fixture-signing-key-" + "k" * 30
        keys = self.root / "vault"
        keys.mkdir()
        (keys / "updater.key").write_text(secret + "\n", encoding="utf-8")
        (keys / "updater.key.password").write_text("fixture-password", encoding="utf-8")
        seen = {}

        def tauri_build(command, *, cwd, env, check):
            seen.update(command=command, key=env.get("TAURI_SIGNING_PRIVATE_KEY"),
                        password=env.get("TAURI_SIGNING_PRIVATE_KEY_PASSWORD"))
            target = Path(command[command.index("--target-dir") + 1])
            nsis = target / "release/bundle/nsis"
            nsis.mkdir(parents=True, exist_ok=True)
            (nsis / "Agent Nexus_0.1.0_x64-setup.exe").write_bytes(b"MZstale-older-version")
            (nsis / "Agent Nexus_0.2.0_x64-setup.exe").write_bytes(b"MZsigned-setup")
            (nsis / "Agent Nexus_0.2.0_x64-setup.exe.sig").write_text("fixture-signature")
            (target / "release/agent-nexus.exe").write_bytes(b"MZ" + Path(env["ANX_RUNTIME_ARCHIVE"]).read_bytes())

        with patch.dict(os.environ, {"CARGO_BUILD_TARGET": ""}), \
                patch.object(desktop.subprocess, "run", side_effect=tauri_build):
            desktop.build(self.out, uv=self.uv, signing_key_dir=keys)
        self.assertEqual(seen["key"], secret)
        self.assertEqual(seen["password"], "fixture-password")
        self.assertNotIn("--config", seen["command"])
        self.assertNotIn(secret, " ".join(seen["command"]))
        self.assertEqual((self.out / "agent-nexus_0.2.0_x64-setup.exe").read_bytes(), b"MZsigned-setup")
        self.assertEqual((self.out / "agent-nexus_0.2.0_x64-setup.exe.sig").read_text(), "fixture-signature")
        self.assertNotIn(secret, self.output.getvalue())

    def test_macos_build_signs_with_the_self_signed_certificate_and_keeps_it_from_tauri(self):
        self.write("desktop/src-tauri/tauri.conf.json", json.dumps({"bundle": {"icon": ["icons/32x32.png"]}}).encode())
        sha1 = "0123456789ABCDEF0123456789ABCDEF01234567"
        secret = "fixture-p12-password-" + "y" * 20
        seen = {}

        @contextlib.contextmanager
        def keychain(env, scratch):
            seen["keychain_env"] = env
            seen["inside"] = True
            yield sha1
            seen["inside"] = False

        def tauri_build(command, *, cwd, env, check):
            seen.update(command=command, env=env, inside_during_build=seen["inside"])
            target = Path(command[command.index("--target-dir") + 1])
            app = target / "release/bundle/macos/Agent Nexus.app"
            core = app / "Contents/Resources/runtime/core/anx"
            core.parent.mkdir(parents=True, exist_ok=True)
            core.write_bytes(b"core")
            core.chmod(0o755)
            seen["embedded"] = self.zip_files(env["ANX_RUNTIME_ARCHIVE"])
            (target / "release/agent-nexus").write_bytes(b"\xcf\xfa\xed\xfe" + Path(env["ANX_RUNTIME_ARCHIVE"]).read_bytes())

        def resources(runtime, target, identity, hardened):
            seen["resources"] = (identity, hardened, self.zip_files(runtime))
            return Path(target) / "mac-runtime/runtime"

        def check(app, identity=None):
            seen["checked"] = identity
            return "self-signed"

        with patch.dict(os.environ, {"CARGO_BUILD_TARGET": "", "APPLE_SIGNING_IDENTITY": "",
                                     "MACOS_SELFSIGN_P12": "UEsx", "MACOS_SELFSIGN_PASSWORD": secret}), \
                patch.object(desktop, "MACOS", True), \
                patch.object(desktop, "mac_icon", lambda target: target / "icon.icns"), \
                patch.object(desktop, "selfsign_keychain", keychain), \
                patch.object(desktop, "check_mac_signature", check), \
                patch.object(desktop, "collect_macos", lambda *args: []), \
                patch.object(desktop, "mac_runtime_resources", resources), \
                patch.object(desktop.subprocess, "run", side_effect=tauri_build):
            desktop.build(self.out, uv=self.uv)
        # The runtime goes into the bundle's resources, signed with the app's identity, not hardened (self-signed);
        # the executable embeds only its manifest and default configuration.
        identity, hardened, runtime = seen["resources"]
        self.assertEqual((identity, hardened), (sha1, False))
        self.assertIn("core/anx.exe", runtime)
        self.assertEqual(set(seen["embedded"]), set(desktop.MANIFEST_MEMBERS))
        self.assertEqual(seen["embedded"]["SHA256.json"], runtime["SHA256.json"])
        self.assertTrue(seen["inside_during_build"])  # the keychain lives exactly as long as the Tauri build
        self.assertFalse(seen["inside"])
        self.assertEqual(seen["keychain_env"]["MACOS_SELFSIGN_PASSWORD"], secret)
        config = json.loads(seen["command"][seen["command"].index("--config") + 1])
        self.assertEqual(config["bundle"]["macOS"], {"signingIdentity": sha1, "hardenedRuntime": False})
        self.assertEqual(config["bundle"]["resources"], {str(Path(seen["command"][seen["command"].index("--target-dir") + 1])
                                                             / "mac-runtime/runtime") + "/": "runtime/"})
        self.assertNotIn("MACOS_SELFSIGN_P12", seen["env"])
        self.assertNotIn("MACOS_SELFSIGN_PASSWORD", seen["env"])
        self.assertEqual(seen["checked"], sha1)
        self.assertNotIn(secret, " ".join(seen["command"]) + self.output.getvalue())
        self.assertIn("self-signed certificate", self.output.getvalue())

    def test_signed_build_requires_the_signature(self):
        def unsigned(command, *, cwd, env, check):
            target = Path(command[command.index("--target-dir") + 1])
            nsis = target / "release/bundle/nsis"
            nsis.mkdir(parents=True, exist_ok=True)
            (nsis / "Agent Nexus_0.2.0_x64-setup.exe").write_bytes(b"MZsetup")
            (target / "release/agent-nexus.exe").write_bytes(b"MZ" + Path(env["ANX_RUNTIME_ARCHIVE"]).read_bytes())

        with patch.dict(os.environ, {"CARGO_BUILD_TARGET": "", "TAURI_SIGNING_PRIVATE_KEY": "fixture",
                                     "TAURI_SIGNING_PRIVATE_KEY_PASSWORD": ""}), \
                patch.object(desktop.subprocess, "run", side_effect=unsigned):
            with self.assertRaisesRegex(RuntimeError, "signature"):
                desktop.build(self.out, uv=self.uv)

    def test_private_desktop_never_sees_the_signing_key(self):
        seen = {}

        def compile_private(command, *, cwd, env, check):
            seen.update(command=command, key=env.get("TAURI_SIGNING_PRIVATE_KEY"))
            target = Path(command[command.index("--target-dir") + 1]) / "release/agent-nexus.exe"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"MZ" + Path(env["ANX_RUNTIME_ARCHIVE"]).read_bytes())

        with patch.dict(os.environ, {"CARGO_BUILD_TARGET": "", "TAURI_SIGNING_PRIVATE_KEY": "fixture-key"}), \
                patch.object(desktop.subprocess, "run", side_effect=compile_private):
            desktop.build(self.out, self.profile, uv=self.uv)
        self.assertEqual(seen["command"][1], "build")
        self.assertIsNone(seen["key"])

    def test_public_desktop_rejects_private_runtime_before_compiling(self):
        release.build("runtime", self.out / "private", self.profile, uv=self.uv)
        with patch.object(desktop.subprocess, "run") as compiler:
            with self.assertRaisesRegex(ValueError, "credential boundary"):
                desktop.build(self.out, runtime=self.out / "private/agent-nexus-runtime.zip")
        compiler.assert_not_called()
        self.assertFalse((self.out / "agent-nexus.exe").exists())

    def test_compiler_output_missing_current_runtime_cannot_replace_artifact(self):
        old = self.write("new output/agent-nexus.exe", b"MZalready-published")

        def compile_stale(command, **kwargs):
            target = Path(command[command.index("--target-dir") + 1]) / "release/agent-nexus.exe"
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(b"MZstale-compiler-output")

        with patch.dict(os.environ, {"CARGO_BUILD_TARGET": ""}), patch.object(desktop.subprocess, "run", side_effect=compile_stale):
            with self.assertRaisesRegex(RuntimeError, "does not embed"):
                desktop.build(self.out, uv=self.uv)
        self.assertEqual(old.read_bytes(), b"MZalready-published")

    def test_failed_publication_rolls_back_existing_artifact(self):
        source = self.write("compile/new.exe", b"MZnew")
        destination = self.write("new output/agent-nexus.exe", b"MZold")
        original_replace = Path.replace

        def fail_publication(path, target):
            if Path(target) == destination:
                raise PermissionError("fixture publish failure")
            return original_replace(path, target)

        with patch.object(Path, "replace", fail_publication):
            with self.assertRaises(PermissionError):
                desktop.publish(source, destination)
        self.assertEqual(destination.read_bytes(), b"MZold")
        self.assertEqual(source.read_bytes(), b"MZnew")
        self.assertEqual(list(self.out.iterdir()), [destination])

    def test_locked_executable_is_preserved_without_stopping_processes(self):
        source = self.write("compile/new.exe", b"MZnew")
        destination = self.write("new output/agent-nexus.exe", b"MZold")
        original_replace = Path.replace
        attempts = 0

        def locked_once(path, target):
            nonlocal attempts
            if Path(target) == destination:
                attempts += 1
                if attempts == 1:
                    raise PermissionError("fixture executable in use")
            return original_replace(path, target)

        with patch.object(Path, "replace", locked_once), patch.object(desktop.subprocess, "run") as process:
            desktop.publish(source, destination)
        process.assert_not_called()
        self.assertEqual(destination.read_bytes(), b"MZnew")
        previous = list(self.out.glob("agent-nexus.exe.previous-*"))
        self.assertEqual(len(previous), 1)
        self.assertEqual(previous[0].read_bytes(), b"MZold")
        self.assertFalse(list(self.out.glob("*.build-*")))

    def linux_frozen(self):
        """scripts/freeze.py's output on Linux, as a stub: an ELF-looking core, a symlinked library."""
        frozen = release.stub_frozen(self.root / "build/frozen/linux", windows=False)
        elf = b"\x7fELF\x02\x01" + b"\x00" * 12 + b"\x3e\x00"
        (frozen / "core/anx").write_bytes(elf + b"core")
        (frozen / "core/_internal/libx.so.1.2").write_bytes(elf + b"lib")
        os.symlink("libx.so.1.2", frozen / "core/_internal/libx.so.1")
        self.write("desktop/picture/target/release/libanx_picture.so", elf + b"picture")
        return frozen

    def test_ubuntu_package_is_the_frozen_program(self):
        linux_uv = self.write("tools/linux uv", b"\x7fELF" + b"\x00" * 14 + b"\x3e\x00" + b"fixture")
        frozen = self.linux_frozen()
        for name in ("postrm",):
            self.write("packaging/ubuntu/" + name, b"#!/bin/sh\nexit 0\n")
        self.write("builtins/mcpkit/uv.lock", b"lock")  # mcpkit ships as source for user plugins, never synced
        with patch.object(release.shutil, "which", side_effect=lambda name: None):
            ubuntu.build(linux_uv, self.out, frozen=frozen)
            ubuntu.build(linux_uv, self.out, self.profile, frozen=frozen)
        self.assertEqual(release.TARGET, "win32")  # the Linux layout only while the package is built
        for name, private in (("agent-nexus", False), ("agent-nexus-private", True)):
            with tarfile.open(self.out / f"{name}_{ubuntu.VERSION}_linux-amd64.tar.xz") as archive:
                files = {item.name: archive.extractfile(item).read() for item in archive if item.isfile()}
                links = {item.name: item.linkname for item in archive if item.issym()}
                modes = {item.name: item.mode for item in archive if item.isfile()}
            self.assertEqual(".private/enrollment.json" in files, private)
            if private:
                self.assertEqual(files[".private/enrollment.json"], self.profile.read_bytes())
            else:
                self.assertFalse(any(self.key.encode() in data for data in files.values()))
            # the frozen program, nothing to copy or build: no source, no runtime/, no environment
            self.assertEqual(files["core/anx"], (frozen / "core/anx").read_bytes())
            self.assertEqual(modes["core/anx"], 0o755)
            self.assertEqual(links["core/_internal/libx.so.1"], "libx.so.1.2")
            self.assertIn("builtins/device/bin/anx-device", files)
            self.assertIn("builtins/mcpkit/README.md", files)
            self.assertNotIn("builtins/mcpkit/uv.lock", files)
            self.assertEqual(files["tools/uv"], linux_uv.read_bytes())
            self.assertNotIn("tools/uv.exe", files)
            self.assertFalse(any(path.startswith(("runtime/", "agent_nexus/", "mcpm/")) for path in files))
            self.assertFalse(any(Path(path).name in ("pyproject.toml", "uv.lock", "agent-nexus.json", "anx.sh")
                                 for path in files if not path.startswith("builtins/mcpkit/")))
            config = json.loads(files["default-config.json"])
            self.assertFalse(config["cloud"]["enabled"])
            self.assertEqual(config["services"]["device"]["settings"]["bash_path"], "/bin/bash")
            self.assertEqual(files["VERSION"], ubuntu.VERSION.encode() + b"\n")
            manifest = json.loads(files["SHA256.json"])
            self.assertIn("core/_internal/libx.so.1", manifest)
            self.assertIn("libanx_picture.so", manifest)
            for name in ("ubuntu_launcher.py", "remote_windows.py"):
                self.assertNotIn(name, manifest)
                self.assertEqual(files[name], (self.root / "packaging/ubuntu" / name).read_bytes())
        with open(self.out / f"agent-nexus_{ubuntu.VERSION}_amd64.deb", "rb") as handle:
            deb = handle.read()
        data = deb[deb.index(b"data.tar.xz/"):]
        with tarfile.open(fileobj=io.BytesIO(data[60:60 + int(data[48:58])])) as archive:
            members = {item.name: item for item in archive}
        self.assertEqual(members["usr/bin/anx"].linkname, "../lib/agent-nexus/core/anx")
        self.assertTrue(members["usr/lib/agent-nexus/core/anx"].isfile())
        self.assertNotIn(self.key, self.output.getvalue())
        # scripts/verify_ubuntu.py finds both packages by the source version and accepts them
        verify = load_script("verify_ubuntu")
        self.assertEqual(verify.VERSION, ubuntu.VERSION)
        self.assertEqual([p.name for p in verify.packages(self.out)],
                         [f"agent-nexus-private_{ubuntu.VERSION}_amd64.deb", f"agent-nexus_{ubuntu.VERSION}_amd64.deb"])
        self.assertEqual(verify.main([str(self.out)]), 0)
        self.assertEqual(verify.main([str(self.root / "empty")]), 1)

    def test_ubuntu_package_refuses_a_tree_that_is_not_frozen_for_linux(self):
        linux_uv = self.write("tools/linux uv", b"\x7fELF" + b"\x00" * 14 + b"\x3e\x00" + b"fixture")
        with patch.object(release.shutil, "which", side_effect=lambda name: None):
            with self.assertRaisesRegex(ValueError, "not a Linux x86_64 program"):
                ubuntu.build(linux_uv, self.out, frozen=release.stub_frozen(self.root / "stub-linux", windows=False))
            with self.assertRaisesRegex(FileNotFoundError, "freeze the client first"):
                ubuntu.build(linux_uv, self.out, frozen=self.frozen)  # the Windows tree has no core/anx
            frozen = self.linux_frozen()
            with self.assertRaisesRegex(ValueError, "--uv must be a Linux"):
                ubuntu.build(self.uv, self.out, frozen=frozen)
            (self.root / "desktop/picture/target/release/libanx_picture.so").unlink()
            with self.assertRaisesRegex(FileNotFoundError, "build it first"):
                ubuntu.build(linux_uv, self.out, frozen=frozen)
            with self.assertRaisesRegex(ValueError, "not a Linux x86_64 library"):
                ubuntu.build(linux_uv, self.out, frozen=frozen, picture=self.uv)
        self.assertFalse(list(self.out.glob("*.deb")) if self.out.exists() else [])

    def test_runtime_builds_without_optional_business_plugins(self):
        import shutil
        for name in release.bundle.OPTIONAL_BUILTINS:
            shutil.rmtree(self.root / "builtins" / name)
        release.build("runtime", self.out, uv=self.uv)
        files = self.zip_files(self.out / "agent-nexus-runtime.zip")
        bundled = {Path(name).parts[1] for name in files if name.startswith("builtins/")}
        self.assertEqual(bundled, set(release.bundle.REQUIRED_BUILTINS))
        with patch.dict(os.environ, {"ANX_REQUIRE_ALL_BUILTINS": "1"}):
            with self.assertRaisesRegex(FileNotFoundError, "missing builtin"):
                release.build("runtime", self.out / "strict", uv=self.uv)
        shutil.rmtree(self.root / "builtins" / "device")
        with self.assertRaisesRegex(FileNotFoundError, "device"):
            release.build("runtime", self.out / "core", uv=self.uv)

    def test_private_runtime_pins_endpoint_from_profile_not_source(self):
        release.build("runtime", self.out / "private", self.profile, uv=self.uv)
        private = self.zip_files(self.out / "private/agent-nexus-runtime.zip")
        self.assertEqual(sorted(name for name in private if name.startswith(".private/")),
                         [".private/endpoint-allow", ".private/enrollment.json"])
        self.assertEqual(private[".private/endpoint-allow"], b"wss://hub.example.test\n")
        manifest = json.loads(private["SHA256.json"])
        self.assertIn(".private/endpoint-allow", manifest)
        with patch.dict(os.environ, {"ANX_ENROLLMENT_ENDPOINT": "wss://other.example.test"}):
            with self.assertRaisesRegex(ValueError, "Invalid private enrollment profile"):
                release.load_enrollment(self.profile)
        with patch.dict(os.environ, {"ANX_ENROLLMENT_ENDPOINT": "https://hub.example.test/"}):
            self.assertEqual(release.load_enrollment(self.profile), self.profile.read_bytes())

    def test_private_builds_require_an_independent_endpoint(self):
        os.environ.pop("ANX_ENROLLMENT_ENDPOINT")
        for build in (lambda: release.load_enrollment(self.profile),
                      lambda: release.build("runtime", self.out / "private", self.profile, uv=self.uv)):
            with self.assertRaisesRegex(ValueError, "require ANX_ENROLLMENT_ENDPOINT") as error:
                build()
            self.assertNotIn(self.key, str(error.exception))
        self.assertFalse((self.out / "private" / "agent-nexus-runtime.zip").exists())
        with patch.dict(os.environ, {"MCPM_ENROLLMENT_ENDPOINT": "wss://hub.example.test"}):
            self.assertEqual(release.load_enrollment(self.profile), self.profile.read_bytes())
        with patch.dict(os.environ, {"ANX_ENROLLMENT_ENDPOINT": "ws://hub.example.test"}):
            with self.assertRaisesRegex(ValueError, "must be a wss:// or https://"):
                release.load_enrollment(self.profile)
        # a public build needs neither the profile nor the endpoint
        release.build("runtime", self.out / "public", uv=self.uv)

    def test_the_runtime_is_the_frozen_tree_and_refuses_an_environment_or_unfrozen_python(self):
        release.build("runtime", self.out, uv=self.uv)
        files = self.zip_files(self.out / "agent-nexus-runtime.zip")
        self.assertIn("core/anx.exe", files)
        self.assertIn("builtins/mcpkit/README.md", files)  # mcpkit: the plugins' path dependency, as source
        self.assertEqual(json.loads(files["default-config.json"])["cloud"]["enabled"], False)
        self.assertNotIn("agent-nexus.json", files)  # the runtime folder must never look like a root
        self.assertEqual(set(json.loads(files["SHA256.json"])), set(files) - {"SHA256.json"})
        for bad in ("core/_internal/pyvenv.cfg", "builtins/device/.venv/x", "core/agent-nexus.json"):
            with self.subTest(bad=bad):
                path = self.write(str((self.frozen / bad).relative_to(self.root)), b"x")
                with self.assertRaisesRegex(ValueError, "must not be in a frozen runtime"):
                    release.build("runtime", self.out / "bad", uv=self.uv)
                path.unlink()
        # a Python builtin that was not frozen cannot ship as source
        self.write("builtins/ones-mcp/mcp-service.json", json.dumps({"command": ["uv", "run", "x"]}).encode())
        with self.assertRaisesRegex(FileNotFoundError, "ones-mcp runs Python"):
            release.build("runtime", self.out / "unfrozen", uv=self.uv)
        shutil.rmtree(self.frozen / "core")
        with self.assertRaisesRegex(FileNotFoundError, "freeze the client first"):
            release.build("runtime", self.out / "nocore", uv=self.uv)
        self.assertFalse((self.out / "nocore/agent-nexus-runtime.zip").exists())

    def test_the_forwarder_is_built_with_cargo_and_shipped_in_the_runtime(self):
        calls = []

        def cargo(command, *, cwd, check, **kwargs):
            calls.append(command)
            target = Path(command[command.index("--target-dir") + 1])
            (target / "release").mkdir(parents=True, exist_ok=True)
            (target / "release/anx.exe").write_bytes(b"MZforwarder")

        with patch.dict(os.environ, {"CARGO_BUILD_TARGET": ""}), patch.object(desktop.subprocess, "run", side_effect=cargo):
            exe = desktop.build_forwarder("selected-cargo", self.root / "target")
        self.assertEqual(exe.read_bytes(), b"MZforwarder")
        self.assertEqual(calls[0][:4], ["selected-cargo", "build", "--release", "--locked"])
        self.assertIn(str(self.root / "desktop/anx-forwarder/Cargo.toml"), calls[0])
        release.build("runtime", self.out, uv=self.uv, forwarder=exe)
        self.assertEqual(self.zip_files(self.out / "agent-nexus-runtime.zip")["bin/anx.exe"], b"MZforwarder")

    def test_makefile_private_and_full_targets_are_strict(self):
        makefile = (SOURCE / "Makefile").read_text(encoding="utf-8")
        for target in ("private-desktop", "ubuntu-cloud", "check-client-inputs", "build"):
            self.assertRegex(makefile, rf"(?m)^[^\n#]*\b{target}\b[^\n]*: export ANX_REQUIRE_ALL_BUILTINS = 1$")
        self.assertNotRegex(makefile, r"(?m)^(runtime|ubuntu|desktop|python|server)\b[^\n]*: export ANX_REQUIRE_ALL_BUILTINS")


class RipgrepBundleTests(unittest.TestCase):
    def setUp(self):
        target = patch.object(release, "TARGET", "win32")
        target.start()
        self.addCleanup(target.stop)

    def test_a_chocolatey_shim_resolves_to_the_real_binary(self):
        with tempfile.TemporaryDirectory() as scratch:
            base = Path(scratch) / "chocolatey"
            shim = base / "bin" / "rg.exe"
            real = base / "lib" / "ripgrep" / "tools" / "ripgrep-14.1.0-x86_64-pc-windows-msvc" / "rg.exe"
            for path, data in ((shim, b"MZshim"), (real, b"MZreal")):
                path.parent.mkdir(parents=True)
                path.write_bytes(data)
            self.assertEqual(release.find_ripgrep(str(shim)), real)
            plain = Path(scratch) / "tools" / "rg.exe"
            plain.parent.mkdir()
            plain.write_bytes(b"MZ")
            self.assertEqual(release.find_ripgrep(str(plain)), plain)
            self.assertIsNone(release.find_ripgrep(str(Path(scratch) / "missing.exe")))

    def test_windows_runtime_ships_rg_next_to_uv(self):
        with tempfile.TemporaryDirectory() as scratch:
            rg = Path(scratch) / "rg.exe"
            rg.write_bytes(b"MZrg")
            uv = Path(scratch) / "uv.exe"
            uv.write_bytes(b"MZuv")
            uv.chmod(0o755)
            forwarder = Path(scratch) / "anx.exe"
            forwarder.write_bytes(b"MZforwarder")
            frozen = release.stub_frozen(Path(scratch) / "frozen", windows=True)
            with patch.dict(os.environ, {"ANX_P2P_TOOLS": ""}):
                files = dict((name, path) for path, name in release.frozen_files(
                    frozen, uv=str(uv), rg=str(rg), forwarder=forwarder))
            self.assertEqual(files["tools/rg.exe"], rg)
            self.assertEqual(files["tools/uv.exe"], uv)
            self.assertEqual(files["bin/anx.exe"], forwarder)
            self.assertEqual(files["core/anx.exe"], frozen / "core/anx.exe")


if __name__ == "__main__":
    unittest.main()


class MacosBuildTests(unittest.TestCase):
    """The macOS runtime keeps modes and symlinks; the app build publishes per-architecture names."""

    def test_unix_runtime_members_keep_modes_and_symlinks(self):
        with tempfile.TemporaryDirectory() as scratch, patch.object(release, "TARGET", "darwin"):
            base = Path(scratch)
            tool = base / "uv"
            tool.write_bytes(b"uv")
            tool.chmod(0o755)
            plain = base / "data.txt"
            plain.write_text("x")
            plain.chmod(0o644)
            if os.name == "nt":
                self.skipTest("symlinks need a Unix host")
            link = base / "python3"
            link.symlink_to("python3.12")
            info, data = release.zip_info(tool, "tools/uv")
            self.assertIsNone(data)
            self.assertEqual(info.external_attr >> 16, 0o100755)
            self.assertEqual(release.zip_info(plain, "a.txt")[0].external_attr >> 16, 0o100644)
            info, data = release.zip_info(link, "tools/python/bin/python3")
            self.assertEqual((info.external_attr >> 16) & 0o170000, 0o120000)
            self.assertEqual(data, b"python3.12")
            self.assertEqual(release.bundled_uv_name(), "uv")
        with patch.object(release, "TARGET", "win32"):
            self.assertIsNone(release.zip_info(Path(scratch), "x"))
            self.assertEqual(release.bundled_uv_name(), "uv.exe")

    def test_macos_collects_the_disk_image_and_signed_updater_bundle(self):
        with tempfile.TemporaryDirectory() as scratch:
            base = Path(scratch)
            bundle = base / "target" / "release" / "bundle"
            (bundle / "dmg").mkdir(parents=True)
            (bundle / "macos").mkdir()
            (bundle / "dmg" / "Agent Nexus_1.2.3_aarch64.dmg").write_bytes(b"dmg")
            (bundle / "macos" / "Agent Nexus.app.tar.gz").write_bytes(b"tgz")
            (bundle / "macos" / "Agent Nexus.app.tar.gz.sig").write_bytes(b"sig")
            out = base / "out"
            published = desktop.collect_macos(base / "target", out, "1.2.3", "aarch64", signed=True)
            self.assertEqual([path.name for path in published], ["agent-nexus_1.2.3_aarch64.dmg",
                             "agent-nexus_1.2.3_aarch64.app.tar.gz", "agent-nexus_1.2.3_aarch64.app.tar.gz.sig"])
            (bundle / "macos" / "Agent Nexus.app.tar.gz.sig").unlink()
            with self.assertRaisesRegex(RuntimeError, "updater bundle"):
                desktop.collect_macos(base / "target", out, "1.2.3", "aarch64", signed=True)
            self.assertEqual(desktop.mac_arch("x86_64-apple-darwin"), "x64")
            self.assertEqual(desktop.mac_arch("aarch64-apple-darwin"), "aarch64")

    def test_without_a_developer_id_the_bundle_is_signed_ad_hoc_and_checked(self):
        # Tauri signs ad hoc before it packs the disk image and the updater archive; a Developer ID signs instead
        self.assertEqual(desktop.mac_signing({}), {"signingIdentity": "-"})
        self.assertEqual(desktop.mac_signing({"APPLE_SIGNING_IDENTITY": "Developer ID Application: X"}), {})
        conf = json.loads((SOURCE / "desktop/src-tauri/tauri.conf.json").read_text(encoding="utf-8"))
        self.assertEqual(conf["identifier"], desktop.MAC_BUNDLE_ID)
        plist = (SOURCE / "desktop/src-tauri/Info.plist").read_text(encoding="utf-8")
        self.assertIn("<key>NSScreenCaptureUsageDescription</key>", plist)
        self.assertNotIn("<key>NSAppleEventsUsageDescription</key>", plist)  # nothing sends Apple Events
        calls = []

        def run(identifier, verified=0, adhoc=True):
            def fake(command, **_):
                calls.append(command[:2])
                if command[1] == "--verify":
                    return types.SimpleNamespace(returncode=verified, stdout="", stderr="" if not verified else "invalid")
                if command[2] == "-r-":
                    return types.SimpleNamespace(returncode=0, stdout=f'designated => anchor apple generic and identifier "{identifier}"\n', stderr="")
                details = f"Executable=/x\nIdentifier={identifier}\n" + ("Signature=adhoc\n" if adhoc else "Authority=Developer ID\n")
                return types.SimpleNamespace(returncode=0, stdout="", stderr=details)
            return fake

        self.assertEqual(desktop.check_mac_signature("A.app", run(desktop.MAC_BUNDLE_ID)), "adhoc")
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(desktop.check_mac_signature("A.app", run(desktop.MAC_BUNDLE_ID, adhoc=False)), "developer-id")
        self.assertEqual(calls[0], ["codesign", "--verify"])
        with self.assertRaisesRegex(RuntimeError, "not signed as"):
            desktop.check_mac_signature("A.app", run("agent-nexus"))
        with self.assertRaisesRegex(RuntimeError, "not validly signed"):
            desktop.check_mac_signature("A.app", run(desktop.MAC_BUNDLE_ID, verified=1))

    def test_signing_mode_prefers_developer_id_then_the_self_signed_certificate_then_ad_hoc(self):
        p12 = {desktop.SELFSIGN_P12_ENV: "UEsx", desktop.SELFSIGN_PASSWORD_ENV: "pw"}
        self.assertEqual(desktop.mac_signing_mode({}), "adhoc")
        self.assertEqual(desktop.mac_signing_mode(p12), "self-signed")
        self.assertEqual(desktop.mac_signing_mode({**p12, "APPLE_SIGNING_IDENTITY": "Developer ID Application: X"}),
                         "developer-id")
        # set-but-blank secrets are absent (the workflow unsets them too)
        self.assertEqual(desktop.mac_signing_mode({desktop.SELFSIGN_P12_ENV: " \n", desktop.SELFSIGN_PASSWORD_ENV: ""}),
                         "adhoc")
        for half in ({desktop.SELFSIGN_P12_ENV: "UEsx"}, {desktop.SELFSIGN_PASSWORD_ENV: "pw"}):
            with self.assertRaisesRegex(ValueError, "must be set together"):
                desktop.mac_signing_mode(half)
        sha1 = "AB" * 20
        # signed by the certificate's SHA-1, without the hardened runtime (nothing is notarized)
        self.assertEqual(desktop.mac_signing(p12, sha1), {"signingIdentity": sha1, "hardenedRuntime": False})
        with self.assertRaisesRegex(ValueError, "SHA-1"):
            desktop.mac_signing(p12)
        self.assertEqual(desktop.mac_signing({**p12, "APPLE_SIGNING_IDENTITY": "Developer ID Application: X"}, sha1), {})

    def test_self_signed_certificate_goes_through_a_temporary_keychain_that_is_removed(self):
        sha1 = "0123456789ABCDEF0123456789ABCDEF01234567"
        listing = ('Policy: Code Signing\n  Matching identities\n'
                   f'  1) {sha1} "Agent Nexus Self-Signed Code Signing" (CSSMERR_TP_NOT_TRUSTED)\n'
                   '     1 identities found\n\n  Valid identities only\n     0 valid identities found\n')
        self.assertEqual(desktop.selfsign_identity(listing), sha1)
        with self.assertRaisesRegex(RuntimeError, "found 0"):
            desktop.selfsign_identity("     0 identities found\n")
        env = {desktop.SELFSIGN_P12_ENV: "cDEy\nZGF0YQ==\n", desktop.SELFSIGN_PASSWORD_ENV: "p12-secret"}
        with tempfile.TemporaryDirectory() as scratch:
            calls, seen = [], {}

            def run(command, **_):
                calls.append(command)
                verb = command[1]
                if verb == "import":
                    seen["p12"] = Path(command[2]).read_bytes()
                    seen["mode"] = Path(command[2]).stat().st_mode & 0o777
                stdout = {"find-identity": listing}.get(verb, "")
                if verb == "list-keychains" and "-s" not in command:
                    stdout = '    "/Users/runner/Library/Keychains/login.keychain-db"\n'
                return types.SimpleNamespace(returncode=0, stdout=stdout, stderr="")

            with desktop.selfsign_keychain(env, scratch, run) as identity:
                self.assertEqual(identity, sha1)
                self.assertEqual(seen["p12"], b"p12data")
                if os.name == "posix":
                    self.assertEqual(seen["mode"], 0o600)
            verbs = [command[1] for command in calls]
            self.assertEqual(verbs, ["list-keychains", "create-keychain", "set-keychain-settings", "unlock-keychain",
                                     "import", "set-key-partition-list", "list-keychains", "find-identity",
                                     "list-keychains", "delete-keychain"])
            keychain = calls[1][-1]
            self.assertIn(keychain, calls[6])  # on the search list for codesign, ahead of login
            self.assertEqual(calls[6][-1], "/Users/runner/Library/Keychains/login.keychain-db")
            self.assertEqual(calls[8][-1], "/Users/runner/Library/Keychains/login.keychain-db")  # restored
            self.assertNotIn(keychain, calls[8])
            self.assertIn("p12-secret", calls[4])
            self.assertIn("/usr/bin/codesign", calls[4])
            self.assertEqual(list(Path(scratch).iterdir()), [])  # the decoded .p12 is gone

            # a failing step names the verb only, never an argument, and still cleans up
            calls.clear()

            def failing(command, **kwargs):
                if command[1] == "import":
                    calls.append(command)
                    return types.SimpleNamespace(returncode=1, stdout="", stderr="bad password p12-secret")
                return run(command, **kwargs)

            with self.assertRaises(RuntimeError) as caught:
                with desktop.selfsign_keychain(env, scratch, failing):
                    self.fail("the body must not run")
            self.assertEqual(str(caught.exception), "security import failed (exit 1)")
            self.assertEqual(calls[-1][1], "delete-keychain")
            self.assertEqual(list(Path(scratch).iterdir()), [])
        with self.assertRaisesRegex(ValueError, "not base64"):
            with desktop.selfsign_keychain({**env, desktop.SELFSIGN_P12_ENV: "not base64!"}, "unused", run):
                pass

    def test_self_signed_bundle_must_carry_the_stable_designated_requirement(self):
        sha1 = "0123456789ABCDEF0123456789ABCDEF01234567"

        def run(requirement, adhoc=False):
            def fake(command, **_):
                if command[1] == "--verify":
                    return types.SimpleNamespace(returncode=0, stdout="", stderr="")
                if command[2] == "-r-":
                    return types.SimpleNamespace(returncode=0, stdout=f"designated => {requirement}\n",
                                                 stderr="Executable=/x\n")
                details = f"Identifier={desktop.MAC_BUNDLE_ID}\n" + ("Signature=adhoc\n" if adhoc else "")
                return types.SimpleNamespace(returncode=0, stdout="", stderr=details)
            return fake

        stable = f'identifier "{desktop.MAC_BUNDLE_ID}" and certificate leaf = H"{sha1.lower()}"'
        with contextlib.redirect_stdout(io.StringIO()):
            self.assertEqual(desktop.check_mac_signature("A.app", run(stable), identity=sha1), "self-signed")
            self.assertEqual(desktop.check_mac_signature("A.app", run(stable)), "self-signed")
            self.assertEqual(desktop.check_mac_signature(
                "A.app", run(f'anchor apple generic and identifier "{desktop.MAC_BUNDLE_ID}"')), "developer-id")
            with self.assertRaisesRegex(RuntimeError, "expected"):
                desktop.check_mac_signature("A.app", run(stable.replace(sha1.lower(), "f" * 40)), identity=sha1)
            with self.assertRaisesRegex(RuntimeError, "signed ad hoc"):
                desktop.check_mac_signature("A.app", run(stable, adhoc=True), identity=sha1)
            with self.assertRaisesRegex(RuntimeError, "unexpected"):
                desktop.check_mac_signature("A.app", run('cdhash H"00"'))

    @unittest.skipUnless(shutil.which("openssl"), "openssl is not installed")
    def test_selfsign_script_makes_a_ten_year_code_signing_certificate_without_printing_secrets(self):
        selfsign = load_script("macos_selfsign")
        with tempfile.TemporaryDirectory() as scratch:
            out = Path(scratch) / "cert"
            printed = io.StringIO()
            with contextlib.redirect_stdout(printed):
                self.assertEqual(selfsign.main(["--out", str(out)]), 0)
            p12 = (out / selfsign.P12_NAME).read_bytes()
            self.assertEqual(base64.b64decode((out / "MACOS_SELFSIGN_P12.txt").read_bytes()), p12)
            password = (out / "MACOS_SELFSIGN_PASSWORD.txt").read_text()
            self.assertGreaterEqual(len(password), 32)
            if os.name == "posix":
                for path in out.iterdir():
                    self.assertEqual(path.stat().st_mode & 0o777, 0o600)
            text = printed.getvalue()
            self.assertNotIn(password, text)
            self.assertNotIn((out / "MACOS_SELFSIGN_P12.txt").read_text()[:40], text)
            env = dict(os.environ, PW=password)
            info = subprocess.run(["openssl", "pkcs12", "-in", str(out / selfsign.P12_NAME), "-passin", "env:PW",
                                   "-info", "-nokeys"], capture_output=True, text=True, env=env, check=True)
            self.assertIn("pbeWithSHA1And3-KeyTripleDES-CBC", info.stderr + info.stdout)  # macOS `security import` reads it
            cert = subprocess.run(["openssl", "x509", "-noout", "-text", "-fingerprint", "-sha1", "-enddate"],
                                  input=info.stdout, capture_output=True, text=True, check=True).stdout
            self.assertRegex(cert, r"Key Usage: critical\s+Digital Signature")
            self.assertRegex(cert, r"Extended Key Usage: critical\s+Code Signing")
            self.assertIn("CA:FALSE", cert)
            sha1 = cert.split("Fingerprint=", 1)[1].split()[0].replace(":", "")
            self.assertIn(f'certificate leaf = H"{sha1.lower()}"', text)
            not_after = cert.split("notAfter=", 1)[1].strip().split()[-2]
            self.assertGreaterEqual(int(not_after) - datetime.date.today().year, 9)
            # never replaces an existing certificate
            with contextlib.redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                selfsign.main(["--out", str(out)])
            self.assertEqual((out / selfsign.P12_NAME).read_bytes(), p12)


@unittest.skipIf(sys.platform == "win32", "POSIX symlinks")
def test_the_macos_runtime_resources_hold_no_symlinks(tmp_path):
    """Tauri copies resources as files without following links: the runtime's links are copies before signing."""
    runtime = tmp_path / "runtime"
    (runtime / "core/_internal/pkg").mkdir(parents=True)
    (runtime / "core/_internal/libx.dylib").write_bytes(b"lib")
    (runtime / "core/_internal/pkg/data.txt").write_text("data")
    os.symlink("libx.dylib", runtime / "core/_internal/libx.1.dylib")
    os.symlink("pkg", runtime / "core/_internal/Current")
    assert desktop.flatten_links(runtime) == 2
    assert not [path for path in runtime.rglob("*") if path.is_symlink()]
    assert (runtime / "core/_internal/libx.1.dylib").read_bytes() == b"lib"
    assert (runtime / "core/_internal/Current/data.txt").read_text() == "data"
    os.symlink("/etc/hostname", runtime / "out")
    with pytest.raises(ValueError, match="outside"):
        desktop.flatten_links(runtime)
    (runtime / "out").unlink()
    os.symlink("..", runtime / "core/_internal/pkg/loop")
    with pytest.raises(ValueError, match="holds it"):
        desktop.flatten_links(runtime)


@unittest.skipIf(sys.platform == "win32", "POSIX symlinks")
def test_a_frameworks_shortcut_links_are_dropped_not_copied(tmp_path):
    """PyInstaller's Python.framework: a copied top-level ``Python`` makes codesign refuse the framework
    ("bundle format is ambiguous"); the outside link to the binary still becomes a copy."""
    internal = tmp_path / "runtime/core/_internal"
    version = internal / "Python.framework/Versions/3.12"
    (version / "Resources").mkdir(parents=True)
    (version / "Python").write_bytes(b"python")
    (version / "Resources/Info.plist").write_text("plist")
    framework = internal / "Python.framework"
    os.symlink("3.12", framework / "Versions/Current")
    os.symlink("Versions/Current/Python", framework / "Python")
    os.symlink("Versions/Current/Resources", framework / "Resources")
    os.symlink("Python.framework/Python", internal / "Python")
    assert desktop.flatten_links(tmp_path / "runtime") == 4
    assert not [path for path in tmp_path.rglob("*") if path.is_symlink()]
    assert (internal / "Python").read_bytes() == b"python"
    assert sorted(path.name for path in framework.iterdir()) == ["Versions"]
    assert sorted(path.name for path in (framework / "Versions").iterdir()) == ["3.12"]
