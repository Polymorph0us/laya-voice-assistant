"""
Lab Index PDF generator tool.

Generates a clean, printable Table of Contents PDF with clickable GitHub links
and crisp vector QR codes for each of the user's own lab experiment repositories.
"""

from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any

from src.tools.base import PermissionLevel, ToolParameter, ToolResult
from src.tools.registry import register
from src.utils.logger import get_logger

logger = get_logger("tools.lab")


def _safe_filename(name: str) -> str:
    cleaned = re.sub(r"[^a-zA-Z0-9_\- ]+", "", name).strip()
    cleaned = re.sub(r"\s+", "_", cleaned)
    return cleaned or "lab_experiments_index"


def build_lab_toc_pdf(
    title: str,
    experiments: list[dict[str, Any]],
    student_name: str = "",
    register_number: str = "",
    output_path: str | Path | None = None,
    declaration: str = "I confirm that the experiments and GitHub links provided are entirely my own work.",
) -> Path:
    """
    Build a polished A4 Table of Contents PDF containing vector QR codes
    for each experiment URL, using reportlab (zero external QR binary needed).
    """
    from xml.sax.saxutils import escape

    from reportlab.graphics.barcode.qr import QrCodeWidget
    from reportlab.graphics.shapes import Drawing
    from reportlab.lib import colors
    from reportlab.lib.enums import TA_CENTER, TA_LEFT
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import ParagraphStyle, getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import (
        Paragraph,
        SimpleDocTemplate,
        Spacer,
        Table,
        TableStyle,
    )

    if output_path:
        dest = Path(output_path).expanduser()
        dest.parent.mkdir(parents=True, exist_ok=True)
    else:
        suffix = f"({register_number.strip()})" if register_number.strip() else ""
        fname = f"{_safe_filename(title)}{suffix}.pdf"
        dest = Path.home() / "Downloads" / fname

    doc = SimpleDocTemplate(
        str(dest),
        pagesize=A4,
        leftMargin=14 * mm,
        rightMargin=14 * mm,
        topMargin=16 * mm,
        bottomMargin=16 * mm,
        title=title,
        author=student_name or "Student",
    )

    styles = getSampleStyleSheet()
    title_style = ParagraphStyle(
        "LabTitle",
        parent=styles["Heading1"],
        fontName="Helvetica-Bold",
        fontSize=17,
        leading=21,
        alignment=TA_CENTER,
        textColor=colors.HexColor("#1f1b24"),
        spaceAfter=4,
    )
    subtitle_style = ParagraphStyle(
        "LabSubtitle",
        parent=styles["Heading2"],
        fontName="Helvetica-Bold",
        fontSize=12.5,
        leading=16,
        alignment=TA_CENTER,
        textColor=colors.HexColor("#5b4656"),
        spaceAfter=10,
    )
    header_cell = ParagraphStyle(
        "HeaderCell",
        fontName="Helvetica-Bold",
        fontSize=9,
        leading=11,
        alignment=TA_CENTER,
        textColor=colors.white,
    )
    body_cell = ParagraphStyle(
        "BodyCell",
        fontName="Helvetica",
        fontSize=8.5,
        leading=11.5,
        alignment=TA_LEFT,
        textColor=colors.HexColor("#1f1b24"),
    )
    body_center = ParagraphStyle(
        "BodyCenter",
        parent=body_cell,
        alignment=TA_CENTER,
        fontName="Helvetica-Bold",
    )
    url_style = ParagraphStyle(
        "UrlCell",
        fontName="Helvetica",
        fontSize=7.2,
        leading=9.5,
        alignment=TA_LEFT,
        textColor=colors.HexColor("#2255aa"),
        wordWrap="CJK",
    )
    decl_style = ParagraphStyle(
        "Decl",
        fontName="Helvetica-Oblique",
        fontSize=9.2,
        leading=13,
        alignment=TA_LEFT,
        textColor=colors.HexColor("#2f2630"),
        spaceBefore=14,
        spaceAfter=10,
    )
    meta_style = ParagraphStyle(
        "Meta",
        fontName="Helvetica-Bold",
        fontSize=9.8,
        leading=15,
        alignment=TA_LEFT,
        textColor=colors.HexColor("#1f1b24"),
    )

    story: list[Any] = [
        Paragraph(escape(title), title_style),
        Paragraph("Table of Contents", subtitle_style),
    ]

    # Column widths total = 182 mm (A4 width 210mm - 28mm margins)
    col_widths = [12 * mm, 22 * mm, 82 * mm, 28 * mm, 16 * mm, 22 * mm]

    table_data: list[list[Any]] = [
        [
            Paragraph("Exp", header_cell),
            Paragraph("Date", header_cell),
            Paragraph("Name of The Experiment &amp; GitHub Link", header_cell),
            Paragraph("QR Code", header_cell),
            Paragraph("Mark", header_cell),
            Paragraph("Signature", header_cell),
        ]
    ]

    qr_size = 22 * mm
    for idx, exp in enumerate(experiments, start=1):
        exp_no = str(exp.get("exp") or f"{idx:02d}").strip()
        exp_date = str(exp.get("date") or "").strip()
        exp_name = str(exp.get("name") or f"Experiment {idx:02d}").strip()
        exp_url = str(exp.get("url") or "").strip()

        if exp_url:
            name_block = [
                Paragraph(f"<b>{escape(exp_name)}</b>", body_cell),
                Spacer(1, 2),
                Paragraph(
                    f'<a href="{escape(exp_url)}" color="#2255aa">{escape(exp_url)}</a>',
                    url_style,
                ),
            ]
            qr_widget = QrCodeWidget(exp_url)
            bounds = qr_widget.getBounds()
            qw = bounds[2] - bounds[0]
            qh = bounds[3] - bounds[1]
            drawing = Drawing(
                qr_size,
                qr_size,
                transform=[qr_size / qw, 0, 0, qr_size / qh, 0, 0],
            )
            drawing.add(qr_widget)
            qr_cell: Any = drawing
        else:
            name_block = [Paragraph(f"<b>{escape(exp_name)}</b>", body_cell)]
            qr_cell = Paragraph("-", body_center)

        table_data.append(
            [
                Paragraph(escape(exp_no), body_center),
                Paragraph(escape(exp_date), body_center),
                name_block,
                qr_cell,
                Paragraph("", body_center),
                Paragraph("", body_center),
            ]
        )

    table = Table(table_data, colWidths=col_widths, repeatRows=1)
    table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#5c3d4e")),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("ALIGN", (0, 0), (1, -1), "CENTER"),
                ("ALIGN", (3, 0), (-1, -1), "CENTER"),
                ("GRID", (0, 0), (-1, -1), 0.6, colors.HexColor("#8c7a86")),
                ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#faf5f7")]),
                ("TOPPADDING", (0, 0), (-1, -1), 6),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
                ("LEFTPADDING", (0, 0), (-1, -1), 5),
                ("RIGHTPADDING", (0, 0), (-1, -1), 5),
            ]
        )
    )
    story.append(table)

    if declaration.strip():
        story.append(Paragraph(escape(declaration.strip()), decl_style))

    today_str = datetime.now().strftime("%d-%m-%Y")
    sig_data = [
        [
            Paragraph(f"Name : {escape(student_name or '_______________________')}", meta_style),
            Paragraph(f"Register Number : {escape(register_number or '__________________')}", meta_style),
        ],
        [
            Paragraph(f"Date : {today_str}", meta_style),
            Paragraph("Learner's Signature : _______________________", meta_style),
        ],
    ]
    sig_table = Table(sig_data, colWidths=[91 * mm, 91 * mm])
    sig_table.setStyle(
        TableStyle(
            [
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("TOPPADDING", (0, 0), (-1, -1), 8),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
                ("LEFTPADDING", (0, 0), (-1, -1), 0),
                ("RIGHTPADDING", (0, 0), (-1, -1), 0),
            ]
        )
    )
    story.append(Spacer(1, 6))
    story.append(sig_table)

    doc.build(story)
    return dest


