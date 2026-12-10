"""PyInstaller runtime hook (anx.spec, device.spec.template): give children the caller's library path.

The bootloader puts ``_internal`` first on ``LD_LIBRARY_PATH`` (macOS ``DYLD_*``) and keeps the caller's value in
``<NAME>_ORIG``. The loader already read it for this process; left in ``os.environ`` it reaches every shell, git
and xdg-open we start, which then load our bundled libssl / libz instead of the system's. Restored before any of
our code runs (agent_nexus.paths.restore_library_path does the same for the core; clean_env per child).
"""
import os

if os.name != "nt":
    for _key in ("LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH", "DYLD_FRAMEWORK_PATH"):
        _original = os.environ.pop(_key + "_ORIG", None)
        if _original is not None:
            os.environ[_key] = _original
        else:
            os.environ.pop(_key, None)
