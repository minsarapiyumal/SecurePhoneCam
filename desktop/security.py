"""
Zero-Trust cryptographic session manager for SecurePhoneCam.
- Generates a fresh ephemeral ECDSA P-256 TLS certificate per app launch.
- Generates a 256-bit one-time pairing token verified in constant time.
- Locks the session to a single paired phone; rejects any second device.
- Enforces private/loopback LAN IP addresses only (zero cloud / internet).
"""
from __future__ import annotations

import datetime
import hmac
import ipaddress
import os
import secrets
import socket
import ssl
import tempfile
from pathlib import Path

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID


def get_local_ip() -> str:
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as s:
            s.connect(("8.8.8.8", 80))
            return s.getsockname()[0]
    except OSError:
        return "127.0.0.1"


def is_local_address(ip_str: str) -> bool:
    """Strictly allow only RFC1918 private LAN or localhost addresses."""
    try:
        addr = ipaddress.ip_address(ip_str)
        return addr.is_private or addr.is_loopback
    except ValueError:
        return False


class SessionSecurity:
    def __init__(self, local_ip: str) -> None:
        self.local_ip = local_ip
        self._tmpdir = tempfile.TemporaryDirectory(prefix="securephonecam_")
        self.cert_path = Path(self._tmpdir.name) / "ephemeral_cert.pem"
        self.key_path = Path(self._tmpdir.name) / "ephemeral_key.pem"
        self.cert_fingerprint: str = ""
        self._pairing_token: str = ""
        self._paired_peer: str | None = None

        self._generate_ephemeral_cert()
        self.rotate_session_token()

    def _generate_ephemeral_cert(self) -> None:
        key = ec.generate_private_key(ec.SECP256R1())
        subject = issuer = x509.Name(
            [x509.NameAttribute(NameOID.COMMON_NAME, "SecurePhoneCam Local")]
        )
        now = datetime.datetime.now(datetime.timezone.utc)
        san_entries: list[x509.GeneralName] = [
            x509.DNSName("localhost"),
            x509.IPAddress(ipaddress.ip_address("127.0.0.1")),
        ]
        try:
            san_entries.append(x509.IPAddress(ipaddress.ip_address(self.local_ip)))
        except ValueError:
            pass

        cert = (
            x509.CertificateBuilder()
            .subject_name(subject)
            .issuer_name(issuer)
            .public_key(key.public_key())
            .serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(minutes=5))
            .not_valid_after(now + datetime.timedelta(hours=24))
            .add_extension(x509.SubjectAlternativeName(san_entries), critical=False)
            .sign(key, hashes.SHA256())
        )

        self.cert_fingerprint = cert.fingerprint(hashes.SHA256()).hex().upper()
        self.cert_path.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
        self.key_path.write_bytes(
            key.private_bytes(
                serialization.Encoding.PEM,
                serialization.PrivateFormat.PKCS8,
                serialization.NoEncryption(),
            )
        )
        try:
            os.chmod(self.key_path, 0o600)
        except OSError:
            pass

    def build_ssl_context(self) -> ssl.SSLContext:
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.minimum_version = ssl.TLSVersion.TLSv1_2
        ctx.load_cert_chain(str(self.cert_path), str(self.key_path))
        return ctx

    def rotate_session_token(self) -> str:
        """Issue a fresh 256-bit one-time pairing token and clear any paired lock."""
        self._pairing_token = secrets.token_urlsafe(32)
        self._paired_peer = None
        return self._pairing_token

    @property
    def pairing_token(self) -> str:
        return self._pairing_token

    @property
    def is_locked(self) -> bool:
        return self._paired_peer is not None

    @property
    def paired_peer(self) -> str | None:
        return self._paired_peer

    def short_fingerprint(self) -> str:
        """Human-verifiable 16-char fingerprint prefix (e.g., A1B2:C3D4:E5F6:7890)."""
        fp = self.cert_fingerprint[:16]
        return ":".join(fp[i : i + 4] for i in range(0, 16, 4))

    def verify_and_lock(self, presented_token: str, peer_ip: str) -> tuple[bool, str]:
        """Constant-time token check + strict single-device lock + LAN-only check."""
        if not is_local_address(peer_ip):
            return False, "Rejected non-local IP address"
        if self._paired_peer is not None:
            return False, "Session already locked to another paired phone"
        if not presented_token or not hmac.compare_digest(
            presented_token.strip(), self._pairing_token
        ):
            return False, "Invalid or expired pairing token"
        self._paired_peer = peer_ip
        return True, "Authorized"

    def cleanup(self) -> None:
        self._tmpdir.cleanup()
