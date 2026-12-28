from pathlib import Path
from datetime import datetime
from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import mm
from reportlab.platypus import (
    SimpleDocTemplate,
    Paragraph,
    Spacer,
    Table,
    TableStyle,
    PageBreak,
)

OUTPUT_DIR = Path(__file__).resolve().parent.parent / "test_publications"
OUTPUT_DIR.mkdir(parents=True, exist_ok=True)


def create_publication(output_path: Path, birth_rate_value: float) -> None:
    """
    Create a synthetic government-style statistical publication.

    This is test data only. It is not an official government publication.
    """

    doc = SimpleDocTemplate(
        str(output_path),
        pagesize=A4,
        rightMargin=18 * mm,
        leftMargin=18 * mm,
        topMargin=18 * mm,
        bottomMargin=18 * mm,
        title="State-wise Birth Rate — Statistical Publication",
        author="RBI Source Monitoring Test System",
        subject="Synthetic publication for monitoring demonstration",
        keywords="RBI Monitor, test publication, birth rate, SHA-256",
    )

    styles = getSampleStyleSheet()

    title_style = ParagraphStyle(
        "PublicationTitle",
        parent=styles["Title"],
        alignment=TA_CENTER,
        fontSize=18,
        spaceAfter=10,
    )

    heading_style = ParagraphStyle(
        "Heading",
        parent=styles["Heading2"],
        fontSize=13,
        spaceBefore=8,
        spaceAfter=6,
    )

    body_style = ParagraphStyle(
        "Body",
        parent=styles["BodyText"],
        fontSize=10,
        leading=14,
    )

    story = []

    # ---------------------------------------------
    # PUBLICATION TITLE
    # ---------------------------------------------
    story.append(
        Paragraph(
            "STATE-WISE BIRTH RATE",
            title_style,
        )
    )

    story.append(
        Paragraph(
            "Statistical Publication — 2025-26",
            heading_style,
        )
    )

    story.append(Spacer(1, 5))

    story.append(
        Paragraph(
            "<b>Publication Date:</b> 1 September 2026<br/>"
            "<b>Publication Period:</b> 2025-26<br/>"
            "<b>Edition:</b> 2025-26<br/>"
            "<b>Publication Type:</b> Statistical Report<br/>"
            "<b>Organization:</b> Synthetic Test Data",
            body_style,
        )
    )

    story.append(Spacer(1, 12))

    story.append(
        Paragraph(
            "This document is a synthetic test publication generated solely "
            "for validating the RBI Source Monitoring System. It does not "
            "represent official government statistics.",
            body_style,
        )
    )

    story.append(Spacer(1, 12))

    # ---------------------------------------------
    # TABLE
    # ---------------------------------------------
    story.append(
        Paragraph(
            "Table 1 — State-wise Birth Rate",
            heading_style,
        )
    )

    data = [
        ["State", "Birth Rate", "Reporting Year"],
        ["Maharashtra", f"{birth_rate_value:.1f}", "2025-26"],
        ["Gujarat", "17.2", "2025-26"],
        ["Karnataka", "18.4", "2025-26"],
        ["Rajasthan", "20.1", "2025-26"],
        ["Kerala", "12.6", "2025-26"],
    ]

    table = Table(
        data,
        colWidths=[70 * mm, 45 * mm, 45 * mm],
        repeatRows=1,
    )

    table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.lightgrey),
                ("TEXTCOLOR", (0, 0), (-1, 0), colors.black),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("FONTNAME", (0, 1), (-1, -1), "Helvetica"),
                ("FONTSIZE", (0, 0), (-1, -1), 9),
                ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
                ("ALIGN", (1, 1), (-1, -1), "CENTER"),
                ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                ("TOPPADDING", (0, 0), (-1, -1), 6),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
            ]
        )
    )

    story.append(table)

    story.append(Spacer(1, 15))

    # ---------------------------------------------
    # NOTES
    # ---------------------------------------------
    story.append(
        Paragraph(
            "Notes:",
            heading_style,
        )
    )

    story.append(
        Paragraph(
            "1. Values shown in this document are synthetic test values.<br/>"
            "2. The publication is designed to test document acquisition, "
            "metadata extraction, SHA-256 hashing and change detection.<br/>"
            "3. A controlled change to the Maharashtra value will be used "
            "to demonstrate revision detection.",
            body_style,
        )
    )

    story.append(PageBreak())

    story.append(
        Paragraph(
            "Publication Metadata",
            title_style,
        )
    )

    metadata_rows = [
        ["Field", "Value"],
        ["Title", "State-wise Birth Rate"],
        ["Edition", "2025-26"],
        ["Publication Date", "2026-09-01"],
        ["Organization", "Synthetic Test Data"],
        ["Document Type", "PDF"],
        ["Generated At", datetime.now().isoformat(timespec="seconds")],
    ]

    metadata_table = Table(
        metadata_rows,
        colWidths=[55 * mm, 105 * mm],
    )

    metadata_table.setStyle(
        TableStyle(
            [
                ("BACKGROUND", (0, 0), (-1, 0), colors.lightgrey),
                ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
                ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
                ("FONTSIZE", (0, 0), (-1, -1), 9),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("TOPPADDING", (0, 0), (-1, -1), 6),
                ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
            ]
        )
    )

    story.append(metadata_table)

    doc.build(story)


def main() -> None:
    v1 = OUTPUT_DIR / "test-publication-v1.pdf"
    v2 = OUTPUT_DIR / "test-publication-v2.pdf"

    # Version 1
    create_publication(
        v1,
        birth_rate_value=18.2,
    )

    # Version 2
    # Only one data value is deliberately changed.
    create_publication(
        v2,
        birth_rate_value=18.3,
    )

    print(f"Created: {v1}")
    print(f"Created: {v2}")
    print()
    print("Difference introduced:")
    print("Maharashtra Birth Rate: 18.2 -> 18.3")


if __name__ == "__main__":
    main()