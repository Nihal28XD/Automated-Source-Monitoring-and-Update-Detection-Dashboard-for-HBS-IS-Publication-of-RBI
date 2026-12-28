"""Safe SMTP connectivity diagnostic utility for RBI Monitor.

Tests DNS resolution, TCP port reachability, and TLS/STARTTLS handshakes
without exposing credentials or sensitive information.
"""

from __future__ import annotations

import logging
import socket
import ssl
import sys
import time
from typing import Any, Dict, List, Optional

from config.settings import settings

logger = logging.getLogger("SMTPDiagnostics")


def diagnose_smtp_connectivity(
    host: Optional[str] = None,
    ports: Optional[List[int]] = None,
    timeout: float = 5.0,
) -> Dict[str, Any]:
    """Perform non-destructive network and protocol diagnostics for an SMTP endpoint.

    Args:
        host: Target SMTP hostname. Defaults to settings.smtp_server.
        ports: List of TCP ports to test. Defaults to [configured_port, 465, 587].
        timeout: Socket timeout in seconds. Defaults to 5.0s.

    Returns:
        Dictionary containing DNS, TCP, TLS, and network diagnosis results.
    """
    target_host = (host or settings.smtp_server or "smtp.gmail.com").strip()
    if ports is None:
        target_ports: List[int] = []
        if settings.smtp_port and settings.smtp_port not in target_ports:
            target_ports.append(settings.smtp_port)
        if getattr(settings, "smtp_fallback_port", None) and settings.smtp_fallback_port not in target_ports:
            target_ports.append(settings.smtp_fallback_port)
        for p in (587, 465):
            if p not in target_ports:
                target_ports.append(p)
    else:
        target_ports = list(ports)

    results: Dict[str, Any] = {
        "host": target_host,
        "configured_port": settings.smtp_port,
        "configured_tls": settings.smtp_use_tls,
        "dns_resolved": False,
        "resolved_ips": [],
        "dns_error": None,
        "ports": {},
        "general_internet_https_ok": False,
        "primary_reachable": False,
        "diagnosis": "",
        "recommendation": "",
    }

    # 1. DNS Resolution
    t0 = time.perf_counter()
    try:
        addr_infos = socket.getaddrinfo(target_host, None)
        ips = sorted(list(set(info[4][0] for info in addr_infos if info and len(info) > 4 and len(info[4]) > 0)))
        results["dns_resolved"] = True
        results["resolved_ips"] = ips
        results["dns_time_ms"] = round((time.perf_counter() - t0) * 1000, 2)
    except Exception as exc:
        results["dns_resolved"] = False
        results["dns_error"] = str(exc)
        results["dns_time_ms"] = round((time.perf_counter() - t0) * 1000, 2)

    # 2. General Internet HTTPS Connectivity Baseline Check (port 443)
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s_baseline:
            s_baseline.settimeout(3.0)
            s_baseline.connect(("www.google.com", 443))
            results["general_internet_https_ok"] = True
    except Exception:
        results["general_internet_https_ok"] = False

    # 3. Test Each SMTP Port
    at_least_one_port_ok = False
    for port in target_ports:
        port_res: Dict[str, Any] = {
            "port": port,
            "tcp_connected": False,
            "latency_ms": None,
            "tls_handshake_ok": False,
            "tls_version": None,
            "cipher": None,
            "banner": None,
            "error_type": None,
            "error_message": None,
        }

        if not results["dns_resolved"]:
            port_res["error_type"] = "DNSResolutionError"
            port_res["error_message"] = "Host could not be resolved"
            results["ports"][port] = port_res
            continue

        p_t0 = time.perf_counter()
        sock: Optional[socket.socket] = None
        try:
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            sock.settimeout(timeout)
            sock.connect((target_host, port))
            port_res["tcp_connected"] = True
            port_res["latency_ms"] = round((time.perf_counter() - p_t0) * 1000, 2)
            at_least_one_port_ok = True

            if port == settings.smtp_port:
                results["primary_reachable"] = True

            # Protocol Handshake Testing
            if port == 465:
                # Implicit TLS / SSL
                ctx = ssl.create_default_context()
                with ctx.wrap_socket(sock, server_hostname=target_host) as ssock:
                    port_res["tls_handshake_ok"] = True
                    port_res["tls_version"] = ssock.version()
                    cipher_info = ssock.cipher()
                    port_res["cipher"] = cipher_info[0] if cipher_info else None
                    sock = None
            else:
                # STARTTLS or Plain (Port 587, 25, 2525)
                banner_bytes = sock.recv(1024)
                banner_str = banner_bytes.decode("utf-8", errors="replace").strip()
                port_res["banner"] = banner_str[:120]

                # Send EHLO and STARTTLS if port 587
                sock.sendall(b"EHLO localhost\r\n")
                ehlo_resp = sock.recv(2048)
                if b"STARTTLS" in ehlo_resp:
                    sock.sendall(b"STARTTLS\r\n")
                    stls_resp = sock.recv(1024)
                    if stls_resp.startswith(b"220"):
                        ctx = ssl.create_default_context()
                        with ctx.wrap_socket(sock, server_hostname=target_host) as ssock:
                            port_res["tls_handshake_ok"] = True
                            port_res["tls_version"] = ssock.version()
                            cipher_info = ssock.cipher()
                            port_res["cipher"] = cipher_info[0] if cipher_info else None
                            sock = None

        except (socket.timeout, TimeoutError) as exc:
            port_res["error_type"] = "TimeoutError"
            port_res["error_message"] = f"Connection timed out after {timeout}s ({exc})"
        except ConnectionRefusedError as exc:
            port_res["error_type"] = "ConnectionRefused"
            port_res["error_message"] = f"Connection refused by server ({exc})"
        except ssl.SSLError as exc:
            port_res["error_type"] = "SSLError"
            port_res["error_message"] = f"TLS handshake failed ({exc})"
        except OSError as exc:
            port_res["error_type"] = "SocketError"
            port_res["error_message"] = f"Network socket error ({exc})"
        except Exception as exc:
            port_res["error_type"] = type(exc).__name__
            port_res["error_message"] = str(exc)
        finally:
            if sock is not None:
                try:
                    sock.close()
                except Exception:
                    pass

        results["ports"][port] = port_res

    # 4. Formulate Diagnosis and Recommendations
    if not results["dns_resolved"]:
        results["diagnosis"] = "DNS Resolution Failed: The system cannot resolve the SMTP server address."
        results["recommendation"] = "Verify system DNS servers (e.g. 8.8.8.8, 1.1.1.1) and target hostname in settings."
    elif at_least_one_port_ok:
        primary_ok = results["ports"].get(settings.smtp_port, {}).get("tcp_connected", False)
        if primary_ok:
            results["diagnosis"] = f"TCP Connectivity to primary port {settings.smtp_port} is healthy."
            results["recommendation"] = "If authentication still fails, verify your Google App Password (16 characters) and 2-Step Verification."
        else:
            fallback_ports_ok = [p for p, r in results["ports"].items() if r.get("tcp_connected")]
            results["diagnosis"] = f"Primary port {settings.smtp_port} failed, but alternative port(s) {fallback_ports_ok} succeeded."
            results["recommendation"] = f"Update SMTP_PORT to {fallback_ports_ok[0]} in your .env file."
    else:
        if results["general_internet_https_ok"]:
            results["diagnosis"] = (
                f"Outbound SMTP Port Blocked: All tested SMTP ports {target_ports} to {target_host} timed out, "
                "while outbound HTTPS (port 443) is working normally. "
                "Your local Wi-Fi router, firewall, or ISP is blocking outbound SMTP connections."
            )
            results["recommendation"] = (
                "1. Switch to an unrestricted network connection (e.g. mobile hotspot or VPN).\n"
                "2. Contact network administrator or ISP to unblock outbound TCP ports 587 and 465."
            )
        else:
            results["diagnosis"] = "Network Connectivity Offline: Both SMTP and general HTTPS traffic failed to connect."
            results["recommendation"] = "Check internet connection, network adapter, and default gateway."

    return results


