from __future__ import annotations

import re
import posixpath
import zipfile
from datetime import datetime, timezone
from io import BytesIO
from typing import Any
import xml.etree.ElementTree as ET


WORD_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"
REL_NS = "http://schemas.openxmlformats.org/package/2006/relationships"
CONTENT_TYPES_NS = "http://schemas.openxmlformats.org/package/2006/content-types"
MAX_DOCX_BYTES = 8_000_000
MAX_DOCUMENT_BLOCKS = 500
MAX_TABLE_ROWS = 100
MAX_TABLE_COLUMNS = 8

ET.register_namespace("w", WORD_NS)
ET.register_namespace("cp", "http://schemas.openxmlformats.org/package/2006/metadata/core-properties")
ET.register_namespace("dc", "http://purl.org/dc/elements/1.1/")
ET.register_namespace("dcterms", "http://purl.org/dc/terms/")
ET.register_namespace("xsi", "http://www.w3.org/2001/XMLSchema-instance")


def build_docx_markdown(markdown: str, title: str) -> bytes:
    if not isinstance(markdown, str) or not markdown.strip():
        raise ValueError("A Word document needs non-empty Markdown content.")
    if len(markdown) > 500_000:
        raise ValueError("Word document content exceeds 500000 characters.")
    _validate_xml_text(markdown)
    _validate_xml_text(title)
    blocks = _parse_markdown(markdown)
    if not blocks:
        raise ValueError("The Markdown contains no document content.")

    document = _document_xml(blocks, title)
    numbering = _numbering_xml(blocks)
    package = BytesIO()
    with zipfile.ZipFile(package, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=6) as archive:
        archive.writestr("[Content_Types].xml", _content_types_xml())
        archive.writestr("_rels/.rels", _package_relationships_xml())
        archive.writestr("docProps/core.xml", _core_properties_xml(title))
        archive.writestr("docProps/app.xml", _app_properties_xml())
        archive.writestr("word/document.xml", _xml_bytes(document))
        archive.writestr("word/styles.xml", _styles_xml())
        archive.writestr("word/numbering.xml", _xml_bytes(numbering))
        archive.writestr("word/_rels/document.xml.rels", _document_relationships_xml())
    payload = package.getvalue()
    if len(payload) > MAX_DOCX_BYTES:
        raise ValueError("The generated Word document exceeds the 8 MB package limit.")
    return payload


