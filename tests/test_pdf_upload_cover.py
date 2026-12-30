"""Unit test for PDF upload and cover page image extraction in DCM."""

import io
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.api.main import app
from app.config import settings

client = TestClient(app)


def test_pdf_cover_page_extraction():
    """Verifies that uploading a PDF file extracts its opening cover page image as a PNG preview."""
    import pymupdf

    # Create a simple 2-page test PDF in memory
    doc = pymupdf.open()
    page1 = doc.new_page()
    page1.insert_text((50, 50), "Page 1 - Cover Page Test", fontsize=20)
    page2 = doc.new_page()
    page2.insert_text((50, 50), "Page 2 - Content", fontsize=14)

    pdf_bytes = doc.tobytes()
    doc.close()

    # Upload PDF via /api/v1/capture/upload
    response = client.post(
        "/api/v1/capture/upload",
        files={"files": ("test_document.pdf", pdf_bytes, "application/pdf")},
        data={"title": "מסמך בדיקה PDF", "primary_domain": "general"},
    )

    assert response.status_code == 200, response.text
    res_data = response.json()
    assert res_data["status"] == "UPLOADED_AND_CAPTURED"
    assert "file_urls" in res_data
    assert len(res_data["file_urls"]) >= 2  # PDF + cover PNG

    # Check page images exist on disk
    page_urls = [u for u in res_data["file_urls"] if "_page_" in u or "_cover." in u]
    assert len(page_urls) >= 2
    for page_url in page_urls:
        page_filename = page_url.split("/")[-1]
        page_disk_path = settings.DATA_DIR / "uploads" / page_filename
        assert page_disk_path.exists()
        assert page_disk_path.stat().st_size > 0
