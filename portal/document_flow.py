"""Versioned DOCX generation for Fabra document agents."""
from __future__ import annotations

import json
import re
from pathlib import Path

from docx import Document
from docx.enum.section import WD_SECTION
from docx.enum.table import WD_ALIGN_VERTICAL, WD_TABLE_ALIGNMENT
from docx.enum.text import WD_ALIGN_PARAGRAPH
from docx.oxml import OxmlElement
from docx.oxml.ns import qn
from docx.shared import Cm, Pt, RGBColor

import workspace_core as W

DOCX_MIME = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"


def _state(order_number: str):
    ws = W.get_workspace(order_number)
    if not ws:
        raise ValueError("workspace missing")
    root = W.workspace_dir(ws["workspace_id"])
    state = root / "state" / "document.json"
    return root, state


def latest(order_number: str) -> dict:
    _, state_path = _state(order_number)
    if not state_path.exists():
        return {"ok": True, "exists": False, "message": "Предыдущей версии документа нет."}
    state = json.loads(state_path.read_text(encoding="utf-8"))
    return {
        "ok": True,
        "exists": True,
        "version": int(state.get("version") or 1),
        "title": state.get("title") or "Документ",
        "content": state.get("content") or "",
        "filename": state.get("filename") or "document.docx",
    }


def template(order_number: str) -> dict:
    ws = W.get_workspace(order_number)
    if not ws:
        raise ValueError("workspace missing")
    slug = str(ws.get("agent_slug") or "").strip()
    if not slug:
        raise ValueError("agent slug missing")
    import engine as E
    path = E.AGENTS_DIR / slug / "template.md"
    if not path.is_file():
        raise ValueError("document template missing")
    content = path.read_text(encoding="utf-8")
    return {"ok": True, "slug": slug, "content": content}


def read_input(order_number: str, args: dict) -> dict:
    root, _ = _state(order_number)
    rel = str(args.get("path") or "").strip()
    path = (root / rel).resolve()
    if root.resolve() not in path.parents or not path.is_file():
        raise ValueError("document.read_input requires an existing workspace file")
    suffix = path.suffix.lower()
    if suffix == ".docx":
        doc = Document(str(path))
        chunks = [p.text.strip() for p in doc.paragraphs if p.text.strip()]
        for table in doc.tables:
            for row in table.rows:
                chunks.append(" | ".join(cell.text.strip() for cell in row.cells))
        text = "\n".join(chunks)
    elif suffix == ".pdf":
        from pypdf import PdfReader
        text = "\n\n".join((page.extract_text() or "").strip() for page in PdfReader(str(path)).pages)
    elif suffix in (".txt", ".md", ".csv"):
        text = path.read_text(encoding="utf-8", errors="replace")
    else:
        raise ValueError("supported inputs: DOCX, PDF, TXT, MD, CSV")
    return {"ok": True, "path": rel, "chars": len(text), "text": text[:120000]}


def _safe_stem(value: str) -> str:
    value = Path(str(value or "document.docx")).stem
    value = re.sub(r"[^a-zA-Z0-9а-яА-ЯёЁ_-]+", "-", value).strip("-_")
    return (value or "document")[:80]


def _font(run, size=11, bold=False, color="000000"):
    run.font.name = "Arial"
    run._element.get_or_add_rPr().rFonts.set(qn("w:eastAsia"), "Arial")
    run.font.size = Pt(size)
    run.font.bold = bold
    run.font.color.rgb = RGBColor.from_string(color)


def _set_cell_shading(cell, fill: str):
    tc_pr = cell._tc.get_or_add_tcPr()
    shd = OxmlElement("w:shd")
    shd.set(qn("w:fill"), fill)
    tc_pr.append(shd)


def _set_cell_margins(cell, top=100, start=120, bottom=100, end=120):
    tc = cell._tc
    tc_pr = tc.get_or_add_tcPr()
    tc_mar = tc_pr.first_child_found_in("w:tcMar")
    if tc_mar is None:
        tc_mar = OxmlElement("w:tcMar")
        tc_pr.append(tc_mar)
    for name, value in (("top", top), ("start", start), ("bottom", bottom), ("end", end)):
        node = OxmlElement("w:" + name)
        node.set(qn("w:w"), str(value))
        node.set(qn("w:type"), "dxa")
        tc_mar.append(node)


def _style_document(doc: Document):
    sec = doc.sections[0]
    sec.top_margin = Cm(2.0)
    sec.bottom_margin = Cm(2.0)
    sec.left_margin = Cm(2.2)
    sec.right_margin = Cm(2.0)
    styles = doc.styles
    normal = styles["Normal"]
    normal.font.name = "Arial"
    normal._element.rPr.rFonts.set(qn("w:eastAsia"), "Arial")
    normal.font.size = Pt(11)
    normal.paragraph_format.space_after = Pt(6)
    normal.paragraph_format.line_spacing = 1.15
    for name, size in (("Title", 20), ("Heading 1", 15), ("Heading 2", 12)):
        st = styles[name]
        st.font.name = "Arial"
        st._element.rPr.rFonts.set(qn("w:eastAsia"), "Arial")
        st.font.size = Pt(size)
        st.font.bold = True
        st.font.color.rgb = RGBColor(0, 0, 0)
        st.paragraph_format.space_before = Pt(10 if name != "Title" else 0)
        st.paragraph_format.space_after = Pt(6)
        if name == "Title":
            p_pr = st._element.get_or_add_pPr()
            border = p_pr.find(qn("w:pBdr"))
            if border is not None:
                p_pr.remove(border)


