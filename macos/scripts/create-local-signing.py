#!/usr/bin/env python3
"""Prepare a SudoAI-only local signing identity. Mutations require --create.

Run only after explicit authorization to create/import a persistent private
signing key. No system trust, unrelated ACL or existing credential is changed.
The private key is transient in a private temporary directory, then retained
only in the user's login Keychain with codesign as its trusted key client.
"""

import argparse
import datetime
import hashlib
import json
import os
import secrets
import shutil
import subprocess
import tempfile
from pathlib import Path


def run(args, **kwargs):
    try:
        result = subprocess.run(
            args, capture_output=True, timeout=30, check=False, **kwargs
        )
    except subprocess.TimeoutExpired:
        # TimeoutExpired includes argv; import argv contains an ephemeral secret.
        raise RuntimeError(f"Signing setup timed out at {Path(args[0]).name}") from None
    if result.returncode:
        # Never print raw command arguments/output: import arguments include a
        # random one-use export password, and private diagnostics stay private.
        raise RuntimeError(
            f"Signing setup failed at {Path(args[0]).name}; exit {result.returncode}"
        )
    return result.stdout


def create():
    root = Path(__file__).resolve().parents[1]
    pin = root / ".cache/signing/identity.json"
    keychain = Path.home() / "Library/Keychains/login.keychain-db"
    label = "SudoAI Local Signing"
    openssl = (
        "/usr/bin/openssl"
        if Path("/usr/bin/openssl").is_file()
        else shutil.which("openssl")
    )
    if not openssl or not keychain.is_file() or pin.exists():
        raise RuntimeError(
            "Require OpenSSL/login Keychain and no existing identity pin"
        )
    existing = subprocess.run(
        ["/usr/bin/security", "find-certificate", "-c", label, str(keychain)],
        capture_output=True,
        timeout=10,
        check=False,
    )
    if existing.returncode == 0:
        raise RuntimeError(
            "Existing SudoAI certificate needs inspection; refusing replacement"
        )
    prior = os.umask(0o077)
    try:
        with tempfile.TemporaryDirectory(
            prefix="sudoai-signing-", dir="/private/tmp"
        ) as folder:
            temp = Path(folder)
            key, cert, p12 = (
                temp / "identity.key",
                temp / "identity.pem",
                temp / "identity.p12",
            )
            config = temp / "certificate.cnf"
            config.write_text(
                "[req]\ndistinguished_name=dn\nx509_extensions=signing\nprompt=no\n[dn]\nCN=SudoAI Local Signing\n[signing]\nbasicConstraints=critical,CA:FALSE\nkeyUsage=critical,digitalSignature\nextendedKeyUsage=critical,codeSigning\nsubjectKeyIdentifier=hash\n"
            )
            run(
                [
                    openssl,
                    "req",
                    "-new",
                    "-x509",
                    "-newkey",
                    "rsa:3072",
                    "-nodes",
                    "-days",
                    "3650",
                    "-config",
                    str(config),
                    "-keyout",
                    str(key),
                    "-out",
                    str(cert),
                ]
            )
            password = secrets.token_urlsafe(40)
            env = dict(os.environ)
            env["SUDOAI_EXPORT_PASSWORD"] = password
            run(
                [
                    openssl,
                    "pkcs12",
                    "-export",
                    "-inkey",
                    str(key),
                    "-in",
                    str(cert),
                    "-name",
                    label,
                    "-out",
                    str(p12),
                    "-passout",
                    "env:SUDOAI_EXPORT_PASSWORD",
                ],
                env=env,
            )
            run(
                [
                    "/usr/bin/security",
                    "import",
                    str(p12),
                    "-k",
                    str(keychain),
                    "-P",
                    password,
                    "-T",
                    "/usr/bin/codesign",
                ]
            )
            password = None
            env.pop("SUDOAI_EXPORT_PASSWORD", None)
            der = run([openssl, "x509", "-in", str(cert), "-outform", "DER"])
            sha1 = hashlib.sha1(der, usedforsecurity=False).hexdigest().upper()
            pin.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
            (pin.parent / "certificate.der").write_bytes(der)
            receipt = {
                "label": label,
                "certificate_sha1": sha1,
                "certificate_sha256": hashlib.sha256(der).hexdigest(),
                "keychain": str(keychain),
                "created_at_utc": datetime.datetime.now(datetime.UTC).isoformat(),
                "private_key_location": "login Keychain only",
                "trusted_key_client": "/usr/bin/codesign",
                "system_trust_changed": False,
            }
            # Pin immediately after import so an interrupted probe cannot lead
            # to inadvertently generating another identity on the next run.
            pin.write_text(json.dumps(receipt, indent=2) + "\n")
            run(
                ["/usr/bin/xcrun", "clang", "-x", "c", "-", "-o", str(temp / "probe")],
                input=b"int main(void) { return 0; }\n",
            )
            run(
                [
                    "/usr/bin/codesign",
                    "--force",
                    "--sign",
                    sha1,
                    "--keychain",
                    str(keychain),
                    "--timestamp=none",
                    "--identifier",
                    "com.majjix.sudoai.signing-probe",
                    str(temp / "probe"),
                ]
            )
            run(["/usr/bin/codesign", "--verify", "--strict", str(temp / "probe")])
            receipt["signing_probe_verified"] = True
            pin.write_text(json.dumps(receipt, indent=2) + "\n")
            print(
                json.dumps(
                    {
                        "identity_created": True,
                        "signing_probe_verified": True,
                        "certificate_sha1": sha1,
                        "system_trust_changed": False,
                    }
                )
            )
    finally:
        os.umask(prior)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--create",
        action="store_true",
        help="Explicitly approved private-key creation/import",
    )
    args = parser.parse_args()
    if args.create:
        create()
    else:
        print(
            "Plan only: create SudoAI Local Signing; protect private key in login Keychain; trust codesign only; change no system trust. Nothing created/imported."
        )
