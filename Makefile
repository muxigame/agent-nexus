UV ?= uv
CARGO ?= cargo
POWERSHELL ?= powershell

ARTIFACT_DIR ?= artifacts
PY_ARTIFACT_DIR := $(ARTIFACT_DIR)/python
LINUX_UV ?= artifacts/uv-linux-amd64
ENROLLMENT_FILE ?= secrets/build-enrollment.json
# The frozen program (scripts/freeze.py, docs/design.md §9.5.1) every client package is made of. `make freeze`
# builds it for this machine; FREEZE_FLAGS=--bootloader-from-source as in the Windows release build.
FROZEN_DIR ?= build/frozen/local
# The Ubuntu package is made of a Linux x86_64 freeze (scripts/build_ubuntu.py): FROZEN_DIR when this is that Linux
# machine, else a tree frozen there (on Ubuntu 22.04, the oldest glibc the package supports) and copied here.
LINUX_FROZEN_DIR ?= $(FROZEN_DIR)
FREEZE_FLAGS ?=
# Windows: the anx forwarder build_desktop.py builds (desktop/anx-forwarder) for the portable client zip.
FORWARDER_EXE := desktop/src-tauri/target/forwarder/release/anx.exe

# Private builds pin the gateway endpoint the enrollment profile must match. It is
# given independently of the profile (ANX_ENROLLMENT_ENDPOINT in the environment,
# or ENROLLMENT_ENDPOINT=wss://<hub-domain> on the make command line); without it
# a private build fails instead of trusting the profile's own url.
ifdef ENROLLMENT_ENDPOINT
export ANX_ENROLLMENT_ENDPOINT := $(ENROLLMENT_ENDPOINT)
endif

# The private and the full (`make` / `make build`) builds ship every business
# plugin: a missing checkout under builtins/ is an error there, not a silent skip.
# Public targets (runtime, desktop, ubuntu, client, server, python) keep skipping.
private-desktop ubuntu-cloud check-client-inputs build: export ANX_REQUIRE_ALL_BUILTINS = 1

.PHONY: all check version-check version-bump python freeze desktop runtime private-desktop ubuntu ubuntu-cloud client server build distributions verify verify-clients clean check-client-inputs

all: build

# The desktop crate is checked against a stub of the frozen layout (freezing takes minutes; `make runtime` is the real one).
check: version-check
	"$(UV)" run --no-project python scripts/build_release.py runtime --stub-frozen build/frozen/stub --out build/check
	"$(UV)" run pytest
	ANX_RUNTIME_ARCHIVE="$(abspath build/check/agent-nexus-runtime.zip)" "$(CARGO)" check --manifest-path desktop/src-tauri/Cargo.toml

# Single version source: agent_nexus/__init__.py (docs/design.md section 10).
version-check:
	"$(UV)" run --no-project python scripts/version.py check

# Usage: make version-bump VERSION=X.Y.Z
version-bump:
	"$(UV)" run --no-project python scripts/version.py set "$(VERSION)"

python:
	"$(UV)" run python scripts/build_wheels.py --out "$(PY_ARTIFACT_DIR)" --uv "$(UV)"

client: desktop
	"$(UV)" run python scripts/build_release.py client --out "$(ARTIFACT_DIR)" --uv "$(UV)" --frozen "$(FROZEN_DIR)" $(if $(filter Windows_NT,$(OS)),--forwarder "$(FORWARDER_EXE)")

server:
	"$(UV)" run python scripts/build_release.py server --out "$(ARTIFACT_DIR)"

freeze:
	"$(UV)" run --no-project python scripts/freeze.py --out "$(FROZEN_DIR)" $(FREEZE_FLAGS)

runtime:
	"$(UV)" run python scripts/build_release.py runtime --out "$(ARTIFACT_DIR)" --uv "$(UV)" --frozen "$(FROZEN_DIR)"

private-desktop:
	"$(UV)" run python scripts/build_desktop.py --out "$(ARTIFACT_DIR)" --enrollment-file "$(ENROLLMENT_FILE)" --uv "$(UV)" --cargo "$(CARGO)" --frozen "$(FROZEN_DIR)"

ubuntu:
	"$(UV)" run python scripts/build_ubuntu.py --uv "$(LINUX_UV)" --frozen "$(LINUX_FROZEN_DIR)" --out "$(ARTIFACT_DIR)/ubuntu"

ubuntu-cloud:
	"$(UV)" run python scripts/build_ubuntu.py --uv "$(LINUX_UV)" --frozen "$(LINUX_FROZEN_DIR)" --out "$(ARTIFACT_DIR)/ubuntu" --enrollment-file "$(ENROLLMENT_FILE)"

# Public desktop: raw exe plus the NSIS installer (`cargo tauri build --bundles nsis`, Tauri CLI 2).
# SIGNING_KEY_DIR=<folder with updater.key and updater.key.password> also signs it for the updater;
# TAURI_SIGNING_PRIVATE_KEY / _PASSWORD in the environment work the same way (CI).
SIGNING_KEY_DIR ?=
# build_desktop.py packages the runtime itself from FROZEN_DIR (Windows: with the anx forwarder it builds).
desktop:
	"$(UV)" run python scripts/build_desktop.py --out "$(ARTIFACT_DIR)" --frozen "$(FROZEN_DIR)" --uv "$(UV)" --cargo "$(CARGO)" $(if $(SIGNING_KEY_DIR),--signing-key-dir "$(SIGNING_KEY_DIR)")
	"$(UV)" run python scripts/verify_client_artifacts.py --out "$(ARTIFACT_DIR)" --desktop-only $(if $(SIGNING_KEY_DIR),--require-signature)

check-client-inputs:
	"$(UV)" run python scripts/check_client_build_inputs.py --uv "$(LINUX_UV)" --enrollment-file "$(ENROLLMENT_FILE)"

build: check-client-inputs
	$(MAKE) python client private-desktop ubuntu ubuntu-cloud server
	"$(UV)" run python scripts/verify_client_artifacts.py --out "$(ARTIFACT_DIR)" --enrollment-file "$(ENROLLMENT_FILE)" --complete

distributions: python client server

verify: distributions
	"$(UV)" run python scripts/verify_release.py --out "$(ARTIFACT_DIR)"

verify-clients: build

clean:
	"$(POWERSHELL)" -NoProfile -Command "Remove-Item '$(ARTIFACT_DIR)' -Recurse -Force -ErrorAction SilentlyContinue"
	"$(CARGO)" clean --manifest-path desktop/src-tauri/Cargo.toml
