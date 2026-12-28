"""SSL and CA certificate configuration utilities for RBI Source Monitor.

Provides centralized management of SSL/TLS certificate verification:
1. Uses standard Mozilla CA bundle (certifi) enhanced with Windows OS Certificate Store certs.
2. Refreshes the combined CA bundle whenever certifi is updated.
3. Supports explicit ENTERPRISE_CA_BUNDLE, REQUESTS_CA_BUNDLE, SSL_CERT_FILE, and CUSTOM_CA_BUNDLE.
4. Supports RFC 5280 AIA (caIssuers) intermediate certificate completion strictly chained to a trusted Root CA.
5. Keeps TLS certificate verification strictly enabled across all HTTP requests (never verify=False).
"""

from __future__ import annotations

import hashlib
import logging
import os
import socket
import ssl
from pathlib import Path
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlparse

import certifi
import requests

logger = logging.getLogger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_BUNDLE_PATH = PROJECT_ROOT / "config" / "certs" / "ca_bundle.pem"
AIA_CACHE_DIR = PROJECT_ROOT / "config" / "certs" / "aia_cache"


def _certifi_is_newer(bundle_path: Path) -> bool:
    """Return True if certifi's CA bundle is newer than our cached combined bundle."""
    try:
        certifi_path = Path(certifi.where())
        if not certifi_path.exists():
            return False
        if not bundle_path.exists():
            return True
        return certifi_path.stat().st_mtime > bundle_path.stat().st_mtime
    except Exception:
        return False


def _ensure_ca_bundle_exists(bundle_path: Path, force_refresh: bool = False) -> Path:
    """Ensure the combined CA certificate bundle exists and stays synchronized with certifi."""
    if (
        not force_refresh
        and bundle_path.exists()
        and bundle_path.stat().st_size > 10000
        and not _certifi_is_newer(bundle_path)
    ):
        return bundle_path

    bundle_path.parent.mkdir(parents=True, exist_ok=True)
    logger.info("Generating comprehensive CA bundle at %s...", bundle_path)

    # 1. Start with certifi base bundle
    try:
        with open(certifi.where(), "r", encoding="utf-8") as f:
            content = f.read()
    except Exception as exc:
        logger.warning("Could not read certifi bundle: %s", exc)
        content = ""

    # 2. Add Windows System Root & Intermediate CA certificates if on Windows
    if hasattr(ssl, "enum_certificates"):
        for store in ("ROOT", "CA"):
            try:
                for cert_bytes, encoding, _ in ssl.enum_certificates(store):
                    if encoding == "x509_asn":
                        try:
                            pem = ssl.DER_cert_to_PEM_cert(cert_bytes)
                            if pem not in content:
                                content += f"\n# Windows {store} Store Certificate\n{pem}\n"
                        except Exception:
                            pass
            except Exception as exc:
                logger.debug("Could not read Windows certificate store %s: %s", store, exc)

    # 3. Check for any additional .crt / .cer / .pem files in config/certs/ and ENTERPRISE_CA_BUNDLE
    extra_sources: List[Path] = []
    certs_dir = bundle_path.parent
    if certs_dir.exists():
        for extra_cert_file in sorted(certs_dir.iterdir()):
            if extra_cert_file.name == bundle_path.name or extra_cert_file.is_dir():
                continue
            if extra_cert_file.suffix.lower() in (".pem", ".crt", ".cer"):
                extra_sources.append(extra_cert_file)

    ent_path = get_enterprise_ca_bundle_path()
    if ent_path:
        p_ent = Path(ent_path)
        if p_ent.exists() and p_ent.is_file() and p_ent not in extra_sources:
            extra_sources.append(p_ent)

    for extra_cert_file in extra_sources:
        try:
            raw_data = extra_cert_file.read_bytes()
            try:
                text = raw_data.decode("utf-8")
                if "-----BEGIN CERTIFICATE-----" in text:
                    for block in text.split("-----END CERTIFICATE-----"):
                        if "-----BEGIN CERTIFICATE-----" in block:
                            cert = (
                                block[block.find("-----BEGIN CERTIFICATE-----") :]
                                + "-----END CERTIFICATE-----\n"
                            )
                            if cert not in content:
                                content += f"\n# Custom CA: {extra_cert_file.name}\n{cert}\n"
                    continue
            except UnicodeDecodeError:
                pass
            pem = ssl.DER_cert_to_PEM_cert(raw_data)
            if pem not in content:
                content += f"\n# Custom CA: {extra_cert_file.name}\n{pem}\n"
        except Exception as exc:
            logger.debug("Could not parse extra cert %s: %s", extra_cert_file, exc)

    with open(bundle_path, "w", encoding="utf-8") as f:
        f.write(content)

    logger.info("Comprehensive CA bundle written (%d bytes).", len(content))
    return bundle_path


