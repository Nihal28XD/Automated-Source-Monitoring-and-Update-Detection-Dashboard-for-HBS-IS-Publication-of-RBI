"""Tests for large PDF streaming acquisition, configurable 150 MiB limit, validation, and cancellation (Table 016)."""

from __future__ import annotations

import hashlib
import threading
from unittest.mock import MagicMock

import fitz
import pytest

from config.settings import settings
from scrapers.http_client import ProductionHTTPClient, read_response_bytes_cancellable
from services.artifact_validation_service import ArtifactValidationService
from utils.cancellation import set_current_cancel_event
from utils.exceptions import MonitoringCancelledError, ScraperError
from utils.security import get_max_download_size_bytes


def _make_padded_valid_pdf(target_size_bytes: int, text: str = "HDI 2023-24 Central Bureau of Health Intelligence") -> bytes:
    """Create a structurally valid PDF padded with a PDF comment stream to reach target_size_bytes."""
    doc = fitz.open()
    page = doc.new_page()
    page.insert_text((72, 72), text)
    base = doc.tobytes()
    doc.close()

    pad_needed = max(0, target_size_bytes - len(base))
    if pad_needed == 0:
        return base
    # Insert a valid PDF comment before %%EOF so structure remains 100% valid for PyMuPDF
    eof_idx = base.rfind(b"%%EOF")
    comment_prefix = b"%\n% "
    fill_len = max(0, pad_needed - len(comment_prefix) - 1)
    padded = base[:eof_idx] + comment_prefix + (b"0" * fill_len) + b"\n" + base[eof_idx:]
    return padded


def test_01_default_max_document_size_is_150_mib() -> None:
    """Default configurable document size limit is 150 MiB (157,286,400 bytes)."""
    assert settings.max_document_size_bytes == 150 * 1024 * 1024
    assert get_max_download_size_bytes() == 150 * 1024 * 1024


def test_02_valid_78mb_pdf_passes_streaming_and_validation() -> None:
    """A valid ~78 MB PDF passes streaming download, PyMuPDF validation, title check, and SHA-256."""
    pdf_78mb = _make_padded_valid_pdf(78_471_008)
    assert len(pdf_78mb) >= 78_000_000
    expected_sha = hashlib.sha256(pdf_78mb).hexdigest()

    # Stream in 1 MB chunks
    chunk_size = 1024 * 1024
    chunks = [pdf_78mb[i : i + chunk_size] for i in range(0, len(pdf_78mb), chunk_size)]
    resp = MagicMock()
    resp.headers = {"Content-Length": str(len(pdf_78mb))}
    resp.iter_content.return_value = iter(chunks)

    downloaded = read_response_bytes_cancellable(resp, url="https://hmis.mohfw.gov.in/downloadfile?fileid=69")
    assert len(downloaded) == len(pdf_78mb)

    val = ArtifactValidationService.verify_acquisition_integrity(
        downloaded,
        mime_type="application/pdf",
        filename="HDI_2023_24.pdf",
        http_status=200,
        expected_title="HDI",
        candidate_title="HDI 2023-24",
        source_url="https://hmis.mohfw.gov.in/downloadfile?fileid=69",
        acquisition_method="DIRECT_URL",
    )
    assert val.verification_status == "VALIDATED"
    assert val.sha256 == expected_sha


def test_03_file_exceeding_configured_limit_stops_while_downloading(monkeypatch: pytest.MonkeyPatch) -> None:
    """Downloads exceeding the configured limit stop immediately via Content-Length or mid-stream."""
    monkeypatch.setattr(settings, "max_document_size_bytes", 10 * 1024 * 1024)  # 10 MiB

    # Case A: Content-Length header exceeds limit -> stops before reading any chunk
    resp_hdr = MagicMock()
    resp_hdr.headers = {"Content-Length": str(20 * 1024 * 1024)}
    with pytest.raises(ScraperError, match="exceeds maximum allowed"):
        read_response_bytes_cancellable(resp_hdr, url="https://example.org/huge.pdf")
    resp_hdr.iter_content.assert_not_called()
    resp_hdr.close.assert_called_once()

    # Case B: No Content-Length, stream exceeds limit mid-download -> stops before reading all chunks
    chunks_read = 0

    def chunk_gen(chunk_size=65536):
        nonlocal chunks_read
        for _ in range(300):
            chunks_read += 1
            yield b"x" * (1024 * 1024)  # 1 MB per chunk

    resp_stream = MagicMock()
    resp_stream.headers = {}
    resp_stream.iter_content.side_effect = chunk_gen
    with pytest.raises(ScraperError, match="exceeds maximum allowed"):
        read_response_bytes_cancellable(resp_stream, url="https://example.org/huge2.pdf")
    assert chunks_read == 11  # Stopped immediately on the 11th 1MB chunk (> 10 MiB)
    resp_stream.close.assert_called_once()


def test_04_incomplete_truncated_pdf_rejected_and_preserves_baseline() -> None:
    """Truncated/incomplete PDF bytes fail validation as REJECTED and never produce a valid SHA-256."""
    valid_pdf = _make_padded_valid_pdf(1024 * 1024)
    truncated = valid_pdf[:500]  # Incomplete PDF

    val = ArtifactValidationService.verify_acquisition_integrity(
        truncated,
        mime_type="application/pdf",
        filename="HDI_2023_24.pdf",
        http_status=200,
        expected_title="HDI",
        candidate_title="HDI 2023-24",
    )
    assert val.verification_status == "REJECTED"
    assert val.sha256 is None


def test_05_cancellation_during_large_download() -> None:
    """Cooperative cancellation aborts a large streaming download at the next chunk and closes response."""
    ev = threading.Event()
    prev = set_current_cancel_event(ev)
    try:
        chunks_yielded = 0

        def slow_gen(chunk_size=65536):
            nonlocal chunks_yielded
            for i in range(100):
                if i == 3:
                    ev.set()
                chunks_yielded += 1
                yield b"a" * 65536

        resp = MagicMock()
        resp.headers = {}
        resp.iter_content.side_effect = slow_gen
        with pytest.raises(MonitoringCancelledError):
            read_response_bytes_cancellable(resp, url="https://hmis.mohfw.gov.in/downloadfile?fileid=69")
        assert chunks_yielded == 4
        resp.close.assert_called_once()
    finally:
        set_current_cancel_event(prev)
