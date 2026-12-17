"""Make the self-signed macOS code-signing certificate, once (docs/design.md section 22.1).

Without an Apple Developer ID the release signs the .app with this certificate
(``scripts/build_desktop.py``, secrets ``MACOS_SELFSIGN_P12`` and
``MACOS_SELFSIGN_PASSWORD``). Its designated requirement is then
``identifier "io.github.muxigame.agentnexus" and certificate leaf = H"<sha1>"`` in
every build, so macOS keeps the 屏幕录制 / 辅助功能 grants across updates; an ad hoc
signature changes with every build and loses them.

Usage (tested with OpenSSL 3 and macOS LibreSSL 3.3.6)::

    python scripts/macos_selfsign.py --out ~/anx-macos-selfsign

writes, readable only by you, into the new folder:

* ``agent-nexus-selfsign.p12``: certificate and private key (back it up offline);
* ``MACOS_SELFSIGN_P12.txt``: the same, base64, the value of the secret of that name;
* ``MACOS_SELFSIGN_PASSWORD.txt``: the .p12 password, the value of that secret.

It prints only the certificate's SHA-1 and the designated requirement it gives,
never the key or the password. Make it once and keep it for good: a new
certificate changes the requirement, and every Mac loses its grants once more.
"""
from __future__ import annotations

import argparse
import base64
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
import tempfile

#: tauri.conf.json ``identifier``.
BUNDLE_ID = "io.github.muxigame.agentnexus"
# A standalone frozen helper otherwise gets a linker/packager-dependent signing identifier.
# Do not use the parent identifier for helpers: each process needs its own stable identity.
RUNTIME_IDS = {
    "core/anx": BUNDLE_ID + ".core",
    "builtins/device/bin/anx-device": BUNDLE_ID + ".device",
}
COMMON_NAME = "Agent Nexus Self-Signed Code Signing"
DAYS = 3650
P12_NAME = "agent-nexus-selfsign.p12"
P12_ENV_NAME = "MACOS_SELFSIGN_P12"
PASSWORD_ENV_NAME = "MACOS_SELFSIGN_PASSWORD"

#: A leaf code-signing certificate: what codesign needs, nothing more.
OPENSSL_CONFIG = f"""\
[req]
distinguished_name = dn
prompt = no
x509_extensions = codesign

[dn]
CN = {COMMON_NAME}

[codesign]
basicConstraints = critical, CA:FALSE
keyUsage = critical, digitalSignature
extendedKeyUsage = critical, codeSigning
subjectKeyIdentifier = hash
"""


def openssl(*args, env=None, binary="openssl"):
    """Run openssl; on failure raise with its stderr (it never echoes a ``env:`` password)."""
    result = subprocess.run([binary, *args], capture_output=True, text=True, env=env)
    if result.returncode != 0:
        raise RuntimeError(f"openssl {args[0]} failed: {result.stderr.strip()}")
    return result.stdout


def write_private(path, data):
    """Create ``path`` readable only by its owner; never overwrite (losing the old key loses the grants)."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "wb") as handle:
        handle.write(data)


def fingerprint(cert, binary="openssl"):
    """The certificate's SHA-1, 40 upper-case hex digits (what ``certificate leaf = H"..."`` names)."""
    text = openssl("x509", "-in", str(cert), "-noout", "-fingerprint", "-sha1", binary=binary)
    return text.strip().split("=", 1)[1].replace(":", "").upper()


def requirement(sha1):
    """The designated requirement codesign gives a bundle signed with this certificate."""
    return f'identifier "{BUNDLE_ID}" and certificate leaf = H"{sha1.lower()}"'


def make(out, binary="openssl"):
    """Write the three files into the new folder ``out``; return the certificate's SHA-1."""
    out = Path(out).expanduser()
    out.mkdir(parents=True, exist_ok=False, mode=0o700)
    password = secrets.token_urlsafe(32)
    with tempfile.TemporaryDirectory() as scratch:
        work = Path(scratch)
        (work / "openssl.cnf").write_text(OPENSSL_CONFIG, encoding="utf-8")
        key, cert = work / "key.pem", work / "cert.pem"
        openssl("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-sha256", "-days", str(DAYS),
                "-config", str(work / "openssl.cnf"), "-keyout", str(key), "-out", str(cert), binary=binary)
        env = dict(os.environ, ANX_SELFSIGN_PASSWORD=password)
        # SHA1-3DES and a SHA-1 MAC: macOS's `security import` cannot read OpenSSL 3's default
        # AES/PBKDF2 PKCS#12 (it fails with "MAC verification failed").
        openssl("pkcs12", "-export", "-inkey", str(key), "-in", str(cert), "-name", COMMON_NAME,
                "-certpbe", "PBE-SHA1-3DES", "-keypbe", "PBE-SHA1-3DES", "-macalg", "sha1",
                "-out", str(work / P12_NAME), "-passout", "env:ANX_SELFSIGN_PASSWORD", env=env, binary=binary)
        sha1 = fingerprint(cert, binary)
        data = (work / P12_NAME).read_bytes()
    write_private(out / P12_NAME, data)
    write_private(out / f"{P12_ENV_NAME}.txt", base64.b64encode(data))
    write_private(out / f"{PASSWORD_ENV_NAME}.txt", password.encode("ascii"))
    return sha1


def main(argv=None):
    parser = argparse.ArgumentParser(description="Make the self-signed macOS code-signing certificate (once).")
    parser.add_argument("--out", type=Path, required=True, help="new folder for the .p12 and the two secret values")
    parser.add_argument("--openssl", default="openssl", help="openssl binary")
    args = parser.parse_args(argv)
    if shutil.which(args.openssl) is None:
        parser.error(f"{args.openssl} not found")
    if args.out.expanduser().exists():
        parser.error(f"{args.out} already exists; never replace the certificate (see the module docstring)")
    sha1 = make(args.out, args.openssl)
    out = args.out.expanduser()
    print(f"certificate SHA-1: {sha1}")
    print(f"designated requirement: {requirement(sha1)}")
    print(f"secret {P12_ENV_NAME}: contents of {out / (P12_ENV_NAME + '.txt')}")
    print(f"secret {PASSWORD_ENV_NAME}: contents of {out / (PASSWORD_ENV_NAME + '.txt')}")
    print(f"e.g. gh secret set {P12_ENV_NAME} < {out / (P12_ENV_NAME + '.txt')}")
    print(f"     gh secret set {PASSWORD_ENV_NAME} < {out / (PASSWORD_ENV_NAME + '.txt')}")
    print(f"back up {out / P12_NAME} and the password offline; then delete the two .txt files")
    return 0


if __name__ == "__main__":
    sys.exit(main())
