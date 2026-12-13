"""Generate developer-focused PDF reports for AI product updates."""

import os
import re
from datetime import datetime, timezone
from pathlib import Path

from fpdf import FPDF


def _sanitize_text_for_pdf(text: str) -> str:
    """
    Sanitize text for PDF output.

    Removes or replaces characters that might cause issues.
    """
    if not text:
        return ""

    # Replace common problematic characters
    replacements = {
        '\u2018': "'",  # Left single quote
        '\u2019': "'",  # Right single quote
        '\u201c': '"',  # Left double quote
        '\u201d': '"',  # Right double quote
        '\u2013': '-',  # En dash
        '\u2014': '-',  # Em dash
        '\u2026': '...',  # Ellipsis
        '\u00a0': ' ',  # Non-breaking space
    }
    for old, new in replacements.items():
        text = text.replace(old, new)

    # Remove other non-ASCII characters that might cause issues
    text = text.encode('latin-1', errors='replace').decode('latin-1')

    return text


class ResearchPDF(FPDF):
    """Custom PDF class for research digests."""

    def __init__(self):
        super().__init__()
        self.set_auto_page_break(auto=True, margin=20)

    def header(self):
        """Add header to each page."""
        self.set_font("Helvetica", "B", 16)
        self.set_text_color(50, 50, 50)
        self.cell(0, 10, "Daily AI Dev Digest", align="C", new_x="LMARGIN", new_y="NEXT")
        self.set_font("Helvetica", "I", 10)
        self.set_text_color(100, 100, 100)
        self.cell(0, 6, datetime.now(timezone.utc).strftime("%A, %B %d, %Y"), align="C", new_x="LMARGIN", new_y="NEXT")
        self.ln(5)

    def footer(self):
        """Add footer to each page."""
        self.set_y(-15)
        self.set_font("Helvetica", "I", 8)
        self.set_text_color(150, 150, 150)
        self.cell(0, 10, f"Page {self.page_no()}", align="C")


