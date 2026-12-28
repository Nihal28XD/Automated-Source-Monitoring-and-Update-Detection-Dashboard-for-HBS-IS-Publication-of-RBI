"""Security utilities: SSRF protection, private IP filtering, safe redirect validation, and resource limits."""

from __future__ import annotations

import ipaddress
import logging
import re
import socket
from typing import List, Optional, Set, Tuple
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

# Resource limits
DEFAULT_MAX_DOWNLOAD_SIZE_BYTES: int = 150 * 1024 * 1024  # 150 MiB


def get_max_download_size_bytes() -> int:
    """Return the configured maximum document download size in bytes (default 150 MiB)."""
    try:
        from config.settings import settings
        val = int(getattr(settings, "max_document_size_bytes", DEFAULT_MAX_DOWNLOAD_SIZE_BYTES))
        return val if val > 0 else DEFAULT_MAX_DOWNLOAD_SIZE_BYTES
    except Exception:
        return DEFAULT_MAX_DOWNLOAD_SIZE_BYTES


MAX_DOWNLOAD_SIZE_BYTES: int = get_max_download_size_bytes()
MAX_CRAWL_DEPTH: int = 2
MAX_PAGES_VISITED: int = 10
MAX_CANDIDATES_DISCOVERED: int = 100
DEFAULT_TIMEOUT_SECONDS: int = 15

# Reserved & private network ranges for SSRF mitigation
BLOCKED_IP_NETWORKS: List[ipaddress.IPv4Network | ipaddress.IPv6Network] = [
    ipaddress.ip_network("0.0.0.0/8"),          # Current network (only valid as source)
    ipaddress.ip_network("10.0.0.0/8"),         # RFC 1918 Private IPv4
    ipaddress.ip_network("100.64.0.0/10"),      # Shared Address Space (CGNAT)
    ipaddress.ip_network("127.0.0.0/8"),        # Loopback IPv4
    ipaddress.ip_network("169.254.0.0/16"),     # Link-Local / AWS Metadata (169.254.169.254)
    ipaddress.ip_network("172.16.0.0/12"),      # RFC 1918 Private IPv4
    ipaddress.ip_network("192.0.0.0/24"),       # IETF Protocol Assignments
    ipaddress.ip_network("192.0.2.0/24"),       # TEST-NET-1 documentation
    ipaddress.ip_network("192.168.0.0/16"),     # RFC 1918 Private IPv4
    ipaddress.ip_network("198.18.0.0/15"),      # Network benchmark testing
    ipaddress.ip_network("198.51.100.0/24"),    # TEST-NET-2 documentation
    ipaddress.ip_network("203.0.113.0/24"),     # TEST-NET-3 documentation
    ipaddress.ip_network("224.0.0.0/4"),        # Multicast
    ipaddress.ip_network("240.0.0.0/4"),        # Reserved / Future use
    ipaddress.ip_network("255.255.255.255/32"), # Broadcast
    # IPv6
    ipaddress.ip_network("::/128"),             # Unspecified
    ipaddress.ip_network("::1/128"),            # Loopback
    ipaddress.ip_network("::ffff:0:0/96"),      # IPv4-mapped IPv6
    ipaddress.ip_network("100::/64"),           # Discard prefix
    ipaddress.ip_network("2001:db8::/32"),      # Documentation
    ipaddress.ip_network("fc00::/7"),           # Unique Local Address (ULA)
    ipaddress.ip_network("fe80::/10"),          # Link-local unicast
    ipaddress.ip_network("ff00::/8"),           # Multicast
]

BLOCKED_HOSTNAMES: Set[str] = {
    "localhost",
    "localhost.localdomain",
    "ip6-localhost",
    "ip6-loopback",
    "metadata.google.internal",
    "169.254.169.254",
}