def print_diagnostic_report(results: Dict[str, Any]) -> None:
    """Print formatted diagnostic summary to stdout."""
    print("=" * 70)
    print("RBI MONITOR - SAFE SMTP CONNECTIVITY DIAGNOSTIC REPORT")
    print("=" * 70)
    print(f"Target Host:       {results['host']}")
    print(f"Configured Port:   {results['configured_port']}")
    print(f"Configured TLS:    {results['configured_tls']}")
    print(f"DNS Resolution:    {'SUCCESS' if results['dns_resolved'] else 'FAILED'}")
    if results['dns_resolved']:
        print(f"Resolved IPs:      {', '.join(results['resolved_ips'])} ({results.get('dns_time_ms', 0)} ms)")
    else:
        print(f"DNS Error:         {results.get('dns_error')}")
    print(f"HTTPS Port 443:    {'REACHABLE' if results['general_internet_https_ok'] else 'UNREACHABLE'}")
    print("-" * 70)
    print("PORT CONNECTIVITY SUMMARY:")
    for port, p_data in results.get("ports", {}).items():
        status = "OK" if p_data.get("tcp_connected") else "FAILED"
        lat = f"{p_data.get('latency_ms')} ms" if p_data.get("latency_ms") is not None else "N/A"
        tls = "TLS OK" if p_data.get("tls_handshake_ok") else ("NO TLS" if p_data.get("tcp_connected") else "-")
        err = f" -> {p_data.get('error_message')}" if p_data.get("error_message") else ""
        print(f"  Port {port:<5}: [{status:<6}] Latency: {lat:<10} | {tls:<8}{err}")
    print("-" * 70)
    print("DIAGNOSIS:")
    print(f"  {results.get('diagnosis')}")
    print("-" * 70)
    print("RECOMMENDATION:")
    print(f"  {results.get('recommendation')}")
    print("=" * 70)


if __name__ == "__main__":
    rep = diagnose_smtp_connectivity()
    print_diagnostic_report(rep)
