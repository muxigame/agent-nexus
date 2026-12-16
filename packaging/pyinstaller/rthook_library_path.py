"""PyInstaller runtime hook (anx.spec, device.spec.template): children get the caller's environment, not ours.

The bootloader puts ``_internal`` first on ``LD_LIBRARY_PATH`` (macOS ``DYLD_*``) and keeps the caller's value in
``<NAME>_ORIG``. The loader already read it for this process; left in ``os.environ`` it reaches every shell, git
and xdg-open we start, which then load our bundled libssl / libz instead of the system's. Without ``_ORIG`` only
the entries into our bundle go: whatever else is there is the user's (CUDA, conda, nix) and stays. The
bootloader's own ``_PYI_*`` keys go too: another frozen program started from a shell of ours must not take them
for its own. Done before any of our code runs (agent_nexus.paths.clean_env does the same per child, for the core).

Also, on Linux and macOS: CA certificates for the default TLS context when the interpreter's compiled-in
location is missing on this machine (``_ca_fallback``).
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


def _ca_fallback():
    """A CA bundle for the default TLS context when the interpreter's own compiled-in one is not on this machine.

    The frozen interpreter's OpenSSL looks for CA certificates under the OPENSSLDIR it was built with. The
    python.org macOS framework build uses ``/Library/Frameworks/Python.framework/Versions/3.x/etc/openssl``,
    which exists on the build machine (its "Install Certificates" step) and on almost no user's Mac: there
    ``ssl.create_default_context()`` -- websockets' wss to the gateway, urllib -- trusts nothing and every
    connection fails with SSLCertVerificationError (0.8.48 on macOS). So: when neither the compiled-in file nor
    a hashed directory is there and the user set no SSL_CERT_FILE / SSL_CERT_DIR, the system's bundle (macOS
    ``/etc/ssl/cert.pem``, what the python-build-standalone runtime used before) or else the bundled certifi
    one is added wherever the default certificates are loaded. ``SSLContext.load_default_certs`` is patched
    instead of setting SSL_CERT_FILE: the environment goes on to every git, uv and shell we start."""
    import ssl
    if os.name == "nt" or os.environ.get("SSL_CERT_FILE") or os.environ.get("SSL_CERT_DIR"):
        return None  # Windows reads the system store; a user's own setting wins
    found = ssl.get_default_verify_paths()  # cafile / capath are None when not there
    if found.cafile:
        return None
    if found.capath:
        try:
            if any(name[-2:-1] == "." and name[-1:].isdigit() for name in os.listdir(found.capath)):
                return None  # hashed certificate links (c_rehash): OpenSSL finds them on demand
        except OSError:
            pass
    if sys.platform == "darwin":
        candidates = ["/private/etc/ssl/cert.pem", "/etc/ssl/cert.pem"]
    else:
        candidates = ["/etc/ssl/certs/ca-certificates.crt", "/etc/pki/tls/certs/ca-bundle.crt",
                      "/etc/ssl/ca-bundle.pem", "/etc/ssl/cert.pem"]
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(os.path.join(meipass, "certifi", "cacert.pem"))
    cafile = next((item for item in candidates if os.path.isfile(item)), None)
    if cafile is None:
        return None
    original = ssl.SSLContext.load_default_certs

    def load_default_certs(self, purpose=ssl.Purpose.SERVER_AUTH):
        original(self, purpose)
        if purpose == ssl.Purpose.SERVER_AUTH:
            try:
                self.load_verify_locations(cafile=cafile)
            except (OSError, ssl.SSLError):
                pass

    load_default_certs.anx_cafile = cafile  # what `anx self-check` reports
    ssl.SSLContext.load_default_certs = load_default_certs
    return cafile


if getattr(sys, "frozen", False):
    try:
        _ca_fallback()
    except Exception:  # never stop the program from starting over this
        pass