def get_enterprise_ca_bundle_path() -> Optional[str]:
    """Return an explicitly configured enterprise CA bundle path if present and readable."""
    candidates = [os.getenv("ENTERPRISE_CA_BUNDLE"), os.getenv("CUSTOM_CA_BUNDLE")]
    try:
        from config.settings import settings

        s_ent = getattr(settings, "enterprise_ca_bundle", None)
        if s_ent:
            candidates.insert(0, str(s_ent))
    except Exception:
        pass

    for raw in candidates:
        if not raw:
            continue
        p = Path(str(raw).strip()).expanduser().resolve()
        if p.exists() and p.is_file():
            return str(p)
        logger.warning("Configured enterprise CA bundle not found at %s", raw)
    return None


def configure_ssl_environment() -> str:
    """Ensure trusted CA bundle is initialized and set in environment variables."""
    bundle_str = get_ca_bundle_path()
    if bundle_str and os.path.isfile(bundle_str):
        if not os.getenv("REQUESTS_CA_BUNDLE"):
            os.environ["REQUESTS_CA_BUNDLE"] = bundle_str
        if not os.getenv("SSL_CERT_FILE"):
            os.environ["SSL_CERT_FILE"] = bundle_str
    return bundle_str


def get_ca_bundle_path() -> str:
    """Return the absolute filesystem path to the primary trusted CA bundle.

    Resolution Priority:
    1. REQUESTS_CA_BUNDLE environment variable
    2. SSL_CERT_FILE environment variable
    3. ENTERPRISE_CA_BUNDLE / CUSTOM_CA_BUNDLE environment variable
    4. Application-managed config/certs/ca_bundle.pem
    5. Fallback to certifi.where()
    """
    for env_var in ("REQUESTS_CA_BUNDLE", "SSL_CERT_FILE", "ENTERPRISE_CA_BUNDLE", "CUSTOM_CA_BUNDLE"):
        val = os.getenv(env_var)
        if val:
            p = Path(val).resolve()
            if p.exists() and p.is_file():
                return str(p)
            logger.warning("Environment variable %s set to %s, but file not found.", env_var, val)

    try:
        bundle_file = _ensure_ca_bundle_exists(DEFAULT_BUNDLE_PATH)
        if bundle_file.exists():
            resolved_path = str(bundle_file)
            if not os.getenv("REQUESTS_CA_BUNDLE"):
                os.environ["REQUESTS_CA_BUNDLE"] = resolved_path
            if not os.getenv("SSL_CERT_FILE"):
                os.environ["SSL_CERT_FILE"] = resolved_path
            return resolved_path
    except Exception as exc:
        logger.warning("Failed to initialize custom CA bundle: %s. Falling back to certifi.", exc)

    return certifi.where()


def get_trusted_retry_bundles(initial_verify: Optional[str] = None) -> List[Tuple[str, str]]:
    """Return ordered list of distinct trusted CA bundles for strict TLS retry.

    Returns:
        List of (label, file_path) pairs excluding whatever already ran initially.
    """
    bundles: List[Tuple[str, str]] = []
    seen_paths: set = set()
    if initial_verify and isinstance(initial_verify, str):
        try:
            seen_paths.add(str(Path(initial_verify).resolve()))
        except Exception:
            seen_paths.add(initial_verify)

    # 1. Fresh updated certifi CA bundle
    try:
        c_path = str(Path(certifi.where()).resolve())
        if os.path.isfile(c_path) and c_path not in seen_paths:
            bundles.append(("CERTIFI_CA_BUNDLE", c_path))
            seen_paths.add(c_path)
    except Exception:
        pass

    # 2. Explicitly configured enterprise CA bundle (combined with certifi if possible)
    ent_path = get_enterprise_ca_bundle_path()
    if ent_path:
        try:
            ent_resolved = str(Path(ent_path).resolve())
            if ent_resolved not in seen_paths:
                # Build combined certifi + enterprise bundle so public roots stay valid alongside internal proxy CA
                AIA_CACHE_DIR.mkdir(parents=True, exist_ok=True)
                ent_digest = hashlib.sha256(ent_resolved.encode("utf-8")).hexdigest()[:12]
                combined_ent = AIA_CACHE_DIR / f"certifi_plus_enterprise_{ent_digest}.pem"
                base_pem = ""
                try:
                    base_pem = Path(certifi.where()).read_text(encoding="utf-8")
                except Exception:
                    base_pem = ""
                ent_pem = Path(ent_resolved).read_text(encoding="utf-8", errors="replace")
                combined_content = f"{base_pem}\n# Enterprise CA Bundle ({ent_resolved})\n{ent_pem}\n"
                combined_ent.write_text(combined_content, encoding="utf-8")
                bundles.append(("ENTERPRISE_CA_BUNDLE", str(combined_ent)))
                seen_paths.add(ent_resolved)
                seen_paths.add(str(combined_ent.resolve()))
        except Exception as exc:
            logger.debug("Could not prepare combined enterprise CA bundle: %s", exc)

    return bundles