@register(
    name="generate_lab_pdf",
    description="Generate a printable Lab Experiments Table of Contents PDF with clickable GitHub links and vector QR codes for the user's own repositories.",
    permission=PermissionLevel.SAFE,
    category="productivity",
    parameters=[
        ToolParameter(
            name="title",
            type="string",
            description="Course or document title (e.g. '19AI408 - Data Structures')",
        ),
        ToolParameter(
            name="experiments_json",
            type="string",
            description="JSON array of experiments, each with keys: 'exp', 'date', 'name', 'url'",
        ),
        ToolParameter(
            name="student_name",
            type="string",
            description="Learner's full name to display on the PDF",
            required=False,
            default="",
        ),
        ToolParameter(
            name="register_number",
            type="string",
            description="Learner's register number to display on the PDF",
            required=False,
            default="",
        ),
        ToolParameter(
            name="output_path",
            type="string",
            description="Optional output PDF file path (defaults to Downloads folder)",
            required=False,
            default="",
        ),
    ],
)
def generate_lab_pdf(
    title: str,
    experiments_json: str,
    student_name: str = "",
    register_number: str = "",
    output_path: str = "",
    **kwargs: Any,
) -> ToolResult:
    """Create a lab TOC PDF with QR codes for the user's own experiment repositories."""
    try:
        parsed = json.loads(experiments_json) if isinstance(experiments_json, str) else experiments_json
        if not isinstance(parsed, list) or not parsed:
            return ToolResult(
                success=False,
                error="Invalid experiments list",
                message="Please provide a non-empty JSON array of experiments with 'name' and 'url'.",
            )
    except Exception as e:
        return ToolResult(
            success=False,
            error=str(e),
            message=f"Could not parse experiments JSON: {e}",
        )

    try:
        pdf_path = build_lab_toc_pdf(
            title=title.strip() or "Lab Experiments",
            experiments=parsed,
            student_name=student_name.strip(),
            register_number=register_number.strip(),
            output_path=output_path.strip() or None,
        )
        return ToolResult(
            success=True,
            message=f"Generated Lab Index PDF with {len(parsed)} experiments and QR codes at {pdf_path}.",
            data={
                "pdf_path": str(pdf_path),
                "filename": pdf_path.name,
                "experiment_count": len(parsed),
            },
        )
    except Exception as e:
        logger.error(f"Failed to generate lab PDF: {e}")
        return ToolResult(
            success=False,
            error=str(e),
            message=f"Failed to generate Lab PDF: {e}",
        )
