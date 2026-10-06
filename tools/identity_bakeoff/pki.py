"""A throwaway certificate authority, and one server certificate for every mocked hostname.

The candidates are made to talk to a mock by resolving the real provider hostnames to it (a
network alias), so the mock has to present a certificate for those names — and each
candidate has to trust the authority that signed it. Nothing is installed system-wide: the
authority's PEM is mounted into the candidate's container and named by the runtime's own
trust-store variable.
"""

from __future__ import annotations

import datetime as dt
import ipaddress
import time
from pathlib import Path
from typing import Final

import jwt
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

CA_FILE: Final = "ca.pem"
SERVER_CERT_FILE: Final = "server.pem"
SERVER_KEY_FILE: Final = "server.key"

APPLE_PRIVATE_KEY_FILE: Final = "apple_team_key.pem"
APPLE_PUBLIC_KEY_FILE: Final = "apple_team_public.pem"
APPLE_TEAM_ID: Final = "TEAM123456"
APPLE_KEY_ID: Final = "KEY1234567"

_VALID_DAYS: Final = 3


def _name(common_name: str) -> x509.Name:
    return x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, common_name)])


def write_authority_and_server(directory: Path, hostnames: list[str]) -> None:
    """Write `ca.pem`, `server.pem` (leaf then CA) and `server.key` into `directory`."""
    directory.mkdir(parents=True, exist_ok=True)
    now = dt.datetime.now(dt.UTC)

    ca_key = ec.generate_private_key(ec.SECP256R1())
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(_name("Eulen identity bake-off CA"))
        .issuer_name(_name("Eulen identity bake-off CA"))
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=_VALID_DAYS))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(ca_key.public_key()), critical=False
        )
        .add_extension(
            x509.KeyUsage(
                digital_signature=True,
                key_cert_sign=True,
                crl_sign=True,
                content_commitment=False,
                key_encipherment=False,
                data_encipherment=False,
                key_agreement=False,
                encipher_only=False,
                decipher_only=False,
            ),
            critical=True,
        )
        .sign(ca_key, hashes.SHA256())
    )

    server_key = ec.generate_private_key(ec.SECP256R1())
    sans: list[x509.GeneralName] = [x509.DNSName(host) for host in hostnames]
    sans.append(x509.IPAddress(ipaddress.ip_address("127.0.0.1")))
    server_cert = (
        x509.CertificateBuilder()
        .subject_name(_name(hostnames[0]))
        .issuer_name(ca_cert.subject)
        .public_key(server_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - dt.timedelta(minutes=5))
        .not_valid_after(now + dt.timedelta(days=_VALID_DAYS))
        .add_extension(x509.SubjectAlternativeName(sans), critical=False)
        .add_extension(
            x509.SubjectKeyIdentifier.from_public_key(server_key.public_key()), critical=False
        )
        .add_extension(
            x509.AuthorityKeyIdentifier.from_issuer_public_key(ca_key.public_key()),
            critical=False,
        )
        .add_extension(x509.BasicConstraints(ca=False, path_length=None), critical=True)
        .add_extension(
            x509.ExtendedKeyUsage([x509.oid.ExtendedKeyUsageOID.SERVER_AUTH]), critical=False
        )
        .sign(ca_key, hashes.SHA256())
    )

    ca_pem = ca_cert.public_bytes(serialization.Encoding.PEM)
    (directory / CA_FILE).write_bytes(ca_pem)
    (directory / SERVER_CERT_FILE).write_bytes(
        server_cert.public_bytes(serialization.Encoding.PEM) + ca_pem
    )
    (directory / SERVER_KEY_FILE).write_bytes(
        server_key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    for name in (CA_FILE, SERVER_CERT_FILE, SERVER_KEY_FILE):
        # Containers run as other users and must be able to read the mounted files.
        (directory / name).chmod(0o644)
    directory.chmod(0o755)


def write_apple_team_key(directory: Path) -> None:
    """Write the ES256 key Sign in with Apple's client secret is signed with (PKCS#8 and public)."""
    key = ec.generate_private_key(ec.SECP256R1())
    (directory / APPLE_PRIVATE_KEY_FILE).write_bytes(
        key.private_bytes(
            serialization.Encoding.PEM,
            serialization.PrivateFormat.PKCS8,
            serialization.NoEncryption(),
        )
    )
    (directory / APPLE_PUBLIC_KEY_FILE).write_bytes(
        key.public_key().public_bytes(
            serialization.Encoding.PEM, serialization.PublicFormat.SubjectPublicKeyInfo
        )
    )
    for name in (APPLE_PRIVATE_KEY_FILE, APPLE_PUBLIC_KEY_FILE):
        (directory / name).chmod(0o644)


def apple_client_secret(directory: Path, client_id: str) -> str:
    """The pre-generated client secret a candidate that does not mint its own needs.

    Apple's "secret" is a JWT, valid for at most six months, signed with the team's key
    (`developer.apple.com/documentation/sign_in_with_apple/generate_and_validate_tokens`).
    """
    now = int(time.time())
    return jwt.encode(
        {
            "iss": APPLE_TEAM_ID,
            "iat": now,
            "exp": now + 86400 * 150,
            "aud": "https://appleid.apple.com",
            "sub": client_id,
        },
        (directory / APPLE_PRIVATE_KEY_FILE).read_bytes(),
        algorithm="ES256",
        headers={"kid": APPLE_KEY_ID},
    )