def validate_docx_package(payload: bytes) -> None:
    if not isinstance(payload, bytes) or not payload or len(payload) > MAX_DOCX_BYTES:
        raise ValueError("The generated Word document has an invalid package size.")
    required = {
        "[Content_Types].xml", "_rels/.rels", "docProps/core.xml", "docProps/app.xml",
        "word/document.xml", "word/styles.xml", "word/numbering.xml", "word/_rels/document.xml.rels",
    }
    try:
        with zipfile.ZipFile(BytesIO(payload), "r") as archive:
            names = set(archive.namelist())
            if not required <= names:
                raise ValueError("The generated Word document is missing required package parts.")
            if archive.testzip() is not None:
                raise ValueError("The generated Word document contains a damaged package part.")
            expanded = 0
            roots: dict[str, ET.Element] = {}
            for info in archive.infolist():
                expanded += info.file_size
                if expanded > 16_000_000:
                    raise ValueError("The generated Word document exceeds the expanded package limit.")
                if info.filename.endswith((".xml", ".rels")):
                    roots[info.filename] = ET.fromstring(archive.read(info.filename))
    except (zipfile.BadZipFile, ET.ParseError, OSError) as exc:
        raise ValueError(f"The generated Word document is not a valid OOXML package: {type(exc).__name__}.") from exc

    document_root = roots.get("word/document.xml")
    if document_root is None or document_root.tag != _w("document") or document_root.find(_w("body")) is None:
        raise ValueError("The generated Word document has no readable document body.")
    styles_root = roots.get("word/styles.xml")
    if styles_root is None or styles_root.tag != _w("styles"):
        raise ValueError("The generated Word document has malformed styles.")
    style_ids = {
        style.get(_w("styleId"))
        for style in styles_root.findall(_w("style"))
        if style.get(_w("styleId"))
    }
    if any(
        style.get(_w("val")) not in style_ids
        for style in document_root.findall(f".//{_w('pStyle')}")
    ):
        raise ValueError("The generated Word document refers to an unknown paragraph style.")
    numbering_root = roots.get("word/numbering.xml")
    if numbering_root is None or numbering_root.tag != _w("numbering"):
        raise ValueError("The generated Word document has malformed numbering definitions.")
    abstract_ids = {
        definition.get(_w("abstractNumId"))
        for definition in numbering_root.findall(_w("abstractNum"))
    }
    numbering_ids: set[str] = set()
    for definition in numbering_root.findall(_w("num")):
        num_id = definition.get(_w("numId"))
        abstract_id = definition.find(_w("abstractNumId"))
        if not num_id or num_id in numbering_ids or abstract_id is None or abstract_id.get(_w("val")) not in abstract_ids:
            raise ValueError("The generated Word document has an invalid numbering reference.")
        numbering_ids.add(num_id)
    if any(
        num_id.get(_w("val")) not in numbering_ids
        for num_id in document_root.findall(f".//{_w('numPr')}/{_w('numId')}")
    ):
        raise ValueError("The generated Word document refers to an unknown numbering definition.")
    content_types = roots.get("[Content_Types].xml")
    if content_types is None or content_types.tag != f"{{{CONTENT_TYPES_NS}}}Types":
        raise ValueError("The generated Word document has malformed content types.")
    overrides = {
        item.get("PartName"): item.get("ContentType")
        for item in content_types.findall(f"{{{CONTENT_TYPES_NS}}}Override")
    }
    required_types = {
        "/word/document.xml": "application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml",
        "/word/styles.xml": "application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml",
        "/word/numbering.xml": "application/vnd.openxmlformats-officedocument.wordprocessingml.numbering+xml",
    }
    if any(overrides.get(name) != content_type for name, content_type in required_types.items()):
        raise ValueError("The generated Word document has incorrect content-type declarations.")
    for relationship_name in ("_rels/.rels", "word/_rels/document.xml.rels"):
        root = roots.get(relationship_name)
        if root is None or root.tag != f"{{{REL_NS}}}Relationships":
            raise ValueError("The generated Word document has a malformed relationship part.")
        source_directory = "" if relationship_name == "_rels/.rels" else "word"
        relationship_ids: set[str] = set()
        for relationship in root.findall(f"{{{REL_NS}}}Relationship"):
            relationship_id = relationship.get("Id", "")
            target = relationship.get("Target", "")
            if not relationship_id or relationship_id in relationship_ids or not target:
                raise ValueError("The generated Word document has an invalid relationship entry.")
            relationship_ids.add(relationship_id)
            if relationship.get("TargetMode") == "External":
                continue
            resolved = posixpath.normpath(posixpath.join(source_directory, target.lstrip("/")))
            if resolved == ".." or resolved.startswith("../") or resolved not in names:
                raise ValueError("The generated Word document has a broken internal relationship.")


def verify_markdown_text(markdown: str, extracted_text: str) -> bool:
    """Confirm that the generated DOCX preserves all source words in order."""
    expected = [token for block in _parse_markdown(markdown) for token in _block_tokens(block)]
    actual = _tokens(extracted_text)
    cursor = 0
    for token in expected:
        while cursor < len(actual) and actual[cursor] != token:
            cursor += 1
        if cursor >= len(actual):
            return False
        cursor += 1
    return bool(expected)


