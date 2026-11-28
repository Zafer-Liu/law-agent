"""Render the verified Markdown report to an embedded-font Chinese PDF."""
import argparse
from html import escape
import os
from pathlib import Path
import re

from reportlab.lib import colors
from reportlab.lib.enums import TA_CENTER
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import ParagraphStyle
from reportlab.lib.units import mm
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.ttfonts import TTFont
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, Image, KeepTogether, Preformatted
from PIL import Image as PILImage


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--markdown", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--font-dir", type=Path, default=Path(os.environ.get("WINDIR", "C:/Windows")) / "Fonts")
    args = parser.parse_args()
    if args.out.exists():
        parser.error("--out must name a new PDF")
    pdfmetrics.registerFont(TTFont("CNBody", str(args.font_dir / "simsun.ttc"), subfontIndex=0))
    pdfmetrics.registerFont(TTFont("CNHead", str(args.font_dir / "msyhbd.ttc"), subfontIndex=0))
    pdfmetrics.registerFontFamily("CNBody", normal="CNBody", bold="CNHead", italic="CNBody", boldItalic="CNHead")
    styles = {
        "body": ParagraphStyle("Body", fontName="CNBody", fontSize=10.5, leading=17, spaceAfter=8, wordWrap="CJK"),
        "title": ParagraphStyle("Title", fontName="CNHead", fontSize=20, leading=30, spaceAfter=17, keepWithNext=True, wordWrap="CJK"),
        "h1": ParagraphStyle("H1", fontName="CNHead", fontSize=14, leading=22, spaceBefore=16, spaceAfter=8, keepWithNext=True, wordWrap="CJK"),
        "h2": ParagraphStyle("H2", fontName="CNHead", fontSize=11.5, leading=18, spaceBefore=12, spaceAfter=7, keepWithNext=True, wordWrap="CJK"),
        "cell": ParagraphStyle("Cell", fontName="CNBody", fontSize=8.5, leading=13, wordWrap="CJK"),
        "cellhead": ParagraphStyle("CellHead", fontName="CNHead", fontSize=8.5, leading=13, wordWrap="CJK"),
        "caption": ParagraphStyle("Caption", fontName="CNBody", fontSize=9, leading=14, alignment=TA_CENTER, spaceBefore=6, spaceAfter=12, wordWrap="CJK"),
        "code": ParagraphStyle("Code", fontName="CNBody", fontSize=8.5, leading=13, backColor=colors.HexColor("#f1f4f6"), spaceBefore=6, spaceAfter=10),
    }
    width = A4[0] - 36 * mm
    flow = []
    plain = lambda text: escape(re.sub(r"`([^`]+)`", r"\1", text))
    lines = args.markdown.read_text(encoding="utf-8").splitlines()
    number = 0
    while number < len(lines):
        line = lines[number]
        if not line.strip():
            number += 1
            continue
        if line.startswith("|"):
            rows = []
            while number < len(lines) and lines[number].startswith("|"):
                source = lines[number]
                if not re.fullmatch(r"\|[\s:|\-]+\|", source):
                    rows.append([cell.strip() for cell in source.strip().strip("|").split("|")])
                number += 1
            count = len(rows[0])
            if rows[0][0] == "类型":
                weights = (1.4, 1, 5.3)
            elif rows[0][0] == "关系":
                weights = (2.1, 3.8, 1)
            elif rows[0][0] == "查询":
                weights = (0.7, 4.7, 1, 1.3)
            elif rows[0][0] == "上讲查询":
                weights = (1.2, 1, 1, 1.4, 1.4)
            elif count == 3:
                weights = (1.2, 3.2, 3.8)
            else:
                weights = (2, 5) if count == 2 else tuple(1 for _ in range(count))
            assert len(weights) == count
            cell_widths = [width * w / sum(weights) for w in weights]
            data = [[Paragraph(plain(cell), styles["cellhead" if i == 0 else "cell"]) for cell in row] for i, row in enumerate(rows)]
            table = Table(data, colWidths=cell_widths, repeatRows=1, hAlign="LEFT", splitByRow=1)
            table.setStyle(TableStyle([
                ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#edf1f4")),
                ("GRID", (0, 0), (-1, -1), .35, colors.HexColor("#d6dde3")),
                ("VALIGN", (0, 0), (-1, -1), "TOP"),
                ("LEFTPADDING", (0, 0), (-1, -1), 7), ("RIGHTPADDING", (0, 0), (-1, -1), 7),
                ("TOPPADDING", (0, 0), (-1, -1), 6), ("BOTTOMPADDING", (0, 0), (-1, -1), 6),
            ]))
            flow += [table, Spacer(1, 9)]
            continue
        if line.startswith("```"):
            number += 1
            source = []
            while number < len(lines) and not lines[number].startswith("```"):
                source.append(lines[number])
                number += 1
            flow.append(Preformatted("\n".join(source), styles["code"], maxLineLength=90))
            number += 1
            continue
        image = re.fullmatch(r"!\[([^\]]+)\]\(([^)]+)\)", line)
        if image:
            picture = args.markdown.parent / image.group(2)
            with PILImage.open(picture) as im:
                w, h = im.size
            factor = min(width / w, (175 * mm) / h)
            flow.append(KeepTogether([Image(str(picture), width=w * factor, height=h * factor),
                                     Paragraph(plain(image.group(1)) + "（实际运行截图）", styles["caption"])]))
            number += 1
            continue
        heading = re.fullmatch(r"(#{1,3}) (.+)", line)
        if heading:
            key = {1: "title", 2: "h1", 3: "h2"}[len(heading.group(1))]
            flow.append(Paragraph(plain(heading.group(2)), styles[key]))
        else:
            flow.append(Paragraph(plain(line), styles["body"]))
        number += 1

    def furniture(canvas, doc):
        canvas.saveState()
        canvas.setFont("CNBody", 8)
        canvas.setFillColor(colors.HexColor("#52514e"))
        canvas.drawString(18 * mm, A4[1] - 12 * mm, "计算机法学 · 第10次打卡作业 · 法律知识图谱")
        canvas.setStrokeColor(colors.HexColor("#d6dde3"))
        canvas.setLineWidth(.4)
        canvas.line(18 * mm, A4[1] - 14 * mm, A4[0] - 18 * mm, A4[1] - 14 * mm)
        canvas.drawCentredString(A4[0] / 2, 11 * mm, f"第 {doc.page} 页")
        canvas.restoreState()

    args.out.parent.mkdir(parents=True, exist_ok=True)
    doc = SimpleDocTemplate(str(args.out), pagesize=A4, leftMargin=18 * mm, rightMargin=18 * mm,
                            topMargin=20 * mm, bottomMargin=18 * mm, title="在民事类案检索基础上构建法律知识图谱",
                            author="刘佳泽 2026212595")
    doc.build(flow, onFirstPage=furniture, onLaterPages=furniture)
    print("Created", args.out, args.out.stat().st_size, "bytes")


if __name__ == "__main__":
    main()
