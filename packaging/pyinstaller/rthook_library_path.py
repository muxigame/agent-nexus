"""PyInstaller runtime hook (anx.spec, device.spec.template): children get the caller's environment, not ours.

The bootloader puts ``_internal`` first on ``LD_LIBRARY_PATH`` (macOS ``DYLD_*``) and keeps the caller's value in
``<NAME>_ORIG``. The loader already read it for this process; left in ``os.environ`` it reaches every shell, git
and xdg-open we start, which then load our bundled libssl / libz instead of the system's. Without ``_ORIG`` only
the entries into our bundle go: whatever else is there is the user's (CUDA, conda, nix) and stays. The
bootloader's own ``_PYI_*`` keys go too: another frozen program started from a shell of ours must not take them
for its own. Done before any of our code runs (agent_nexus.paths.clean_env does the same per child, for the core).
"""
import os
import sys

if os.name != "nt":
    _bundles = [os.path.normcase(os.path.abspath(item)) for item in
                (getattr(sys, "_MEIPASS", None), os.path.dirname(sys.executable)) if item]
    for _key in ("LD_LIBRARY_PATH", "DYLD_LIBRARY_PATH", "DYLD_FRAMEWORK_PATH"):
        _original = os.environ.pop(_key + "_ORIG", None)
        if _original is not None:
            os.environ[_key] = _original
        elif _key in os.environ:
            _kept = [entry for entry in os.environ[_key].split(os.pathsep) if entry and not any(
                os.path.normcase(os.path.abspath(entry)) == bundle or
                os.path.normcase(os.path.abspath(entry)).startswith(bundle.rstrip(os.sep) + os.sep)
                for bundle in _bundles)]
            if _kept:
                os.environ[_key] = os.pathsep.join(_kept)
            else:
                os.environ.pop(_key)
for _key in [key for key in os.environ if key.startswith("_PYI_") or key == "_MEIPASS2"]:
    os.environ.pop(_key, None)
