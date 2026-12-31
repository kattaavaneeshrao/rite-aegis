"""Throwaway keys, the GitHub CA certificate and the gateway's repository allow-list for the e2e stack (into e2e/.keys). Idempotent."""
import json
import subprocess
from pathlib import Path

from cryptography.hazmat.primitives import serialization as s
from cryptography.hazmat.primitives.asymmetric import ed25519, rsa

d = Path(".keys")
d.mkdir(exist_ok=True)
if not (d / "sdlc-signing.pem").exists():
    for name in ("sdlc-signing", "public-api", "aegis"):
        (d / f"{name}.pem").write_bytes(ed25519.Ed25519PrivateKey.generate().private_bytes(s.Encoding.PEM, s.PrivateFormat.PKCS8, s.NoEncryption()))
    (d / "github-app.pem").write_bytes(rsa.generate_private_key(65537, 2048).private_bytes(s.Encoding.PEM, s.PrivateFormat.PKCS8, s.NoEncryption()))
    (d / "repositories.json").write_text(json.dumps({"aegis": ["github.com/acme/shop-totals"]}))
    subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "30", "-subj", "/CN=github.com",
                    "-addext", "subjectAltName=DNS:github.com", "-addext", "basicConstraints=critical,CA:TRUE",
                    "-keyout", str(d / "github.key"), "-out", str(d / "github.crt")], check=True, capture_output=True)