def _parse_markdown(markdown: str) -> list[dict[str, Any]]:
    lines = markdown.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    blocks: list[dict[str, Any]] = []
    list_group = 0
    index = 0

    def add(block: dict[str, Any]) -> None:
        if len(blocks) >= MAX_DOCUMENT_BLOCKS:
            raise ValueError(f"Word documents support at most {MAX_DOCUMENT_BLOCKS} content blocks.")
        blocks.append(block)

    while index < len(lines):
        line = lines[index]
        if not line.strip():
            index += 1
            continue

        heading = re.match(r"^\s{0,3}(#{1,6})\s+(.+?)\s*#*\s*$", line)
        if heading:
            add({"kind": "heading", "level": len(heading.group(1)), "text": heading.group(2).strip()})
            index += 1
            continue

        if index + 1 < len(lines):
            header_cells = _table_cells(line)
            divider_cells = _table_cells(lines[index + 1])
            if (
                header_cells is not None and divider_cells is not None
                and len(header_cells) == len(divider_cells)
                and 1 <= len(header_cells) <= MAX_TABLE_COLUMNS
                and all(re.fullmatch(r":?-{3,}:?", cell.replace(" ", "")) for cell in divider_cells)
            ):
                rows = [header_cells]
                index += 2
                while index < len(lines) and lines[index].strip() and "|" in lines[index]:
                    cells = _table_cells(lines[index])
                    if cells is None or len(cells) != len(header_cells):
                        raise ValueError("Every Word document table row must match its header column count.")
                    rows.append(cells)
                    if len(rows) > MAX_TABLE_ROWS:
                        raise ValueError(f"Word document tables support at most {MAX_TABLE_ROWS} rows.")
                    index += 1
                add({"kind": "table", "rows": rows})
                continue

        quote = re.match(r"^\s{0,3}>\s?(.*)$", line)
        if quote:
            text_parts = []
            while index < len(lines):
                match = re.match(r"^\s{0,3}>\s?(.*)$", lines[index])
                if not match:
                    break
                text_parts.append(match.group(1).strip())
                index += 1
            add({"kind": "quote", "text": " ".join(part for part in text_parts if part)})
            continue

        list_match = _list_item(line)
        if list_match:
            list_kind = list_match[0]
            group = list_group
            list_group += 1
            while index < len(lines):
                item = _list_item(lines[index])
                if not item or item[0] != list_kind:
                    break
                add({"kind": list_kind, "text": item[1], "list_group": group})
                index += 1
            continue

        paragraph_parts = []
        while index < len(lines) and lines[index].strip():
            if _starts_block(lines, index):
                break
            paragraph_parts.append(lines[index].strip())
            index += 1
        if paragraph_parts:
            add({"kind": "paragraph", "text": " ".join(paragraph_parts)})
        else:
            add({"kind": "paragraph", "text": lines[index].strip()})
            index += 1

    return blocks


def _starts_block(lines: list[str], index: int) -> bool:
    line = lines[index]
    if re.match(r"^\s{0,3}#{1,6}\s+", line) or re.match(r"^\s{0,3}>\s?", line) or _list_item(line):
        return True
    if index + 1 < len(lines):
        header = _table_cells(line)
        divider = _table_cells(lines[index + 1])
        return bool(
            header is not None and divider is not None and len(header) == len(divider)
            and 1 <= len(header) <= MAX_TABLE_COLUMNS
            and all(re.fullmatch(r":?-{3,}:?", cell.replace(" ", "")) for cell in divider)
        )
    return False


def _list_item(line: str) -> tuple[str, str] | None:
    bullet = re.match(r"^\s{0,3}[-*+]\s+(.+?)\s*$", line)
    if bullet:
        return "bullet", bullet.group(1)
    numbered = re.match(r"^\s{0,3}\d{1,3}[.)]\s+(.+?)\s*$", line)
    if numbered:
        return "numbered", numbered.group(1)
    return None


def _table_cells(line: str) -> list[str] | None:
    if "|" not in line:
        return None
    value = line.strip()
    if value.startswith("|"):
        value = value[1:]
    if value.endswith("|") and not value.endswith("\\|"):
        value = value[:-1]
    cells: list[str] = []
    current: list[str] = []
    escaped = False
    for character in value:
        if escaped:
            current.append(character)
            escaped = False
        elif character == "\\":
            escaped = True
        elif character == "|":
            cells.append("".join(current).strip())
            current.clear()
        else:
            current.append(character)
    if escaped:
        current.append("\\")
    cells.append("".join(current).strip())
    return cells


