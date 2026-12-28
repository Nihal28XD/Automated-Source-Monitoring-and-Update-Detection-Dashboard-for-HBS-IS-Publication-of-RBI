"""Tests for EmailService methods."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from email_notifications.email_service import EmailService, EmailServiceError


def test_email_service_test_connection_returns_false_on_failure() -> None:
    """Verify test_connection returns False when SMTP connection fails."""
    service = EmailService(smtp_server="invalid.smtp.local", smtp_port=587)
    with patch.object(service, "connect", side_effect=EmailServiceError("Connection failed")):
        result = service.test_connection()
        assert result is False


def test_email_service_validate_email() -> None:
    """Verify email format validation."""
    service = EmailService()
    assert service.validate_email("user@example.com") is True
    assert service.validate_email("invalid-email") is False
    assert service.validate_email("") is False


def test_email_service_port_465_uses_smtp_ssl() -> None:
    """Verify that port 465 connects directly using SMTP_SSL with implicit TLS."""
    service = EmailService(
        smtp_server="smtp.gmail.com",
        smtp_port=465,
        email_username="user@gmail.com",
        email_password="app_password_1234",
        smtp_fallback_port=None,
    )
    with patch("email_notifications.email_service.SMTP_SSL") as mock_ssl_cls:
        mock_server = MagicMock()
        mock_ssl_cls.return_value = mock_server

        service.connect()

        mock_ssl_cls.assert_called_once()
        assert mock_ssl_cls.call_args[0][0] == "smtp.gmail.com"
        assert mock_ssl_cls.call_args[0][1] == 465
        mock_server.ehlo.assert_called_once()
        mock_server.login.assert_called_once_with("user@gmail.com", "app_password_1234")


def test_email_service_port_587_uses_starttls() -> None:
    """Verify that port 587 connects using standard SMTP and upgrades with STARTTLS."""
    service = EmailService(
        smtp_server="smtp.gmail.com",
        smtp_port=587,
        email_username="user@gmail.com",
        email_password="app_password_1234",
        smtp_use_tls=True,
        smtp_fallback_port=None,
    )
    with patch("email_notifications.email_service.SMTP") as mock_smtp_cls:
        mock_server = MagicMock()
        mock_smtp_cls.return_value = mock_server

        service.connect()

        mock_smtp_cls.assert_called_once_with("smtp.gmail.com", 587, timeout=15)
        mock_server.starttls.assert_called_once()
        mock_server.login.assert_called_once_with("user@gmail.com", "app_password_1234")


def test_email_service_fallback_to_465_when_587_times_out() -> None:
    """Verify that when port 587 times out, EmailService automatically falls back to port 465."""
    import socket
    service = EmailService(
        smtp_server="smtp.gmail.com",
        smtp_port=587,
        email_username="user@gmail.com",
        email_password="app_password_1234",
        smtp_fallback_port=465,
    )
    with patch("email_notifications.email_service.SMTP", side_effect=socket.timeout("Port 587 timed out")), \
         patch("email_notifications.email_service.SMTP_SSL") as mock_ssl_cls:
        mock_ssl_server = MagicMock()
        mock_ssl_cls.return_value = mock_ssl_server

        service.connect()

        mock_ssl_cls.assert_called_once()
        assert mock_ssl_cls.call_args[0][1] == 465
        mock_ssl_server.login.assert_called_once_with("user@gmail.com", "app_password_1234")


def test_email_service_all_ports_fail_raises_descriptive_error() -> None:
    """Verify that when both primary and fallback ports fail, a descriptive EmailServiceError is raised."""
    import socket
    import pytest
    service = EmailService(
        smtp_server="smtp.gmail.com",
        smtp_port=587,
        email_username="user@gmail.com",
        email_password="app_password_1234",
        smtp_fallback_port=465,
    )
    with patch("email_notifications.email_service.SMTP", side_effect=socket.timeout("Port 587 timed out")), \
         patch("email_notifications.email_service.SMTP_SSL", side_effect=socket.timeout("Port 465 timed out")):
        with pytest.raises(EmailServiceError) as excinfo:
            service.connect()

        err = str(excinfo.value)
        assert "Port 587" in err
        assert "Port 465" in err
        assert "blocking outbound SMTP" in err


def test_email_service_password_whitespace_is_stripped() -> None:
    """Verify Google App Passwords with spaces are cleanly stripped."""
    service = EmailService(
        smtp_server="smtp.gmail.com",
        smtp_port=465,
        email_username="user@gmail.com",
        email_password="  xxxx yyyy zzzz wwww  ",
        smtp_fallback_port=None,
    )
    with patch("email_notifications.email_service.SMTP_SSL") as mock_ssl_cls:
        mock_server = MagicMock()
        mock_ssl_cls.return_value = mock_server

        service.connect()

        # Passwords must have leading/trailing whitespace stripped
        mock_server.login.assert_called_once_with("user@gmail.com", "xxxx yyyy zzzz wwww")


def test_smtp_diagnostics_mock_detects_port_blocking() -> None:
    """Verify the safe diagnostic utility correctly identifies blocked outbound ports."""
    from utils.smtp_diagnostics import diagnose_smtp_connectivity
    import socket

    with patch("socket.getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.178.211.108", 0))]), \
         patch("socket.socket.connect") as mock_connect:
        def side_effect(addr):
            host, port = addr
            if port == 443:
                return None  # HTTPS works
            raise socket.timeout("timed out")  # SMTP blocked

        mock_connect.side_effect = side_effect
        report = diagnose_smtp_connectivity(host="smtp.gmail.com", ports=[587, 465], timeout=1.0)

        assert report["dns_resolved"] is True
        assert report["general_internet_https_ok"] is True
        assert report["ports"][587]["tcp_connected"] is False
        assert report["ports"][465]["tcp_connected"] is False
        assert "Outbound SMTP Port Blocked" in report["diagnosis"]
        assert "mobile hotspot" in report["recommendation"].lower()