def _inline(paragraph, text: str):
    parts = re.split(r"(\*\*.+?\*\*)", text)
    for part in parts:
        if not part:
            continue
        bold = part.startswith("**") and part.endswith("**")
        run = paragraph.add_run(part[2:-2] if bold else part)
        _font(run, bold=bold)


def _add_table(doc: Document, rows: list[list[str]]):
    if not rows:
        return
    width = max(len(r) for r in rows)
    table = doc.add_table(rows=0, cols=width)
    table.alignment = WD_TABLE_ALIGNMENT.CENTER
    table.style = "Table Grid"
    for ridx, row in enumerate(rows):
        cells = table.add_row().cells
        for cidx in range(width):
            cell = cells[cidx]
            cell.vertical_alignment = WD_ALIGN_VERTICAL.CENTER
            _set_cell_margins(cell)
            value = row[cidx].strip() if cidx < len(row) else ""
            p = cell.paragraphs[0]
            p.paragraph_format.space_after = Pt(0)
            _inline(p, value)
            if ridx == 0:
                _set_cell_shading(cell, "1F4E78")
                for run in p.runs:
                    _font(run, size=10, bold=True, color="FFFFFF")
            else:
                if ridx % 2 == 0:
                    _set_cell_shading(cell, "F2F6FA")
                for run in p.runs:
                    _font(run, size=10)


def _markdown_to_docx(title: str, content: str, out: Path):
    doc = Document()
    _style_document(doc)
    p = doc.add_paragraph(style="Title")
    p.alignment = WD_ALIGN_PARAGRAPH.LEFT
    _inline(p, title)

    lines = content.replace("\r\n", "\n").split("\n")
    first = next((idx for idx, value in enumerate(lines) if value.strip()), None)
    if first is not None and re.sub(r"^#+\s*", "", lines[first].strip()).strip().casefold() == title.casefold():
        lines[first] = ""
    i = 0
    while i < len(lines):
        raw = lines[i].rstrip()
        text = raw.strip()
        if not text:
            i += 1
            continue
        if text.startswith("|") and text.endswith("|"):
            table_rows = []
            while i < len(lines):
                line = lines[i].strip()
                if not (line.startswith("|") and line.endswith("|")):
                    break
                cells = [x.strip() for x in line.strip("|").split("|")]
                if not all(re.fullmatch(r":?-{3,}:?", x or "") for x in cells):
                    table_rows.append(cells)
                i += 1
            _add_table(doc, table_rows)
            continue
        if text.startswith("### "):
            p = doc.add_paragraph(style="Heading 2"); _inline(p, text[4:])
        elif text.startswith("## "):
            p = doc.add_paragraph(style="Heading 1"); _inline(p, text[3:])
        elif text.startswith("# "):
            p = doc.add_paragraph(style="Heading 1"); _inline(p, text[2:])
        elif re.match(r"^[-*]\s+", text):
            p = doc.add_paragraph(style="List Bullet"); _inline(p, re.sub(r"^[-*]\s+", "", text))
        elif re.match(r"^\d+[.)]\s+", text):
            p = doc.add_paragraph(style="List Number"); _inline(p, re.sub(r"^\d+[.)]\s+", "", text))
        else:
            p = doc.add_paragraph(); _inline(p, text)
        i += 1

    for section in doc.sections:
        footer = section.footer.paragraphs[0]
        footer.alignment = WD_ALIGN_PARAGRAPH.CENTER
        run = footer.add_run("Fabra · редактируемый документ")
        _font(run, size=8, color="777777")
    out.parent.mkdir(parents=True, exist_ok=True)
    doc.save(str(out))


def create_docx(order_number: str, args: dict) -> dict:
    root, state_path = _state(order_number)
    title = str(args.get("title") or "Документ").strip()[:180]
    content = str(args.get("content") or "").strip()
    if len(content) < 100:
        raise ValueError("document.create_docx requires complete document content")
    previous = {}
    if state_path.exists():
        previous = json.loads(state_path.read_text(encoding="utf-8"))
    version = int(previous.get("version") or 0) + 1
    stem = _safe_stem(args.get("filename") or previous.get("base_stem") or previous.get("filename") or "document.docx")
    filename = f"{stem}-v{version}.docx"
    out = root / "downloads" / filename
    _markdown_to_docx(title, content, out)
    state = {"version": version, "title": title, "content": content, "filename": filename, "base_stem": stem}
    state_path.parent.mkdir(parents=True, exist_ok=True)
    state_path.write_text(json.dumps(state, ensure_ascii=False, indent=2), encoding="utf-8")
    artifact = W.create_artifact(order_number, out, "document", filename, DOCX_MIME, {"version": version, "title": title})
    return {"ok": True, "version": version, "path": str(out.relative_to(root)), "artifact": artifact}