def _document_xml(blocks: list[dict[str, Any]], title: str) -> ET.Element:
    document = ET.Element(_w("document"))
    body = ET.SubElement(document, _w("body"))
    group_ids = {block.get("list_group") for block in blocks if block.get("kind") in {"bullet", "numbered"}}
    numbering_ids = {group_id: index + 1 for index, group_id in enumerate(sorted(group_ids))}
    if not any(block.get("kind") == "heading" and block.get("level") == 1 for block in blocks):
        title_paragraph = ET.SubElement(body, _w("p"))
        title_properties = ET.SubElement(title_paragraph, _w("pPr"))
        title_style = ET.SubElement(title_properties, _w("pStyle"))
        title_style.set(_w("val"), "Title")
        display_title = re.sub(r"[-_]+", " ", title).strip()
        _append_inline_runs(title_paragraph, display_title or "Jarvis document")

    for block in blocks:
        kind = block["kind"]
        if kind == "table":
            _append_table(body, block["rows"])
            continue
        paragraph = ET.SubElement(body, _w("p"))
        p_pr = ET.SubElement(paragraph, _w("pPr"))
        style_id = None
        if kind == "heading":
            style_id = f"Heading{min(6, max(1, int(block['level'])))}"
        elif kind == "quote":
            style_id = "Quote"
        elif kind in {"bullet", "numbered"}:
            style_id = "ListParagraph"
        if style_id:
            style = ET.SubElement(p_pr, _w("pStyle"))
            style.set(_w("val"), style_id)
        if kind in {"bullet", "numbered"}:
            num_pr = ET.SubElement(p_pr, _w("numPr"))
            ilvl = ET.SubElement(num_pr, _w("ilvl"))
            ilvl.set(_w("val"), "0")
            num_id = ET.SubElement(num_pr, _w("numId"))
            num_id.set(_w("val"), str(numbering_ids[block["list_group"]]))
        _append_inline_runs(paragraph, block.get("text", ""), quote=kind == "quote")

    section = ET.SubElement(body, _w("sectPr"))
    page_size = ET.SubElement(section, _w("pgSz"))
    page_size.set(_w("w"), "12240")
    page_size.set(_w("h"), "15840")
    margins = ET.SubElement(section, _w("pgMar"))
    for name, value in (("top", "1080"), ("right", "1080"), ("bottom", "1080"), ("left", "1080"), ("header", "540"), ("footer", "540")):
        margins.set(_w(name), value)
    return document


