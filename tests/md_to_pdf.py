#!/usr/bin/env python3
"""
Render a concurrency-test report.md (with embedded PNG charts) into a PDF.

Pure-Python, uses ReportLab + Pillow only — no LaTeX, no Chrome, no system libs.

Usage:
    python md_to_pdf.py path/to/report.md
    python md_to_pdf.py path/to/report.md -o report.pdf

The script intentionally supports just the Markdown subset that
``report.py`` emits: H1/H2/H3, paragraphs, GitHub-flavoured pipe tables,
fenced/inline code, ``![alt](image.png)``, and bullet lists. It is *not*
a general-purpose Markdown renderer.
"""
from __future__ import annotations

import argparse
import os
import re
import sys
from typing import List, Optional

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
from reportlab.lib.units import mm
from reportlab.platypus import (
    Image,
    PageBreak,
    Paragraph,
    SimpleDocTemplate,
    Spacer,
    Table,
    TableStyle,
)
from PIL import Image as PILImage


# ---------------------------------------------------------------------------
# Styles
# ---------------------------------------------------------------------------

def _build_styles():
    base = getSampleStyleSheet()["BodyText"]
    common = dict(fontName="Helvetica", textColor=colors.HexColor("#222"))
    return {
        "h1": ParagraphStyle("h1", parent=base, fontSize=20, leading=24,
                             spaceAfter=10, spaceBefore=4,
                             fontName="Helvetica-Bold",
                             textColor=colors.HexColor("#0d3a7a")),
        "h2": ParagraphStyle("h2", parent=base, fontSize=14, leading=18,
                             spaceAfter=6, spaceBefore=14,
                             fontName="Helvetica-Bold",
                             textColor=colors.HexColor("#0d6efd")),
        "h3": ParagraphStyle("h3", parent=base, fontSize=11.5, leading=15,
                             spaceAfter=4, spaceBefore=10,
                             fontName="Helvetica-Bold",
                             textColor=colors.HexColor("#333")),
        "body": ParagraphStyle("body", parent=base, fontSize=10, leading=13.5,
                               spaceAfter=4, **common),
        "small": ParagraphStyle("small", parent=base, fontSize=8.5, leading=11,
                                textColor=colors.HexColor("#666")),
        "li": ParagraphStyle("li", parent=base, fontSize=10, leading=13,
                             leftIndent=14, bulletIndent=4, spaceAfter=2,
                             **common),
        "code": ParagraphStyle("code", parent=base, fontSize=9, leading=11,
                               fontName="Courier",
                               backColor=colors.HexColor("#f4f4f4"),
                               leftIndent=6, rightIndent=6,
                               spaceAfter=6, spaceBefore=4),
        "cell": ParagraphStyle("cell", parent=base, fontSize=8.5, leading=11,
                               fontName="Helvetica", textColor=colors.HexColor("#222")),
        "cell_header": ParagraphStyle("cell_header", parent=base, fontSize=8.5,
                                      leading=11, fontName="Helvetica-Bold",
                                      textColor=colors.HexColor("#0d3a7a")),
    }


# ---------------------------------------------------------------------------
# Inline formatting:  **bold**, *em*, `code`
# ---------------------------------------------------------------------------

_BOLD_RE = re.compile(r"\*\*(.+?)\*\*")
_EM_RE = re.compile(r"(?<!\*)\*([^*\n]+?)\*(?!\*)")
_CODE_RE = re.compile(r"`([^`\n]+?)`")
_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)\s]+)\)")


def _esc(text: str) -> str:
    return (text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def _inline(text: str) -> str:
    """Convert a small subset of inline Markdown to ReportLab's mini-HTML."""
    s = _esc(text)
    s = _CODE_RE.sub(
        lambda m: f"<font face='Courier' backColor='#f0f0f0'>{m.group(1)}</font>", s
    )
    s = _BOLD_RE.sub(r"<b>\1</b>", s)
    s = _EM_RE.sub(r"<i>\1</i>", s)
    s = _LINK_RE.sub(r'<link href="\2" color="#0d6efd">\1</link>', s)
    return s


# ---------------------------------------------------------------------------
# Block parsing
# ---------------------------------------------------------------------------

def _scaled_image(path: str, max_width_pts: float, max_height_pts: float) -> Image:
    with PILImage.open(path) as im:
        w, h = im.size
    aspect = h / w if w else 1.0
    width = min(max_width_pts, w * 0.75)  # px → pt
    height = width * aspect
    if height > max_height_pts:
        height = max_height_pts
        width = height / aspect
    img = Image(path, width=width, height=height)
    img.hAlign = "CENTER"
    return img


def _make_table(header: List[str], rows: List[List[str]], styles) -> Table:
    h_cells = [Paragraph(_inline(c.strip()), styles["cell_header"]) for c in header]
    body_cells = [
        [Paragraph(_inline(c.strip()), styles["cell"]) for c in row] for row in rows
    ]
    data = [h_cells] + body_cells
    t = Table(data, repeatRows=1, hAlign="LEFT")
    t.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eef3fb")),
        ("BOX", (0, 0), (-1, -1), 0.5, colors.HexColor("#bbb")),
        ("INNERGRID", (0, 0), (-1, -1), 0.25, colors.HexColor("#ddd")),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1),
         [colors.white, colors.HexColor("#fafbfd")]),
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 4),
        ("RIGHTPADDING", (0, 0), (-1, -1), 4),
        ("TOPPADDING", (0, 0), (-1, -1), 3),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 3),
    ]))
    return t