def is_ssl_certificate_verification_error(exc: Optional[Exception]) -> bool:
    """Return True if the exception represents an SSL/TLS certificate verification failure."""
    if exc is None:
        return False
    cls_name = type(exc).__name__
    if "SSLCertVerificationError" in cls_name or "SSLError" in cls_name or "SSLCertificateVerificationFailure" in cls_name:
        return True
    msg = str(exc).lower()
    return any(
        marker in msg
        for marker in (
            "certificate verify failed",
            "unable to get local issuer certificate",
            "self signed certificate",
            "self-signed certificate",
            "sslcertverificationerror",
            "ssl_certificate_failure",
            "unable to verify the first certificate",
            "err_cert_",
            "sec_e_untrusted_root",
        )
    )


def extract_ssl_error_message(exc: Optional[Exception]) -> str:
    """Extract a concise, informative TLS certificate error description without secrets."""
    if exc is None:
        return "SSL certificate verification failed"
    raw = str(exc).strip()
    if "CERTIFICATE_VERIFY_FAILED" in raw:
        idx = raw.find("CERTIFICATE_VERIFY_FAILED")
        snippet = raw[idx : idx + 220].strip()
        return f"CERTIFICATE_VERIFY_FAILED: {snippet}" if not snippet.startswith("CERTIFICATE_VERIFY_FAILED") else snippet
    return raw[:260]


def _extract_aia_ca_issuers_from_der(cert_der: bytes) -> Tuple[List[str], str]:
    """Extract RFC 5280 AuthorityInformationAccess caIssuers HTTP URLs and cert fingerprint."""
    from cryptography import x509
    from cryptography.hazmat.backends import default_backend

    cert = x509.load_der_x509_certificate(cert_der, default_backend())
    fp = hashlib.sha256(cert_der).hexdigest()[:16]
    aia_urls: List[str] = []
    try:
        aia_ext = cert.extensions.get_extension_for_oid(x509.oid.ExtensionOID.AUTHORITY_INFORMATION_ACCESS).value
        for desc in aia_ext:
            if desc.access_method == x509.oid.AuthorityInformationAccessOID.CA_ISSUERS:
                loc = getattr(desc.access_location, "value", "")
                if isinstance(loc, str) and loc.lower().startswith(("http://", "https://")):
                    aia_urls.append(loc.strip())
    except Exception:
        pass
    return aia_urls, fp


def _parse_ca_certificate_to_pem(raw_bytes: bytes) -> Tuple[Optional[str], List[str]]:
    """Parse DER or PEM intermediate CA bytes, verify BasicConstraints.ca=True, and return (pem, next_aia_urls)."""
    from cryptography import x509
    from cryptography.hazmat.backends import default_backend
    from cryptography.hazmat.primitives import serialization

    cert = None
    if b"-----BEGIN CERTIFICATE-----" in raw_bytes:
        cert = x509.load_pem_x509_certificate(raw_bytes, default_backend())
    else:
        cert = x509.load_der_x509_certificate(raw_bytes, default_backend())

    try:
        bc = cert.extensions.get_extension_for_oid(x509.oid.ExtensionOID.BASIC_CONSTRAINTS).value
        if not getattr(bc, "ca", False):
            return None, []
    except Exception:
        return None, []

    pem = cert.public_bytes(serialization.Encoding.PEM).decode("utf-8")
    next_aia: List[str] = []
    try:
        aia_ext = cert.extensions.get_extension_for_oid(x509.oid.ExtensionOID.AUTHORITY_INFORMATION_ACCESS).value
        for desc in aia_ext:
            if desc.access_method == x509.oid.AuthorityInformationAccessOID.CA_ISSUERS:
                loc = getattr(desc.access_location, "value", "")
                if isinstance(loc, str) and loc.lower().startswith(("http://", "https://")):
                    next_aia.append(loc.strip())
    except Exception:
        pass
    return pem, next_aia