def is_ip_blocked(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    """Return True if an IP address belongs to any blocked private/reserved range."""
    for net in BLOCKED_IP_NETWORKS:
        if ip in net:
            return True
    return False


def validate_safe_url(url: str, resolve_dns: bool = True) -> Tuple[bool, Optional[str]]:
    """Validate a URL against SSRF vulnerabilities, illegal schemes, and loopback/private addresses.

    Returns:
        (is_safe, error_message): (True, None) if safe, otherwise (False, reason).
    """
    if not url or not isinstance(url, str):
        return False, "URL cannot be empty."

    cleaned_url = url.strip()
    try:
        parsed = urlparse(cleaned_url)
    except Exception as exc:
        return False, f"Malformed URL syntax: {exc}"

    if parsed.scheme.lower() not in ("http", "https"):
        return False, f"Unsupported scheme '{parsed.scheme}'. Only HTTP and HTTPS are permitted."

    host = parsed.hostname
    if not host:
        return False, "URL must include a valid hostname or IP address."

    host_lower = host.lower().strip(".")

    # Blocked hostnames / suffixes
    if host_lower in BLOCKED_HOSTNAMES:
        return False, f"Host '{host}' is prohibited (internal/loopback identifier)."

    if host_lower.endswith(".localhost") or host_lower.endswith(".local") or host_lower.endswith(".internal"):
        return False, f"Host '{host}' domain suffix is restricted to internal networks."

    # Direct IP literal check
    try:
        ip_obj = ipaddress.ip_address(host_lower)
        if is_ip_blocked(ip_obj):
            return False, f"Access to private/internal IP address '{ip_obj}' is blocked."
        return True, None
    except ValueError:
        # Host is a domain name, not an IP literal
        pass

    if not resolve_dns:
        return True, None

    # Allow standard RFC 2606 reserved documentation and test domains
    if any(
        host_lower == ex or host_lower.endswith("." + ex)
        for ex in ("example.com", "example.org", "example.net", "example.gov", "example.gov.in", "test")
    ):
        return True, None

    # DNS Resolution check (prevent DNS rebinding to private IPs)
    try:
        port = parsed.port or (443 if parsed.scheme.lower() == "https" else 80)
        addr_info = socket.getaddrinfo(host, port, proto=socket.IPPROTO_TCP)
        for family, _, _, _, sockaddr in addr_info:
            resolved_ip_str = sockaddr[0]
            try:
                resolved_ip = ipaddress.ip_address(resolved_ip_str)
                if is_ip_blocked(resolved_ip):
                    return False, f"Domain '{host}' resolves to restricted internal IP address '{resolved_ip}'."
            except ValueError:
                continue
    except socket.gaierror as dns_err:
        logger.debug("DNS resolution failed for '%s': %s", host, dns_err)
        return False, f"Failed to resolve host '{host}': DNS resolution error."
    except Exception as dns_exc:
        logger.debug("Host resolution check error for '%s': %s", host, dns_exc)
        return False, f"Host resolution failed for '{host}': {dns_exc}"

    return True, None


def check_download_size_limit(
    content_length: Optional[int | str],
    max_bytes: Optional[int] = None,
) -> Tuple[bool, Optional[str]]:
    """Verify that Content-Length header does not exceed maximum allowable download threshold."""
    if content_length is None:
        return True, None
    limit = max_bytes if max_bytes is not None else get_max_download_size_bytes()
    try:
        size = int(content_length)
        if size > limit:
            max_mb = limit // (1024 * 1024)
            actual_mb = round(size / (1024 * 1024), 2)
            return False, f"Payload size exceeds maximum allowable threshold ({actual_mb} MB > {max_mb} MB limit)."
        return True, None
    except (ValueError, TypeError):
        return True, None


_SENSITIVE_PATTERNS = (
    (re.compile(r"Bearer\s+[A-Za-z0-9\-_.=]+", re.IGNORECASE), "Bearer [REDACTED]"),
    (re.compile(r"ya29\.[A-Za-z0-9\-_.]+"), "[REDACTED]"),
    (re.compile(r"1//[A-Za-z0-9\-_]+"), "[REDACTED]"),
    (re.compile(r"GOCSPX-[A-Za-z0-9\-_]+"), "[REDACTED]"),
    (
        re.compile(
            r'(["\']?(?:access_token|refresh_token|client_secret|password|passwd|secret|token|authorization)["\']?\s*[:=]\s*["\']?)([^"\'&\s,}]+)',
            re.IGNORECASE,
        ),
        r"\1[REDACTED]",
    ),
    (re.compile(r"(https?://)([^:@\s]+):([^@\s]+)@", re.IGNORECASE), r"\1[REDACTED]@"),
)


_ENUM_READABLE_MAP = {
    "DISCOVERY_FAILED": "No matching publication found on the source page.",
    "NO_RELEVANT_PUBLICATION": "No matching publication found on the source page.",
    "NO_RELEVANT_PUBLICATION_FOUND": "No matching publication found on the source page.",
    "TARGET_NOT_FOUND": "No matching report found for the configured publication title.",
    "SECTION_NOT_FOUND": "Configured section was not found on the source page.",
    "REPORT_SECTION_NOT_FOUND": "Target report section heading was not found on the source page.",
    "REPORT_ROW_NOT_FOUND": "No report rows were found in the matched report section table.",
    "PUBLICATION_LINK_EXTRACTION_FAILED": "Could not extract publication links from the report section rows.",
    "DETAIL_PAGE_FAILED": "Failed to open or inspect the publication detail page.",
    "DOCUMENT_LINK_NOT_FOUND": "No downloadable document link was found on the publication detail page.",
    "INVALID_PDF": "Downloaded file is not a valid, readable PDF document.",
    "PUBLICATION_TITLE_MISMATCH": "Downloaded document title/content does not match the configured publication.",
    "PUBLICATION_MATCH_FAILED": "Discovered candidate publications did not match the configured publication title or keyword criteria.",
    "PUBLICATION_NOT_FOUND": "Target section was found, but no matching publication row was present.",
    "ACCESS_CHALLENGE": "Website presented a CAPTCHA or authentication challenge.",
    "PUBLICATION_VALIDATION_FAILED": "Downloaded document failed content validation checks.",
    "HASH_GENERATION_FAILED": "Failed to compute SHA-256 integrity hash from document bytes.",
    "EXPORT_CONTROL_NOT_READY": "Export/download option not found or not ready in the report viewer.",
    "VIEWER_NOT_READY": "Timed out waiting for the report viewer to load.",
    "DOWNLOAD_FAILED": "Document download failed or timed out.",
    "EMPTY_EXPORT_DOWNLOAD": "Export completed with an empty (0-byte) file.",
    "INVALID_ARTIFACT": "Downloaded document failed format or content validation.",
    "CANDIDATE_MISMATCH": "Downloaded document does not match the configured publication.",
    "PAGE_CLOSED_BEFORE_DOWNLOAD": "Report page closed before the document was acquired.",
    "POPUP_CLOSED_BEFORE_DOWNLOAD": "Report viewer closed before the document was acquired.",
    "CONTEXT_CLOSED": "Browser session closed before the document was acquired.",
    "BROWSER_DISCONNECTED": "Browser session disconnected during acquisition.",
    "BROWSER_CRASHED": "Browser session terminated unexpectedly during acquisition.",
    "ACQUISITION_FAILED": "Document acquisition could not be completed.",
    "ACCESS_RESTRICTED": "Access to the source was restricted (HTTP 401/403).",
    "SOURCE_UNAVAILABLE": "Source website or endpoint is currently unavailable.",
    "TECHNICAL_FAILURE": "An unexpected technical error occurred during monitoring.",
    "NEEDS_REVIEW": "Document acquired, but publication identity requires manual review.",
}


def sanitize_failure_reason(raw_error: Optional[str], status_val: Optional[str] = None) -> str:
    """Convert internal exception/error strings into a safe, human-readable dashboard message.

    Preserves the actual observed failure reason while stripping stack traces,
    file paths, tokens, credentials, and bare enum prefixes.
    """
    if not raw_error or not str(raw_error).strip():
        st_u = (status_val or "").strip().upper()
        return _ENUM_READABLE_MAP.get(st_u, "Monitoring check could not be completed.")

    text = str(raw_error).strip()

    # Strip multi-line Python tracebacks
    if "Traceback (most recent call last):" in text:
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        text = lines[-1] if lines else "Monitoring check failed."

    # Remove Windows/POSIX file path references like File "D:\...\foo.py", line 123
    text = re.sub(r'File\s+"[^"]+",\s*line\s*\d+(?:,\s*in\s*\S+)?', "", text).strip()

    # Redact any tokens, passwords, secrets, or credentialed URLs
    for pattern, repl in _SENSITIVE_PATTERNS:
        text = pattern.sub(repl, text)

    text = " ".join(text.split())

    # If the entire string is just a bare enum token, map it to a readable sentence
    upper_tok = text.strip().upper()
    if upper_tok in _ENUM_READABLE_MAP:
        return _ENUM_READABLE_MAP[upper_tok]

    # Strip leading redundant enum prefix like "ACQUISITION_FAILED: <actual reason>"
    m_pref = re.match(r"^([A-Z][A-Z0-9_]{2,}):\s*(.+)$", text)
    if m_pref and m_pref.group(1) in _ENUM_READABLE_MAP:
        inner = m_pref.group(2).strip()
        if inner.upper() in _ENUM_READABLE_MAP:
            return _ENUM_READABLE_MAP[inner.upper()]
        if inner:
            text = inner

    if len(text) > 260:
        text = text[:257].rstrip() + "..."
    return text or _ENUM_READABLE_MAP.get((status_val or "").strip().upper(), "Monitoring check could not be completed.")


def classify_failure_category(
    status_val: Optional[str],
    raw_error: Optional[str] = None,
    remarks: Optional[str] = None,
) -> str:
    """Return a normalized, distinguishable failure category for failed monitoring checks."""
    st = (status_val or "").upper()
    blob = f"{st} {raw_error or ''} {remarks or ''}".lower()

    if "language_switch_failed" in blob:
        return "LANGUAGE_SWITCH_FAILED"
    if "target_heading_not_found" in blob:
        return "TARGET_HEADING_NOT_FOUND"
    if "target_link_not_found" in blob:
        return "TARGET_LINK_NOT_FOUND"
    if "target_navigation_failed" in blob:
        return "TARGET_NAVIGATION_FAILED"
    if "target_download_failed" in blob:
        return "TARGET_DOWNLOAD_FAILED"
    if "discovery_incomplete" in blob:
        return "DISCOVERY_INCOMPLETE"
    if "publication_match_failed" in blob or "no discovered candidate met target publication matching" in blob:
        return "PUBLICATION_MATCH_FAILED"
    if "access_challenge" in blob or "captcha" in blob or "authentication challenge" in blob:
        return "ACCESS_CHALLENGE"
    if "publication_not_found" in blob:
        return "PUBLICATION_NOT_FOUND"
    if "ssl_certificate_failure" in blob or "certificate" in blob or "ssl" in blob:
        return "SSL_CERTIFICATE_FAILURE"
    if "access_restricted" in blob or "access_denied" in blob or "403" in blob or "401" in blob or "forbidden" in blob:
        return "ACCESS_RESTRICTED"
    if "export_control_not_ready" in blob or "export control" in blob:
        return "EXPORT_CONTROL_NOT_READY"
    if (
        st == "ACQUISITION_FAILED"
        or "acquisition_failed" in blob
        or "page_closed" in blob
        or "popup_closed" in blob
        or "browser_disconnected" in blob
        or "browser_crashed" in blob
        or "context_closed" in blob
    ):
        return "ACQUISITION_FAILED"
    if st == "VIEWER_NOT_READY" or "viewer_not_ready" in blob or "report viewer" in blob:
        return "VIEWER_NOT_READY"
    if st == "DOWNLOAD_FAILED" or "download_failed" in blob or "empty_export" in blob:
        return "DOWNLOAD_FAILED"
    if (
        st == "SOURCE_UNAVAILABLE"
        or "source_unavailable" in blob
        or "http 404" in blob
        or "http 503" in blob
        or "http 502" in blob
        or "http 504" in blob
        or "http 500" in blob
        or "timed out" in blob
        or "timeout" in blob
    ):
        return "SOURCE_UNAVAILABLE"
    if st == "DYNAMIC_PAGE_UNRESOLVED" or "dynamic_page_unresolved" in blob:
        return "DYNAMIC_PAGE_UNRESOLVED"
    if st == "SECTION_NOT_FOUND" or "section_not_found" in blob or "report_section_not_found" in blob:
        return "SECTION_NOT_FOUND"
    if "report_row_not_found" in blob or "publication_link_extraction_failed" in blob:
        return "DISCOVERY_FAILED"
    if "detail_page_failed" in blob or "document_link_not_found" in blob:
        return "DOCUMENT_LINK_NOT_FOUND"
    if "invalid_pdf" in blob:
        return "INVALID_PDF"
    if "hash_generation_failed" in blob:
        return "HASH_GENERATION_FAILED"
    if "title_mismatch" in blob or "publication_title_mismatch" in blob or "candidate_mismatch" in blob or "table_mismatch" in blob or "conflict" in blob:
        return "CANDIDATE_MISMATCH"
    if st == "DISCOVERY_FAILED" or "target_not_found" in blob or "no relevant publication" in blob or "not found" in blob:
        return "CANDIDATE_NOT_FOUND"
    if st in ("INVALID_ARTIFACT", "VALIDATION_FAILED", "METADATA_VALIDATION_FAILED") or "invalid_artifact" in blob or "publication_validation_failed" in blob:
        return "INVALID_ARTIFACT"
    return "TECHNICAL_FAILURE"