def render_markdown(md_path: str, out_pdf: str) -> str:
    md_path = os.path.abspath(md_path)
    base_dir = os.path.dirname(md_path)
    text = open(md_path, "r", encoding="utf-8").read()

    styles = _build_styles()
    doc = SimpleDocTemplate(
        out_pdf,
        pagesize=A4,
        leftMargin=14 * mm, rightMargin=14 * mm,
        topMargin=16 * mm, bottomMargin=16 * mm,
        title=os.path.basename(md_path),
    )
    page_w = A4[0] - 28 * mm
    page_h = A4[1] - 32 * mm

    story = []

    lines = text.splitlines()
    i = 0
    n = len(lines)
    in_code_block = False
    code_buf: List[str] = []
    list_buf: List[str] = []

    def _flush_list():
        nonlocal list_buf
        for item in list_buf:
            story.append(Paragraph(_inline(item), styles["li"], bulletText="•"))
        list_buf = []

    while i < n:
        line = lines[i]
        stripped = line.strip()

        # Fenced code block
        if stripped.startswith("```"):
            if in_code_block:
                _flush_list()
                code_text = "\n".join(code_buf)
                # Escape for code paragraph (no markdown inside)
                story.append(Paragraph(
                    "<br/>".join(_esc(l) or "&nbsp;" for l in code_text.splitlines()),
                    styles["code"],
                ))
                code_buf = []
                in_code_block = False
            else:
                _flush_list()
                in_code_block = True
            i += 1
            continue
        if in_code_block:
            code_buf.append(line)
            i += 1
            continue

        # Headings
        if stripped.startswith("# "):
            _flush_list()
            story.append(Paragraph(_inline(stripped[2:]), styles["h1"]))
            i += 1
            continue
        if stripped.startswith("## "):
            _flush_list()
            story.append(Paragraph(_inline(stripped[3:]), styles["h2"]))
            i += 1
            continue
        if stripped.startswith("### "):
            _flush_list()
            story.append(Paragraph(_inline(stripped[4:]), styles["h3"]))
            i += 1
            continue

        # Image (line is exactly `![alt](path)`)
        m = re.match(r"!\[([^\]]*)\]\(([^)\s]+)\)\s*$", stripped)
        if m:
            _flush_list()
            img_path = m.group(2)
            if not os.path.isabs(img_path):
                img_path = os.path.join(base_dir, img_path)
            if os.path.isfile(img_path):
                story.append(_scaled_image(img_path, page_w, page_h * 0.75))
                story.append(Spacer(1, 4))
            else:
                story.append(Paragraph(
                    f"<i>[missing image: {_esc(img_path)}]</i>", styles["small"]
                ))
            i += 1
            continue

        # Pipe table
        if stripped.startswith("|") and i + 1 < n and re.match(r"^\|[\s:|-]+\|\s*$", lines[i + 1].strip()):
            _flush_list()
            header = [c.strip() for c in stripped.strip("|").split("|")]
            i += 2  # skip header + separator
            rows = []
            while i < n and lines[i].strip().startswith("|"):
                cells = [c.strip() for c in lines[i].strip().strip("|").split("|")]
                # pad/truncate to header width
                if len(cells) < len(header):
                    cells += [""] * (len(header) - len(cells))
                else:
                    cells = cells[:len(header)]
                rows.append(cells)
                i += 1
            story.append(_make_table(header, rows, styles))
            story.append(Spacer(1, 6))
            continue

        # Bullet list
        m = re.match(r"^[-*]\s+(.*)", stripped)
        if m:
            list_buf.append(m.group(1))
            i += 1
            continue

        # Blank line — flush list, add tiny gap
        if not stripped:
            _flush_list()
            story.append(Spacer(1, 3))
            i += 1
            continue

        # Default: paragraph
        _flush_list()
        story.append(Paragraph(_inline(stripped), styles["body"]))
        i += 1

    _flush_list()

    # Footer with page numbers
    def _on_page(canvas, _doc):
        canvas.saveState()
        canvas.setFont("Helvetica", 8)
        canvas.setFillColor(colors.HexColor("#666"))
        canvas.drawRightString(A4[0] - 14 * mm, 10 * mm,
                               f"Page {_doc.page}")
        canvas.drawString(14 * mm, 10 * mm,
                          os.path.basename(md_path))
        canvas.restoreState()

    doc.build(story, onFirstPage=_on_page, onLaterPages=_on_page)
    return out_pdf


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Convert a concurrency-test report.md to PDF.")
    p.add_argument("markdown", help="Path to the .md file (charts referenced by relative path).")
    p.add_argument("-o", "--output", default=None,
                   help="Output PDF path (default: same dir as the .md, name report.pdf).")
    args = p.parse_args(argv)

    md_path = os.path.abspath(args.markdown)
    if not os.path.isfile(md_path):
        print(f"❌ Not found: {md_path}")
        return 2
    out_pdf = args.output or os.path.join(os.path.dirname(md_path), "report.pdf")
    out_pdf = os.path.abspath(out_pdf)
    render_markdown(md_path, out_pdf)
    sz = os.path.getsize(out_pdf)
    print(f"✅ wrote {out_pdf} ({sz/1024:.1f} KB)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