def resolve_aia_intermediate_bundle(
    url: str,
    base_bundle_path: str,
    timeout: float = 8.0,
) -> Optional[str]:
    """Resolve missing intermediate CA certificate(s) declared in the peer's RFC 5280 AIA extension.

    Security invariants:
    - Does NOT trust or accept the leaf certificate itself into the CA store.
    - Fetches ONLY intermediate CA certificates with BasicConstraints(ca=True) from SSRF-validated
      HTTP/HTTPS AIA caIssuers URLs (up to 3 hops).
    - Combines those intermediate CA certs strictly with trusted Root CAs in `base_bundle_path`.
    - OpenSSL still validates full chain integrity, root anchor trust, dates, signature, and SAN hostname.
      Self-signed, expired, wrong-hostname, or untrusted-root certificates continue to FAIL strictly.
    """
    try:
        parsed = urlparse(url)
        if parsed.scheme.lower() != "https" or not parsed.hostname:
            return None
        host = parsed.hostname
        port = parsed.port or 443

        from utils.security import validate_safe_url

        # Read-only peer leaf certificate inspection solely to read its AIA caIssuers URL(s).
        unverified_ctx = ssl._create_unverified_context()
        leaf_der: Optional[bytes] = None
        with socket.create_connection((host, port), timeout=min(timeout, 8.0)) as raw_sock:
            with unverified_ctx.wrap_socket(raw_sock, server_hostname=host) as tls_sock:
                leaf_der = tls_sock.getpeercert(binary_form=True)

        if not leaf_der:
            return None

        aia_queue, leaf_fp = _extract_aia_ca_issuers_from_der(leaf_der)
        if not aia_queue:
            return None

        base_resolved = str(Path(base_bundle_path).resolve())
        cache_key = hashlib.sha256(f"{host}:{port}:{leaf_fp}:{base_resolved}".encode("utf-8")).hexdigest()[:16]
        AIA_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        combined_bundle_path = AIA_CACHE_DIR / f"aia_chain_{cache_key}.pem"

        if combined_bundle_path.exists() and combined_bundle_path.stat().st_size > 10000:
            # Ensure base bundle isn't newer
            if combined_bundle_path.stat().st_mtime >= Path(base_resolved).stat().st_mtime:
                return str(combined_bundle_path)

        intermediate_pems: List[str] = []
        visited_aia: set = set()
        hops = 0
        while aia_queue and hops < 3:
            aia_url = aia_queue.pop(0)
            if aia_url in visited_aia:
                continue
            visited_aia.add(aia_url)
            hops += 1

            is_safe, sec_err = validate_safe_url(aia_url, resolve_dns=True)
            if not is_safe:
                logger.warning("Rejected unsafe AIA caIssuers URL %s: %s", aia_url, sec_err)
                continue

            try:
                resp = requests.get(
                    aia_url,
                    timeout=min(timeout, 8.0),
                    verify=base_resolved if aia_url.lower().startswith("https://") else True,
                    allow_redirects=False,
                    headers={"User-Agent": "Source-Monitor/1.0"},
                )
                if resp.status_code != 200 or not resp.content or len(resp.content) > 65536:
                    continue
                ca_pem, next_urls = _parse_ca_certificate_to_pem(resp.content)
                if ca_pem and ca_pem not in intermediate_pems:
                    intermediate_pems.append(ca_pem)
                    aia_queue.extend(next_urls)
            except Exception as aia_exc:
                logger.debug("Failed fetching AIA intermediate CA from %s: %s", aia_url, aia_exc)

        if not intermediate_pems:
            return None

        base_text = Path(base_resolved).read_text(encoding="utf-8")
        combined_text = (
            f"{base_text}\n# RFC 5280 AIA Intermediate CA(s) for {host}\n"
            + "\n".join(intermediate_pems)
            + "\n"
        )
        combined_bundle_path.write_text(combined_text, encoding="utf-8")
        logger.info(
            "Resolved %d intermediate CA certificate(s) via AIA for %s -> %s",
            len(intermediate_pems),
            host,
            combined_bundle_path,
        )
        return str(combined_bundle_path)
    except Exception as exc:
        logger.debug("AIA intermediate resolution skipped/failed for %s: %s", url, exc)
        return None


# Automatically initialize environment configuration on load
try:
    configure_ssl_environment()
except Exception:
    pass

__all__ = [
    "get_ca_bundle_path",
    "get_enterprise_ca_bundle_path",
    "get_trusted_retry_bundles",
    "configure_ssl_environment",
    "resolve_aia_intermediate_bundle",
    "is_ssl_certificate_verification_error",
    "extract_ssl_error_message",
    "DEFAULT_BUNDLE_PATH",
]
