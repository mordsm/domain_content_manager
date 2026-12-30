"""PDF Processing Service for Domain Content Manager.
Extracts opening cover page images and page text from uploaded PDF files.
"""

from __future__ import annotations

import logging
from pathlib import Path
from typing import Optional

logger = logging.getLogger(__name__)


def extract_pdf_all_page_images(pdf_path: Path, dpi: int = 150, max_pages: int = 50) -> list[Path]:
    """Renders all pages of a PDF to solid JPG image files."""
    if not pdf_path.exists() or pdf_path.suffix.lower() != ".pdf":
        return []

    page_paths: list[Path] = []
    try:
        import pymupdf  # PyMuPDF

        doc = pymupdf.open(pdf_path)
        total_pages = min(len(doc), max_pages)
        for i in range(total_pages):
            page_filename = f"{pdf_path.name}_page_{i+1}.jpg"
            page_path = pdf_path.parent / page_filename
            if not page_path.exists() or page_path.stat().st_size == 0:
                page = doc.load_page(i)
                pix = page.get_pixmap(dpi=dpi, alpha=False)
                pix.save(str(page_path))
            page_paths.append(page_path)
        doc.close()
        return page_paths
    except Exception as exc:
        logger.warning("Failed rendering PDF pages for %s: %s", pdf_path, exc)

    # Fallback: at least return cover image if available
    cover = extract_pdf_cover_image(pdf_path, dpi=dpi)
    return [cover] if cover else []


def extract_pdf_cover_image(pdf_path: Path, dpi: int = 150) -> Optional[Path]:
    """Renders the first page (cover / opening page) of a PDF to a solid JPG image file (alpha=False)."""
    if not pdf_path.exists() or pdf_path.suffix.lower() != ".pdf":
        return None

    cover_filename = f"{pdf_path.name}_cover.jpg"
    cover_path = pdf_path.parent / cover_filename

    # Return existing cover if already extracted and non-empty
    if cover_path.exists() and cover_path.stat().st_size > 0:
        return cover_path

    try:
        import pymupdf  # PyMuPDF

        doc = pymupdf.open(pdf_path)
        if len(doc) == 0:
            return None

        page = doc.load_page(0)  # Page 1 (opening page)
        # Force alpha=False to ensure solid white background (never transparent)
        pix = page.get_pixmap(dpi=dpi, alpha=False)
        pix.save(str(cover_path))
        doc.close()
        logger.info("Successfully rendered PDF cover image: %s", cover_path)
        return cover_path
    except Exception as exc:
        logger.warning("Failed rendering cover image via PyMuPDF for %s: %s", pdf_path, exc)

    # Fallback using pypdf if available
    try:
        import pypdf

        reader = pypdf.PdfReader(str(pdf_path))
        if len(reader.pages) > 0 and len(reader.pages[0].images) > 0:
            img = reader.pages[0].images[0]
            with open(cover_path, "wb") as f:
                f.write(img.data)
            return cover_path
    except Exception as exc:
        logger.warning("Fallback pypdf image extraction failed for %s: %s", pdf_path, exc)

    return None


def extract_pdf_text(pdf_path: Path, max_pages: int = 50) -> str:
    """Extracts text content from a PDF file across pages."""
    if not pdf_path.exists() or pdf_path.suffix.lower() != ".pdf":
        return ""

    texts = []
    try:
        import pymupdf

        doc = pymupdf.open(pdf_path)
        for idx in range(min(len(doc), max_pages)):
            txt = doc[idx].get_text().strip()
            if txt:
                texts.append(txt)
        doc.close()
        if texts:
            return "\n\n".join(texts)
    except Exception as exc:
        logger.warning("PyMuPDF text extraction failed for %s: %s", pdf_path, exc)

    try:
        import pypdf

        reader = pypdf.PdfReader(str(pdf_path))
        for idx in range(min(len(reader.pages), max_pages)):
            txt = reader.pages[idx].extract_text()
            if txt and txt.strip():
                texts.append(txt.strip())
        if texts:
            return "\n\n".join(texts)
    except Exception as exc:
        logger.warning("pypdf text extraction failed for %s: %s", pdf_path, exc)

    return ""