def _append_table(body: ET.Element, rows: list[list[str]]) -> None:
    table = ET.SubElement(body, _w("tbl"))
    properties = ET.SubElement(table, _w("tblPr"))
    style = ET.SubElement(properties, _w("tblStyle"))
    style.set(_w("val"), "TableGrid")
    width = ET.SubElement(properties, _w("tblW"))
    width.set(_w("w"), "0")
    width.set(_w("type"), "auto")
    borders = ET.SubElement(properties, _w("tblBorders"))
    for edge in ("top", "left", "bottom", "right", "insideH", "insideV"):
        border = ET.SubElement(borders, _w(edge))
        border.set(_w("val"), "single")
        border.set(_w("sz"), "4")
        border.set(_w("space"), "0")
        border.set(_w("color"), "B7C3D0")
    column_count = len(rows[0])
    grid = ET.SubElement(table, _w("tblGrid"))
    column_width = str(9360 // column_count)
    for _ in range(column_count):
        column = ET.SubElement(grid, _w("gridCol"))
        column.set(_w("w"), column_width)

    for row_index, values in enumerate(rows):
        row = ET.SubElement(table, _w("tr"))
        if row_index == 0:
            row_properties = ET.SubElement(row, _w("trPr"))
            ET.SubElement(row_properties, _w("tblHeader"))
        for value in values:
            cell = ET.SubElement(row, _w("tc"))
            cell_properties = ET.SubElement(cell, _w("tcPr"))
            cell_width = ET.SubElement(cell_properties, _w("tcW"))
            cell_width.set(_w("w"), column_width)
            cell_width.set(_w("type"), "dxa")
            if row_index == 0:
                shading = ET.SubElement(cell_properties, _w("shd"))
                shading.set(_w("fill"), "DCE6F1")
                shading.set(_w("val"), "clear")
            paragraph = ET.SubElement(cell, _w("p"))
            _append_inline_runs(paragraph, value, bold=row_index == 0)


def _append_inline_runs(parent: ET.Element, text: str, *, quote: bool = False, bold: bool = False) -> None:
    pattern = re.compile(
        r"\[([^\]]+)\]\((https?://[^)\s]+)\)|\*\*(.+?)\*\*|__(.+?)__|(?<!\*)\*([^*\n]+)\*|(?<!_)_([^_\n]+)_|`([^`]+)`"
    )
    cursor = 0
    for match in pattern.finditer(text):
        if match.start() > cursor:
            _append_run(parent, text[cursor:match.start()], quote=quote, bold=bold)
        if match.group(1) is not None:
            _append_run(parent, match.group(1), quote=quote, bold=bold)
            _append_run(parent, f" ({match.group(2)})", quote=quote, bold=bold)
        elif match.group(3) is not None or match.group(4) is not None:
            _append_run(parent, match.group(3) or match.group(4), quote=quote, bold=True)
        elif match.group(5) is not None or match.group(6) is not None:
            _append_run(parent, match.group(5) or match.group(6), quote=quote, italic=True)
        else:
            _append_run(parent, match.group(7), quote=quote, code=True)
        cursor = match.end()
    if cursor < len(text):
        _append_run(parent, text[cursor:], quote=quote, bold=bold)
    if cursor == 0 and not text:
        _append_run(parent, "")


def _append_run(parent: ET.Element, text: str, *, quote: bool = False, bold: bool = False, italic: bool = False, code: bool = False) -> None:
    run = ET.SubElement(parent, _w("r"))
    properties = ET.SubElement(run, _w("rPr"))
    if bold:
        ET.SubElement(properties, _w("b"))
    if italic or quote:
        ET.SubElement(properties, _w("i"))
    if quote:
        color = ET.SubElement(properties, _w("color"))
        color.set(_w("val"), "596579")
    if code:
        fonts = ET.SubElement(properties, _w("rFonts"))
        fonts.set(_w("ascii"), "Consolas")
        fonts.set(_w("hAnsi"), "Consolas")
        shading = ET.SubElement(properties, _w("shd"))
        shading.set(_w("fill"), "F1F3F5")
        shading.set(_w("val"), "clear")
    node = ET.SubElement(run, _w("t"))
    if text[:1].isspace() or text[-1:].isspace():
        node.set("{http://www.w3.org/XML/1998/namespace}space", "preserve")
    node.text = text


def _numbering_xml(blocks: list[dict[str, Any]]) -> ET.Element:
    root = ET.Element(_w("numbering"))
    group_types: dict[int, str] = {}
    for block in blocks:
        if block.get("kind") in {"bullet", "numbered"}:
            group_types[int(block["list_group"])] = str(block["kind"])
    abstract_ids = {"bullet": 0, "numbered": 1}
    for kind, abstract_id in abstract_ids.items():
        abstract = ET.SubElement(root, _w("abstractNum"))
        abstract.set(_w("abstractNumId"), str(abstract_id))
        multi = ET.SubElement(abstract, _w("multiLevelType"))
        multi.set(_w("val"), "singleLevel")
        level = ET.SubElement(abstract, _w("lvl"))
        level.set(_w("ilvl"), "0")
        start = ET.SubElement(level, _w("start"))
        start.set(_w("val"), "1")
        number_format = ET.SubElement(level, _w("numFmt"))
        number_format.set(_w("val"), "bullet" if kind == "bullet" else "decimal")
        level_text = ET.SubElement(level, _w("lvlText"))
        level_text.set(_w("val"), "•" if kind == "bullet" else "%1.")
        justification = ET.SubElement(level, _w("lvlJc"))
        justification.set(_w("val"), "left")
        p_pr = ET.SubElement(level, _w("pPr"))
        tabs = ET.SubElement(p_pr, _w("tabs"))
        tab = ET.SubElement(tabs, _w("tab"))
        tab.set(_w("val"), "num")
        tab.set(_w("pos"), "720")
        indent = ET.SubElement(p_pr, _w("ind"))
        indent.set(_w("left"), "720")
        indent.set(_w("hanging"), "360")
        if kind == "bullet":
            run_properties = ET.SubElement(level, _w("rPr"))
            fonts = ET.SubElement(run_properties, _w("rFonts"))
            fonts.set(_w("ascii"), "Arial")
            fonts.set(_w("hAnsi"), "Arial")
    for group_id, kind in group_types.items():
        numbering = ET.SubElement(root, _w("num"))
        num_id = group_id + 1
        numbering.set(_w("numId"), str(num_id))
        abstract_id = ET.SubElement(numbering, _w("abstractNumId"))
        abstract_id.set(_w("val"), str(abstract_ids[kind]))
    return root


def _styles_xml() -> bytes:
    return b'''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:styles xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main">
  <w:docDefaults>
    <w:rPrDefault><w:rPr><w:rFonts w:ascii="Arial" w:hAnsi="Arial"/><w:sz w:val="22"/><w:color w:val="202124"/></w:rPr></w:rPrDefault>
    <w:pPrDefault><w:pPr><w:spacing w:after="140" w:line="276" w:lineRule="auto"/></w:pPr></w:pPrDefault>
  </w:docDefaults>
  <w:style w:type="paragraph" w:default="1" w:styleId="Normal"><w:name w:val="Normal"/></w:style>
  <w:style w:type="paragraph" w:styleId="Title"><w:name w:val="Title"/><w:basedOn w:val="Normal"/><w:rPr><w:b/><w:sz w:val="36"/><w:color w:val="17365D"/></w:rPr></w:style>
  <w:style w:type="paragraph" w:styleId="Quote"><w:name w:val="Quote"/><w:basedOn w:val="Normal"/><w:pPr><w:ind w:left="360"/><w:spacing w:before="80" w:after="180"/></w:pPr><w:rPr><w:i/><w:color w:val="596579"/></w:rPr></w:style>
  <w:style w:type="paragraph" w:styleId="ListParagraph"><w:name w:val="List Paragraph"/><w:basedOn w:val="Normal"/><w:pPr><w:ind w:left="720"/></w:pPr></w:style>
  <w:style w:type="paragraph" w:styleId="Heading1"><w:name w:val="heading 1"/><w:basedOn w:val="Normal"/><w:next w:val="Normal"/><w:qFormat/><w:pPr><w:keepNext/><w:spacing w:before="300" w:after="120"/><w:outlineLvl w:val="0"/></w:pPr><w:rPr><w:b/><w:sz w:val="32"/><w:color w:val="17365D"/></w:rPr></w:style>
  <w:style w:type="paragraph" w:styleId="Heading2"><w:name w:val="heading 2"/><w:basedOn w:val="Normal"/><w:next w:val="Normal"/><w:qFormat/><w:pPr><w:keepNext/><w:spacing w:before="240" w:after="100"/><w:outlineLvl w:val="1"/></w:pPr><w:rPr><w:b/><w:sz w:val="28"/><w:color w:val="24527A"/></w:rPr></w:style>
  <w:style w:type="paragraph" w:styleId="Heading3"><w:name w:val="heading 3"/><w:basedOn w:val="Normal"/><w:next w:val="Normal"/><w:qFormat/><w:pPr><w:keepNext/><w:spacing w:before="180" w:after="80"/><w:outlineLvl w:val="2"/></w:pPr><w:rPr><w:b/><w:sz w:val="24"/><w:color w:val="24527A"/></w:rPr></w:style>
  <w:style w:type="paragraph" w:styleId="Heading4"><w:name w:val="heading 4"/><w:basedOn w:val="Normal"/><w:pPr><w:keepNext/><w:outlineLvl w:val="3"/></w:pPr><w:rPr><w:b/><w:sz w:val="22"/></w:rPr></w:style>
  <w:style w:type="paragraph" w:styleId="Heading5"><w:name w:val="heading 5"/><w:basedOn w:val="Normal"/><w:pPr><w:keepNext/><w:outlineLvl w:val="4"/></w:pPr><w:rPr><w:b/><w:i/><w:sz w:val="22"/></w:rPr></w:style>
  <w:style w:type="paragraph" w:styleId="Heading6"><w:name w:val="heading 6"/><w:basedOn w:val="Normal"/><w:pPr><w:keepNext/><w:outlineLvl w:val="5"/></w:pPr><w:rPr><w:i/><w:sz w:val="22"/></w:rPr></w:style>
</w:styles>'''


def _content_types_xml() -> bytes:
    return b'''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
  <Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
  <Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>
  <Override PartName="/word/numbering.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.numbering+xml"/>
  <Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>
  <Override PartName="/docProps/app.xml" ContentType="application/vnd.openxmlformats-officedocument.extended-properties+xml"/>
</Types>'''


def _package_relationships_xml() -> bytes:
    return b'''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>
  <Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" Target="docProps/core.xml"/>
  <Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/extended-properties" Target="docProps/app.xml"/>
</Relationships>'''


def _document_relationships_xml() -> bytes:
    return b'''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>
  <Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/numbering" Target="numbering.xml"/>
</Relationships>'''


def _core_properties_xml(title: str) -> bytes:
    ns = {
        "cp": "http://schemas.openxmlformats.org/package/2006/metadata/core-properties",
        "dc": "http://purl.org/dc/elements/1.1/",
        "dcterms": "http://purl.org/dc/terms/",
        "xsi": "http://www.w3.org/2001/XMLSchema-instance",
    }
    root = ET.Element(f"{{{ns['cp']}}}coreProperties")
    ET.SubElement(root, f"{{{ns['dc']}}}title").text = title
    ET.SubElement(root, f"{{{ns['dc']}}}creator").text = "Jarvis"
    ET.SubElement(root, f"{{{ns['cp']}}}lastModifiedBy").text = "Jarvis"
    modified = ET.SubElement(root, f"{{{ns['dcterms']}}}modified")
    modified.set(f"{{{ns['xsi']}}}type", "dcterms:W3CDTF")
    modified.text = datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    return _xml_bytes(root)


def _app_properties_xml() -> bytes:
    return b'''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties" xmlns:vt="http://schemas.openxmlformats.org/officeDocument/2006/docPropsVTypes">
  <Application>Jarvis</Application>
</Properties>'''


def _block_tokens(block: dict[str, Any]) -> list[str]:
    if block.get("kind") == "table":
        values = [cell for row in block.get("rows", []) for cell in row]
    else:
        values = [str(block.get("text", ""))]
    return [token for value in values for token in _tokens(value)]


def _tokens(value: str) -> list[str]:
    return [token.casefold() for token in re.findall(r"[^\W_]+", value, flags=re.UNICODE)]


def _validate_xml_text(value: str) -> None:
    for character in value:
        point = ord(character)
        if point in {0x9, 0xA, 0xD}:
            continue
        if point < 0x20 or 0xD800 <= point <= 0xDFFF or point in {0xFFFE, 0xFFFF}:
            raise ValueError("Word document text contains a character that XML cannot represent.")


def _w(local_name: str) -> str:
    return f"{{{WORD_NS}}}{local_name}"


def _xml_bytes(root: ET.Element) -> bytes:
    return ET.tostring(root, encoding="utf-8", xml_declaration=True)
