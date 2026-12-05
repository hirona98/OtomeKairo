from __future__ import annotations

import ipaddress
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path


SELF_SIGNED_CERT_VALIDITY_DAYS = 3650


def resolve_or_create_tls_files(
    *,
    cert_file: str | None,
    key_file: str | None,
    default_tls_dir: Path,
) -> tuple[Path, Path, bool]:
    """TLS 証明書と秘密鍵のパスを解決する。

    - 両方指定: 指定ファイルをそのまま返す（欠落時は自動生成へフォールバックせず失敗）。
    - 片方のみ指定: 明示的に失敗。
    - 両方未指定: default_tls_dir の cert.pem / key.pem を使い、両方未作成の初回のみ自己署名証明書を生成する。
      片方だけ存在する不整合状態は暗黙上書きせず失敗する。
    """
    cert_value = cert_file.strip() if isinstance(cert_file, str) else ""
    key_value = key_file.strip() if isinstance(key_file, str) else ""

    if bool(cert_value) != bool(key_value):
        raise ValueError(
            "OTOMEKAIRO_TLS_CERT_FILE and OTOMEKAIRO_TLS_KEY_FILE must both be set or both be omitted."
        )

    if cert_value and key_value:
        cert_path = Path(cert_value)
        key_path = Path(key_value)
        if not cert_path.is_file():
            raise FileNotFoundError(f"TLS certificate file does not exist: {cert_path}")
        if not key_path.is_file():
            raise FileNotFoundError(f"TLS private key file does not exist: {key_path}")
        return cert_path, key_path, False

    cert_path = default_tls_dir / "cert.pem"
    key_path = default_tls_dir / "key.pem"
    cert_exists = cert_path.exists()
    key_exists = key_path.exists()

    if cert_exists and key_exists:
        if not cert_path.is_file() or not key_path.is_file():
            raise RuntimeError(
                f"TLS paths in {default_tls_dir} must be regular files: {cert_path}, {key_path}"
            )
        return cert_path, key_path, False

    if cert_exists != key_exists:
        raise RuntimeError(
            f"Incomplete TLS certificate pair in {default_tls_dir}: "
            "both cert.pem and key.pem must exist or both must be absent."
        )

    generate_self_signed_certificate(cert_path=cert_path, key_path=key_path)
    return cert_path, key_path, True


def generate_self_signed_certificate(
    *,
    cert_path: Path,
    key_path: Path,
    validity_days: int = SELF_SIGNED_CERT_VALIDITY_DAYS,
) -> None:
    """ローカル開発・ポータブル実行用の自己署名 TLS 証明書ペアを生成する。"""
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import rsa
    from cryptography.x509.oid import NameOID

    private_key = rsa.generate_private_key(
        public_exponent=65537,
        key_size=2048,
    )
    subject = issuer = x509.Name(
        [
            x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1"),
        ]
    )
    now = datetime.now(timezone.utc)
    certificate = (
        x509.CertificateBuilder()
        .subject_name(subject)
        .issuer_name(issuer)
        .public_key(private_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=validity_days))
        .add_extension(
            x509.SubjectAlternativeName(
                [
                    x509.DNSName("localhost"),
                    x509.IPAddress(ipaddress.IPv4Address("127.0.0.1")),
                    x509.IPAddress(ipaddress.IPv6Address("::1")),
                ]
            ),
            critical=False,
        )
        .add_extension(
            x509.BasicConstraints(ca=False, path_length=None),
            critical=True,
        )
        .sign(private_key, hashes.SHA256())
    )

    cert_pem = certificate.public_bytes(serialization.Encoding.PEM)
    key_pem = private_key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.TraditionalOpenSSL,
        encryption_algorithm=serialization.NoEncryption(),
    )

    cert_path.parent.mkdir(parents=True, exist_ok=True)
    key_path.parent.mkdir(parents=True, exist_ok=True)
    key_path.write_bytes(key_pem)
    if os.name != "nt":
        os.chmod(key_path, 0o600)
    cert_path.write_bytes(cert_pem)
