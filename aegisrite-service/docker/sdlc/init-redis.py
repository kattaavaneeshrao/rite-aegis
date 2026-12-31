"""Gets the volumes of the SDLC service's Redis ready (compose service sdlc-redis-init).

    init-redis.py <CA folder> <server folder> <data folder>

Makes Redis's certificate, once: ca.pem in the first folder, for the clients, and redis.pem and redis.key in the
second, for Redis alone. The CA's own key is not kept. Files already there are left as they are; if only some
are, it stops. Then gives the server and data folders to Redis's user: a new volume is not always its own.
"""

import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import ExtendedKeyUsageOID, NameOID

HOST = "sdlc-redis"
REDIS_USER, REDIS_GROUP = 999, 1000  # in the redis:7-alpine image
VALID = timedelta(days=3650)


def name(text: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, text)])


def usage(*, ca: bool) -> x509.KeyUsage:
    return x509.KeyUsage(
        digital_signature=not ca,
        key_cert_sign=ca,
        crl_sign=ca,
        content_commitment=False,
        key_encipherment=False,
        data_encipherment=False,
        key_agreement=False,
        encipher_only=False,
        decipher_only=False,
    )


def write(path: Path, data: bytes, mode: int) -> None:
    """Under another name first, so a stop half-way never leaves half a file under the real one."""
    part = path.with_suffix(".part")
    part.unlink(missing_ok=True)
    with os.fdopen(os.open(part, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode), "wb") as file:
        file.write(data)
    part.chmod(mode)
    part.replace(path)


def give_to_redis(folder: Path) -> None:
    for path in (folder, *folder.rglob("*")):
        os.chown(path, REDIS_USER, REDIS_GROUP, follow_symlinks=False)


def make_certificate(ca_dir: Path, server_dir: Path) -> int:
    ca_file, cert_file, key_file = ca_dir / "ca.pem", server_dir / "redis.pem", server_dir / "redis.key"
    there = [file.exists() for file in (ca_file, cert_file, key_file)]
    if all(there):
        print("The SDLC Redis certificate is there already")
        return 0
    if any(there):
        print("Only part of the SDLC Redis certificate is there: remove its two volumes", file=sys.stderr)
        return 1

    start = datetime.now(UTC) - timedelta(hours=1)
    ca_key, key = ec.generate_private_key(ec.SECP256R1()), ec.generate_private_key(ec.SECP256R1())
    ca_name = name("Aegis SDLC Redis CA")

    def certificate(subject: x509.Name, public_key: ec.EllipticCurvePublicKey) -> x509.CertificateBuilder:
        return (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(ca_name)
            .public_key(public_key)
            .serial_number(x509.random_serial_number())
            .not_valid_before(start)
            .not_valid_after(start + VALID)
            .add_extension(x509.SubjectKeyIdentifier.from_public_key(public_key), critical=False)
            .add_extension(
                x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()), critical=False
            )
        )

    ca = (
        certificate(ca_name, ca_key.public_key())
        .add_extension(x509.BasicConstraints(ca=True, path_length=0), critical=True)
        .add_extension(usage(ca=True), critical=True)
        .sign(ca_key, hashes.SHA256())
    )
    server = (
        certificate(name(HOST), key.public_key())
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(usage(ca=False), critical=True)
        .add_extension(x509.ExtendedKeyUsage([ExtendedKeyUsageOID.SERVER_AUTH]), critical=False)
        .add_extension(x509.SubjectAlternativeName([x509.DNSName(HOST)]), critical=False)
        .sign(ca_key, hashes.SHA256())
    )
    pem = serialization.Encoding.PEM
    private = key.private_bytes(pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    write(key_file, private, 0o600)
    write(cert_file, server.public_bytes(pem), 0o644)
    write(ca_file, ca.public_bytes(pem), 0o644)
    print(f"Made the SDLC Redis certificate, valid to {start + VALID:%d %b %Y}")
    return 0


def main(ca_dir: Path, server_dir: Path, data_dir: Path) -> int:
    failed = make_certificate(ca_dir, server_dir)
    if not failed:
        give_to_redis(server_dir)
        give_to_redis(data_dir)
    return failed


if __name__ == "__main__":
    sys.exit(main(*(Path(folder) for folder in sys.argv[1:4])))