def generate_research_pdf(research: dict, output_dir: str = "reports") -> str:
    """
    Generate a developer-focused PDF report for a product update.

    Args:
        research: Update dictionary with title, source, description, summary, url
        output_dir: Base directory for saving reports

    Returns:
        Path to the generated PDF file
    """
    # Create date-formatted folder (e.g., "06-Mar")
    date_folder = datetime.now(timezone.utc).strftime("%d-%b")
    full_output_dir = Path(output_dir) / date_folder
    full_output_dir.mkdir(parents=True, exist_ok=True)

    # Sanitize all text inputs
    title = _sanitize_text_for_pdf(research.get("title", "Today's AI Discovery"))
    authors = _sanitize_text_for_pdf(research.get("source", "Unknown"))
    source = _sanitize_text_for_pdf(research.get("source", "Unknown"))
    structured_sections = [
        (label, _sanitize_text_for_pdf(research.get(key, "")))
        for key, label in [
            ("why_it_matters", "Why it matters"),
            ("what_it_is", "What it is"),
            ("how_to_use_it", "How to use it"),
            ("dev_take", "Dev take"),
        ]
        if research.get(key)
    ]
    detailed_fallback = _sanitize_text_for_pdf(
        research.get("detailed_summary", "") or research.get("summary", "")
    )
    # Preserve original raw source excerpt separately (avoid duplicating generated summary)
    raw_source = _sanitize_text_for_pdf(
        research.get("raw_summary")
        if research.get("raw_summary") is not None
        else research.get("description", "")
    )
    generated_summary = _sanitize_text_for_pdf(research.get("summary", ""))
    if raw_source and raw_source.strip() == generated_summary.strip():
        raw_source = ""
    url = _sanitize_text_for_pdf(research.get("url", ""))

    # Create PDF
    pdf = ResearchPDF()
    pdf.add_page()

    # Title section
    pdf.set_font("Helvetica", "B", 20)
    pdf.set_text_color(30, 60, 120)
    pdf.multi_cell(0, 12, title, align="C")
    pdf.ln(5)

    # Authors
    pdf.set_font("Helvetica", "I", 12)
    pdf.set_text_color(80, 80, 80)
    pdf.cell(0, 8, f"By: {authors}", align="C", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(3)

    # Source badge
    pdf.set_font("Helvetica", "", 10)
    pdf.set_text_color(100, 100, 100)
    pdf.cell(0, 6, f"Source: {source}", align="C", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(10)

    # Divider line
    pdf.set_draw_color(200, 200, 200)
    pdf.line(20, pdf.get_y(), 190, pdf.get_y())
    pdf.ln(10)

    # Structured summary section (proper bold headings, never raw **asterisks**)
    pdf.set_font("Helvetica", "B", 14)
    pdf.set_text_color(50, 100, 50)
    pdf.cell(0, 10, "What's New", new_x="LMARGIN", new_y="NEXT")
    pdf.ln(2)

    if structured_sections:
        for heading, body_text in structured_sections:
            pdf.set_font("Helvetica", "B", 11)
            pdf.set_text_color(30, 30, 30)
            pdf.cell(0, 6, heading, new_x="LMARGIN", new_y="NEXT")
            pdf.set_font("Helvetica", "", 11)
            pdf.set_text_color(40, 40, 40)
            pdf.multi_cell(0, 6, body_text)
            pdf.ln(4)
        pdf.ln(4)
    elif detailed_fallback:
        for block in detailed_fallback.split("\n\n"):
            lines = block.strip().split("\n", 1)
            if lines and re.fullmatch(r"\*\*[^*]+\*\*", lines[0].strip()):
                heading = lines[0].strip().strip("*")
                pdf.set_font("Helvetica", "B", 11)
                pdf.set_text_color(30, 30, 30)
                pdf.cell(0, 6, heading, new_x="LMARGIN", new_y="NEXT")
                if len(lines) > 1 and lines[1].strip():
                    pdf.set_font("Helvetica", "", 11)
                    pdf.set_text_color(40, 40, 40)
                    pdf.multi_cell(0, 6, lines[1].strip())
                pdf.ln(4)
            else:
                pdf.set_font("Helvetica", "", 11)
                pdf.set_text_color(40, 40, 40)
                pdf.multi_cell(0, 6, block.replace("**", ""))
                pdf.ln(4)
        pdf.ln(4)

    # Divider line
    pdf.line(20, pdf.get_y(), 190, pdf.get_y())
    pdf.ln(8)

    # Original Source Excerpt (only shown when distinct from generated summary)
    if raw_source:
        pdf.set_font("Helvetica", "B", 11)
        pdf.set_text_color(100, 100, 100)
        pdf.cell(0, 8, "Original Source Excerpt", new_x="LMARGIN", new_y="NEXT")
        pdf.ln(2)

        pdf.set_font("Helvetica", "I", 9)
        pdf.set_text_color(100, 100, 100)
        pdf.multi_cell(0, 5, raw_source)
        pdf.ln(8)

    # Link section (wrapped with multi_cell so long URLs never overflow the right margin)
    if url:
        pdf.set_font("Helvetica", "B", 11)
        pdf.set_text_color(50, 50, 50)
        pdf.cell(0, 8, "Verified Source Link", new_x="LMARGIN", new_y="NEXT")
        pdf.set_font("Helvetica", "", 10)
        pdf.set_text_color(0, 100, 200)
        pdf.multi_cell(0, 6, url)
        pdf.ln(8)

    # Friendly closing
    pdf.ln(5)
    pdf.set_font("Helvetica", "I", 11)
    pdf.set_text_color(100, 100, 100)
    pdf.multi_cell(0, 7, "This digest tracks the latest developer-facing product features from top AI labs. Stay ahead by trying new APIs, models, and tools as they launch.")

    # Generate filename
    safe_title = "".join(c if c.isalnum() or c in " -_" else "" for c in title[:50])
    safe_title = safe_title.strip().replace(" ", "_")
    filename = f"{safe_title}.pdf"
    filepath = full_output_dir / filename

    # Save PDF
    pdf.output(str(filepath))

    return str(filepath)
