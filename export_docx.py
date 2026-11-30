#!/usr/bin/env python3
"""Export 'The State of the Prisons' into a print-ready A4 Word (.docx) book.

Designed specifically for:
  1. Direct translation into Russian (Word / DeepL / Google Docs / CAT tools)
     while preserving all headings, tables, and real bottom-of-page footnotes.
  2. Clean printing on standard A4 paper (210 x 297 mm) with mirror margins,
     page numbers, repeating table headers, two-column Index, and clickable
     Table of Contents + cross-references.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from html import escape
import io
from pathlib import Path
import re
import xml.etree.ElementTree as ET
import zipfile

import export_epub

W_NS = 'http://schemas.openxmlformats.org/wordprocessingml/2006/main'
R_NS = 'http://schemas.openxmlformats.org/officeDocument/2006/relationships'

# Exact A4 dimensions in twips (1/20 pt; 1 inch = 1440 twips):
# 210 mm = 11906 twips, 297 mm = 16838 twips.
A4_WIDTH_TWIPS = 11906
A4_HEIGHT_TWIPS = 16838
MARGIN_TOP_TWIPS = 1134      # 20 mm
MARGIN_BOTTOM_TWIPS = 1134   # 20 mm
MARGIN_INSIDE_TWIPS = 1417   # 25 mm (binding side)
MARGIN_OUTSIDE_TWIPS = 1020  # 18 mm
MARGIN_FOOTER_TWIPS = 680    # 12 mm
PRINTABLE_WIDTH_TWIPS = A4_WIDTH_TWIPS - MARGIN_INSIDE_TWIPS - MARGIN_OUTSIDE_TWIPS  # 9469 twips (~167 mm)

_ILLEGAL_XML_RE = re.compile(r'[\x00-\x08\x0b\x0c\x0e-\x1f]')


def _xml_text(text: str) -> str:
    return escape(_ILLEGAL_XML_RE.sub('', text))


def _local(tag: str) -> str:
    return tag.split('}', 1)[-1] if '}' in tag else tag


def _anchor_name(raw_id: str) -> str:
    cleaned = re.sub(r'[^A-Za-z0-9_]', '_', raw_id)
    if not cleaned or not cleaned[0].isalpha():
        cleaned = 'bm_' + cleaned
    return cleaned[:40]


@dataclass
class RunStyle:
    bold: bool = False
    italic: bool = False
    superscript: bool = False
    underline: bool = False
    color: str = ''
    size_hp: int = 0  # half-points (e.g. 22 = 11pt); 0 = inherit paragraph style


@dataclass
class DocxBuilderState:
    bookmark_seq: int = 1
    footnote_seq: int = 1
    emitted_bookmarks: set[str] = field(default_factory=set)
    footnotes_xml: list[str] = field(default_factory=list)

    def next_bookmark_id(self) -> int:
        bid = self.bookmark_seq
        self.bookmark_seq += 1
        return bid

    def add_footnote(self, body_ooxml_blocks: list[str]) -> int:
        fid = self.footnote_seq
        self.footnote_seq += 1
        # ECMA-376 requires at least one <w:p> and last child of <w:footnote> to be <w:p>
        if not body_ooxml_blocks:
            body_ooxml_blocks = [
                '<w:p><w:pPr><w:pStyle w:val="FootnoteText"/></w:pPr>'
                '<w:r><w:rPr><w:rStyle w:val="FootnoteReference"/></w:rPr><w:footnoteRef/></w:r></w:p>'
            ]
        elif not body_ooxml_blocks[-1].endswith('</w:p>'):
            body_ooxml_blocks.append('<w:p><w:pPr><w:pStyle w:val="FootnoteText"/></w:pPr></w:p>')
        self.footnotes_xml.append(f'<w:footnote w:id="{fid}">{"".join(body_ooxml_blocks)}</w:footnote>')
        return fid


def _build_rpr(st: RunStyle, rstyle: str = '') -> str:
    parts: list[str] = []
    if rstyle:
        parts.append(f'<w:rStyle w:val="{rstyle}"/>')
    if st.bold:
        parts.append('<w:b/><w:bCs/>')
    if st.italic:
        parts.append('<w:i/><w:iCs/>')
    if st.color:
        parts.append(f'<w:color w:val="{st.color}"/>')
    if st.size_hp:
        parts.append(f'<w:sz w:val="{st.size_hp}"/><w:szCs w:val="{st.size_hp}"/>')
    if st.underline:
        parts.append('<w:u w:val="single"/>')
    if st.superscript:
        parts.append('<w:vertAlign w:val="superscript"/>')
    return f'<w:rPr>{"".join(parts)}</w:rPr>' if parts else ''


def _text_run(text: str, st: RunStyle) -> str:
    if not text:
        return ''
    clean = _ILLEGAL_XML_RE.sub('', text)
    if not clean:
        return ''
    rpr = _build_rpr(st)
    chunks = clean.split('\n')
    out: list[str] = []
    for idx, part in enumerate(chunks):
        if idx > 0:
            out.append(f'<w:r>{rpr}<w:br/></w:r>')
        if part:
            preserve = ' xml:space="preserve"' if (part[0].isspace() or part[-1].isspace() or '  ' in part) else ''
            out.append(f'<w:r>{rpr}<w:t{preserve}>{escape(part)}</w:t></w:r>')
    return ''.join(out)


def _bookmark_xml(state: DocxBuilderState, raw_id: str) -> str:
    bname = _anchor_name(raw_id)
    if bname in state.emitted_bookmarks:
        return ''
    state.emitted_bookmarks.add(bname)
    bid = state.next_bookmark_id()
    return f'<w:bookmarkStart w:id="{bid}" w:name="{bname}"/><w:bookmarkEnd w:id="{bid}"/>'


def _inline_to_ooxml(
    elem: ET.Element,
    st: RunStyle,
    state: DocxBuilderState,
    chapter_fn_map: dict[str, list[str]],
    used_fn_ids: set[str],
    in_footnote: bool = False,
) -> str:
    """Serialize inline contents of an XHTML element into OOXML runs/hyperlinks/bookmarks."""
    out: list[str] = []
    if elem.text:
        out.append(_text_run(elem.text, st))

    for child in elem:
        tag = _local(child.tag)
        cls = set(child.attrib.get('class', '').split())
        cid = child.attrib.get('id', '')

        # Strip backlinks ('↩') inside footnotes; Word places footnotes on the same page
        if in_footnote and tag == 'a' and child.attrib.get('aria-label') == 'Back to text':
            if child.tail:
                out.append(_text_run(child.tail, st))
            continue

        if cid and (cid.startswith('page-') or cid.startswith('fpage-')):
            out.append(_bookmark_xml(state, cid))

        if tag == 'br':
            out.append(f'<w:r>{_build_rpr(st)}<w:br/></w:r>')
        elif tag == 'a' and 'noteref' in cls and not in_footnote:
            href = child.attrib.get('href', '')
            fn_local_id = href.split('#', 1)[1] if '#' in href else ''
            if fn_local_id and fn_local_id in chapter_fn_map:
                used_fn_ids.add(fn_local_id)
                fn_blocks = chapter_fn_map[fn_local_id]
                # If a single footnote is referenced twice on the same page, create its Word note
                fid = state.add_footnote(fn_blocks)
                out.append(
                    '<w:r><w:rPr><w:rStyle w:val="FootnoteReference"/></w:rPr>'
                    f'<w:footnoteReference w:id="{fid}"/></w:r>'
                )
            else:
                sup_st = RunStyle(
                    bold=st.bold, italic=st.italic, superscript=True,
                    color=st.color, size_hp=st.size_hp,
                )
                lbl = ''.join(child.itertext()).strip()
                out.append(_text_run(lbl, sup_st))
        elif tag == 'a':
            href = child.attrib.get('href', '')
            frag = href.split('#', 1)[1] if '#' in href else ''
            if frag:
                anchor = _anchor_name(frag)
                link_st = RunStyle(
                    bold=st.bold, italic=st.italic, superscript=st.superscript,
                    underline=True, color='3D523B', size_hp=st.size_hp,
                )
                inner_runs = _inline_to_ooxml(child, link_st, state, chapter_fn_map, used_fn_ids, in_footnote)
                if inner_runs:
                    out.append(f'<w:hyperlink w:anchor="{anchor}" w:history="1">{inner_runs}</w:hyperlink>')
            else:
                out.append(_inline_to_ooxml(child, st, state, chapter_fn_map, used_fn_ids, in_footnote))
        elif tag == 'strong':
            sub_st = RunStyle(
                bold=True, italic=st.italic, superscript=st.superscript,
                underline=st.underline, color=st.color, size_hp=st.size_hp,
            )
            out.append(_inline_to_ooxml(child, sub_st, state, chapter_fn_map, used_fn_ids, in_footnote))
        elif tag in ('em', 'i'):
            sub_st = RunStyle(
                bold=st.bold, italic=True, superscript=st.superscript,
                underline=st.underline, color=st.color, size_hp=st.size_hp,
            )
            out.append(_inline_to_ooxml(child, sub_st, state, chapter_fn_map, used_fn_ids, in_footnote))
        elif tag == 'sup':
            sub_st = RunStyle(
                bold=st.bold, italic=st.italic, superscript=True,
                underline=st.underline, color=st.color, size_hp=st.size_hp,
            )
            out.append(_inline_to_ooxml(child, sub_st, state, chapter_fn_map, used_fn_ids, in_footnote))
        else:
            out.append(_inline_to_ooxml(child, st, state, chapter_fn_map, used_fn_ids, in_footnote))

        if child.tail:
            out.append(_text_run(child.tail, st))

    return ''.join(out)


def _make_p(
    inner_runs: str,
    pstyle: str = 'Normal',
    jc: str = '',
    page_break_before: bool = False,
    keep_next: bool = False,
    first_line_twips: int | None = None,
    left_twips: int | None = None,
    hanging_twips: int | None = None,
    space_before: int | None = None,
    space_after: int | None = None,
) -> str:
    ppr: list[str] = []
    if pstyle:
        ppr.append(f'<w:pStyle w:val="{pstyle}"/>')
    if keep_next:
        ppr.append('<w:keepNext/>')
    if page_break_before:
        ppr.append('<w:pageBreakBefore/>')
    if space_before is not None or space_after is not None:
        sb = f' w:before="{space_before}"' if space_before is not None else ''
        sa = f' w:after="{space_after}"' if space_after is not None else ''
        ppr.append(f'<w:spacing{sb}{sa}/>')
    if first_line_twips is not None or left_twips is not None or hanging_twips is not None:
        ind_attrs: list[str] = []
        if left_twips is not None:
            ind_attrs.append(f'w:left="{left_twips}"')
        if hanging_twips is not None:
            ind_attrs.append(f'w:hanging="{hanging_twips}"')
        elif first_line_twips is not None:
            ind_attrs.append(f'w:firstLine="{first_line_twips}"')
        ppr.append(f'<w:ind {" ".join(ind_attrs)}/>')
    if jc:
        ppr.append(f'<w:jc w:val="{jc}"/>')
    ppr_xml = f'<w:pPr>{"".join(ppr)}</w:pPr>' if ppr else ''
    return f'<w:p>{ppr_xml}{inner_runs}</w:p>'


def _table_to_ooxml(
    tbl_el: ET.Element,
    state: DocxBuilderState,
    chapter_fn_map: dict[str, list[str]],
    used_fn_ids: set[str],
    in_footnote: bool = False,
) -> list[str]:
    """Convert an XHTML <table class="epub-table"> into print-ready OOXML blocks."""
    blocks: list[str] = []
    caption_el = next((c for c in tbl_el if _local(c.tag) == 'caption'), None)
    if caption_el is not None:
        cap_runs = _inline_to_ooxml(
            caption_el, RunStyle(bold=True, size_hp=20),
            state, chapter_fn_map, used_fn_ids, in_footnote,
        )
        if cap_runs:
            blocks.append(_make_p(
                cap_runs, pstyle='BodyFirst', jc='left', keep_next=True,
                space_before=140, space_after=60,
            ))

    # Gather rows: list of (is_header_row, row_classes, list_of_cell_elements)
    raw_rows: list[tuple[bool, set[str], list[ET.Element]]] = []
    for section in tbl_el:
        sec_tag = _local(section.tag)
        if sec_tag in ('thead', 'tbody'):
            for tr in section:
                if _local(tr.tag) == 'tr':
                    r_cls = set(tr.attrib.get('class', '').split())
                    cells = [c for c in tr if _local(c.tag) in ('th', 'td')]
                    if cells:
                        raw_rows.append((sec_tag == 'thead', r_cls, cells))
        elif sec_tag == 'tr':
            r_cls = set(section.attrib.get('class', '').split())
            cells = [c for c in section if _local(c.tag) in ('th', 'td')]
            if cells:
                raw_rows.append((False, r_cls, cells))

    if not raw_rows:
        return blocks

    col_count = max(len(cells) for _, _, cells in raw_rows)
    if col_count <= 0:
        return blocks

    # Column widths in twips: give column 0 generous label room on statistical tables
    if col_count >= 7:
        first_col_w = int(PRINTABLE_WIDTH_TWIPS * 0.27)
        rem_w = (PRINTABLE_WIDTH_TWIPS - first_col_w) // (col_count - 1)
        col_widths = [first_col_w] + [rem_w] * (col_count - 1)
        cell_font_hp = 18  # 9 pt for wide 7-9 column statistical tables on A4
        pad_lr = 55
        pad_tb = 45
    elif col_count >= 4:
        first_col_w = int(PRINTABLE_WIDTH_TWIPS * 0.40)
        rem_w = (PRINTABLE_WIDTH_TWIPS - first_col_w) // (col_count - 1)
        col_widths = [first_col_w] + [rem_w] * (col_count - 1)
        cell_font_hp = 20  # 10 pt
        pad_lr = 80
        pad_tb = 55
    elif col_count == 1:
        col_widths = [PRINTABLE_WIDTH_TWIPS]
        cell_font_hp = 20
        pad_lr = 80
        pad_tb = 55
    else:
        first_col_w = int(PRINTABLE_WIDTH_TWIPS * 0.62)
        rem_w = (PRINTABLE_WIDTH_TWIPS - first_col_w) // (col_count - 1)
        col_widths = [first_col_w] + [rem_w] * (col_count - 1)
        cell_font_hp = 20  # 10 pt
        pad_lr = 90
        pad_tb = 55

    if in_footnote:
        cell_font_hp = 18

    grid_xml = '<w:tblGrid>' + ''.join(f'<w:gridCol w:w="{w}"/>' for w in col_widths) + '</w:tblGrid>'
    tbl_pr = (
        '<w:tblPr>'
        '<w:tblW w:w="5000" w:type="pct"/>'
        '<w:jc w:val="center"/>'
        '<w:tblBorders>'
        '<w:top w:val="single" w:sz="6" w:space="0" w:color="6E6B5E"/>'
        '<w:left w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
        '<w:bottom w:val="single" w:sz="8" w:space="0" w:color="4A483F"/>'
        '<w:right w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
        '<w:insideH w:val="single" w:sz="4" w:space="0" w:color="DEDBD0"/>'
        '<w:insideV w:val="none" w:sz="0" w:space="0" w:color="auto"/>'
        '</w:tblBorders>'
        '<w:tblCellMar>'
        f'<w:top w:w="{pad_tb}" w:type="dxa"/>'
        f'<w:left w:w="{pad_lr}" w:type="dxa"/>'
        f'<w:bottom w:w="{pad_tb}" w:type="dxa"/>'
        f'<w:right w:w="{pad_lr}" w:type="dxa"/>'
        '</w:tblCellMar>'
        '</w:tblPr>'
    )

    tr_xml_list: list[str] = []
    for is_hdr, r_cls, cells in raw_rows:
        is_total = 'total-row' in r_cls
        is_group = 'group-start' in r_cls
        tr_pr_parts = ['<w:cantSplit/>']
        if is_hdr:
            tr_pr_parts.append('<w:tblHeader/>')
        tr_pr = f'<w:trPr>{"".join(tr_pr_parts)}</w:trPr>'

        padded_cells: list[ET.Element | None] = list(cells) + [None] * (col_count - len(cells))
        tc_list: list[str] = []
        for c_idx, cell_el in enumerate(padded_cells):
            tc_borders: list[str] = []
            if is_total:
                tc_borders.append('<w:top w:val="single" w:sz="6" w:space="0" w:color="5A584D"/>')
                tc_borders.append('<w:bottom w:val="double" w:sz="6" w:space="0" w:color="4A483F"/>')
            elif is_hdr:
                tc_borders.append('<w:bottom w:val="single" w:sz="6" w:space="0" w:color="5A584D"/>')
            elif is_group:
                tc_borders.append('<w:top w:val="single" w:sz="6" w:space="0" w:color="9E9B8E"/>')

            tc_pr_parts = [f'<w:tcW w:w="{col_widths[c_idx]}" w:type="dxa"/>']
            if tc_borders:
                tc_pr_parts.append(f'<w:tcBorders>{"".join(tc_borders)}</w:tcBorders>')
            if is_hdr:
                tc_pr_parts.append('<w:shd w:val="clear" w:color="auto" w:fill="F4F2EA"/>')
            tc_pr_parts.append('<w:vAlign w:val="bottom"/>' if is_hdr else '<w:vAlign w:val="top"/>')
            tc_pr = f'<w:tcPr>{"".join(tc_pr_parts)}</w:tcPr>'

            if cell_el is None:
                p_xml = '<w:p><w:pPr><w:pStyle w:val="TableCell"/></w:pPr></w:p>'
            else:
                c_cls = set(cell_el.attrib.get('class', '').split())
                jc = 'left'
                if 'center' in c_cls:
                    jc = 'center'
                elif 'num' in c_cls:
                    jc = 'right'
                st = RunStyle(bold=(is_hdr or is_total), size_hp=cell_font_hp)
                runs = _inline_to_ooxml(cell_el, st, state, chapter_fn_map, used_fn_ids, in_footnote)
                p_xml = _make_p(runs, pstyle='TableCell', jc=jc, first_line_twips=0, space_before=0, space_after=0)
            tc_list.append(f'<w:tc>{tc_pr}{p_xml}</w:tc>')

        tr_xml_list.append(f'<w:tr>{tr_pr}{"".join(tc_list)}</w:tr>')

    blocks.append(f'<w:tbl>{tbl_pr}{grid_xml}{"".join(tr_xml_list)}</w:tbl>')
    # Small breathing space paragraph after table only if needed inside footnotes; in body spacing handles it
    return blocks


def _compile_chapter_footnotes(
    fn_sec: ET.Element,
    state: DocxBuilderState,
) -> tuple[dict[str, list[str]], list[tuple[str, list[str]]]]:
    """Pre-render <section class="footnotes"> items into OOXML blocks for word/footnotes.xml."""
    fn_map: dict[str, list[str]] = {}
    ordered_fns: list[tuple[str, list[str]]] = []
    ol = next((c for c in fn_sec if _local(c.tag) == 'ol'), None)
    if ol is None:
        return fn_map, ordered_fns

    empty_map: dict[str, list[str]] = {}
    empty_used: set[str] = set()

    for li in ol:
        if _local(li.tag) != 'li':
            continue
        fn_id = li.attrib.get('id', '')
        blocks: list[str] = []
        first_p_emitted = False

        for child in li:
            ctag = _local(child.tag)
            ccls = set(child.attrib.get('class', '').split())
            if ctag == 'p':
                jc = 'right' if 'right-note' in ccls else 'both'
                it = 'right-note' in ccls
                runs = _inline_to_ooxml(
                    child, RunStyle(italic=it, size_hp=19),
                    state, empty_map, empty_used, in_footnote=True,
                )
                if not first_p_emitted:
                    prefix = (
                        '<w:r><w:rPr><w:rStyle w:val="FootnoteReference"/></w:rPr><w:footnoteRef/></w:r>'
                        '<w:r><w:t xml:space="preserve"> </w:t></w:r>'
                    )
                    blocks.append(_make_p(prefix + runs, pstyle='FootnoteText', jc=jc, first_line_twips=0))
                    first_p_emitted = True
                else:
                    blocks.append(_make_p(runs, pstyle='FootnoteText', jc=jc, first_line_twips=280))
            elif ctag == 'table':
                if not first_p_emitted:
                    prefix = (
                        '<w:r><w:rPr><w:rStyle w:val="FootnoteReference"/></w:rPr><w:footnoteRef/></w:r>'
                    )
                    blocks.append(_make_p(prefix, pstyle='FootnoteText', first_line_twips=0))
                    first_p_emitted = True
                blocks.extend(_table_to_ooxml(child, state, empty_map, empty_used, in_footnote=True))

        if not blocks:
            continue
        if not blocks[-1].endswith('</w:p>'):
            blocks.append(_make_p('', pstyle='FootnoteText', first_line_twips=0))
        if fn_id:
            fn_map[fn_id] = blocks
            ordered_fns.append((fn_id, blocks))

    return fn_map, ordered_fns


def _sect_pr_xml(cols: int = 1, continuous: bool = False, include_footer: bool = False) -> str:
    parts: list[str] = []
    if include_footer:
        parts.append('<w:footerReference w:type="default" r:id="rIdFooter1"/>')
    parts.append('<w:footnotePr><w:pos w:val="pageBottom"/><w:numFmt w:val="decimal"/><w:numRestart w:val="eachPage"/></w:footnotePr>')
    if continuous:
        parts.append('<w:type w:val="continuous"/>')
    parts.append(f'<w:pgSz w:w="{A4_WIDTH_TWIPS}" w:h="{A4_HEIGHT_TWIPS}"/>')
    parts.append(
        f'<w:pgMar w:top="{MARGIN_TOP_TWIPS}" w:right="{MARGIN_OUTSIDE_TWIPS}" '
        f'w:bottom="{MARGIN_BOTTOM_TWIPS}" w:left="{MARGIN_INSIDE_TWIPS}" '
        f'w:header="680" w:footer="{MARGIN_FOOTER_TWIPS}" w:gutter="0"/>'
    )
    if cols > 1:
        parts.append(f'<w:cols w:num="{cols}" w:space="425"/>')
    else:
        parts.append('<w:cols w:space="708"/>')
    parts.append('<w:docGrid w:linePitch="360"/>')
    return f'<w:sectPr>{"".join(parts)}</w:sectPr>'


def build_docx_bytes(edits: dict | None = None, rules_all: dict | None = None) -> bytes:
    """Build complete A4 print-ready Word (.docx) bytes from current reader state."""
    epub_bytes = export_epub.build_epub_bytes(edits=edits, rules_all=rules_all)
    state = DocxBuilderState()
    body_blocks: list[str] = []

    with zipfile.ZipFile(io.BytesIO(epub_bytes)) as epub_zf:
        chapter_entries: list[tuple[int, str, str, ET.Element]] = []
        for idx, (slug, ch_title) in enumerate(export_epub.CHAPTER_SPECS):
            arcname = f'OEBPS/{slug}.xhtml'
            if arcname in epub_zf.namelist():
                root = ET.fromstring(epub_zf.read(arcname))
                chapter_entries.append((idx, slug, ch_title, root))

    # Build printable CONTENTS block right after Front Matter (chapter 0)
    toc_links: list[tuple[str, str]] = [
        (_anchor_name(f'ch_{idx:02d}'), ch_title)
        for idx, _, ch_title, _ in chapter_entries
        if idx >= 1
    ]

    for ch_idx, slug, ch_title, root in chapter_entries:
        body_el = next((c for c in root if _local(c.tag) == 'body'), None)
        if body_el is None:
            continue

        # Pre-extract chapter footnotes
        fn_sec = next(
            (c for c in body_el if _local(c.tag) == 'section' and 'footnotes' in c.attrib.get('class', '').split()),
            None,
        )
        if fn_sec is not None:
            chapter_fn_map, ordered_fns = _compile_chapter_footnotes(fn_sec, state)
        else:
            chapter_fn_map, ordered_fns = {}, []
        used_fn_ids: set[str] = set()

        ch_bm_xml = _bookmark_xml(state, f'ch_{ch_idx:02d}')
        pending_bm_xml = ch_bm_xml
        need_page_break = ch_idx >= 1
        after_heading = True

        for elem in body_el:
            tag = _local(elem.tag)
            cls = set(elem.attrib.get('class', '').split())

            if tag == 'section' and 'footnotes' in cls:
                continue

            if tag == 'span':
                eid = elem.attrib.get('id', '')
                if eid:
                    pending_bm_xml += _bookmark_xml(state, eid)
                continue

            if tag in ('h1', 'h2', 'h3'):
                style_name = {'h1': 'Heading1', 'h2': 'Heading2', 'h3': 'Heading3'}[tag]
                runs = pending_bm_xml + _inline_to_ooxml(elem, RunStyle(), state, chapter_fn_map, used_fn_ids)
                pending_bm_xml = ''
                body_blocks.append(_make_p(
                    runs,
                    pstyle=style_name,
                    page_break_before=need_page_break,
                    keep_next=True,
                ))
                need_page_break = False
                after_heading = True
                continue

            if tag == 'p':
                if 'right-note' in cls:
                    p_run_style = RunStyle(italic=True)
                elif 'fee-subheading' in cls:
                    p_run_style = RunStyle(bold=True)
                elif 'editorial-gap' in cls:
                    p_run_style = RunStyle(italic=True, color='6B6A5E')
                else:
                    p_run_style = RunStyle()
                runs = pending_bm_xml + _inline_to_ooxml(elem, p_run_style, state, chapter_fn_map, used_fn_ids)
                pending_bm_xml = ''
                if 'note-reference' in cls:
                    body_blocks.append(_make_p(
                        runs, pstyle='BodyFirst', jc='center', keep_next=True,
                        space_before=0, space_after=100,
                    ))
                    after_heading = True
                elif 'right-note' in cls:
                    body_blocks.append(_make_p(
                        runs, pstyle='BodyFirst', jc='right',
                        page_break_before=need_page_break, space_before=40, space_after=100,
                    ))
                    need_page_break = False
                    after_heading = False
                elif 'fee-subheading' in cls:
                    body_blocks.append(_make_p(
                        runs, pstyle='BodyFirst', jc='center', keep_next=True,
                        page_break_before=need_page_break, space_before=140, space_after=60,
                    ))
                    need_page_break = False
                    after_heading = True
                elif 'editorial-gap' in cls:
                    body_blocks.append(_make_p(
                        runs, pstyle='BodyFirst', jc='center',
                        page_break_before=need_page_break, space_before=160, space_after=160,
                    ))
                    need_page_break = False
                    after_heading = True
                else:
                    pstyle = 'BodyFirst' if after_heading else 'Normal'
                    body_blocks.append(_make_p(runs, pstyle=pstyle, page_break_before=need_page_break))
                    need_page_break = False
                    after_heading = False
                continue

            if tag == 'blockquote':
                is_verse = 'verse' in cls
                for sub_idx, sub in enumerate(elem):
                    if _local(sub.tag) == 'p':
                        st = RunStyle(italic=is_verse, size_hp=20)
                        runs = (pending_bm_xml if sub_idx == 0 else '') + _inline_to_ooxml(
                            sub, st, state, chapter_fn_map, used_fn_ids,
                        )
                        if sub_idx == 0:
                            pending_bm_xml = ''
                        body_blocks.append(_make_p(
                            runs, pstyle='BlockQuote',
                            jc='left' if is_verse else 'both',
                            page_break_before=(need_page_break and sub_idx == 0),
                        ))
                        need_page_break = False
                after_heading = False
                continue

            if tag == 'div' and 'front-box' in cls:
                for sub_idx, sub in enumerate(elem):
                    if _local(sub.tag) == 'p':
                        runs = (pending_bm_xml if sub_idx == 0 else '') + _inline_to_ooxml(
                            sub, RunStyle(), state, chapter_fn_map, used_fn_ids,
                        )
                        if sub_idx == 0:
                            pending_bm_xml = ''
                        body_blocks.append(_make_p(
                            runs, pstyle='BodyFirst', jc='center',
                            page_break_before=(need_page_break and sub_idx == 0),
                            space_before=80, space_after=80,
                        ))
                        need_page_break = False
                after_heading = True
                continue

            if tag == 'hr':
                sep_run = _text_run('*   *   *', RunStyle(color='7A786C'))
                body_blocks.append(_make_p(sep_run, pstyle='BodyFirst', jc='center', space_before=160, space_after=160))
                after_heading = True
                continue

            if tag == 'div' and ('prison-profile' in cls or 'book-list' in cls):
                for sub_idx, sub in enumerate(elem):
                    if _local(sub.tag) == 'p':
                        runs = (pending_bm_xml if sub_idx == 0 else '') + _inline_to_ooxml(
                            sub, RunStyle(size_hp=21), state, chapter_fn_map, used_fn_ids,
                        )
                        if sub_idx == 0:
                            pending_bm_xml = ''
                        body_blocks.append(_make_p(
                            runs, pstyle='BodyFirst',
                            left_twips=360, hanging_twips=180,
                            space_before=20, space_after=40,
                            page_break_before=(need_page_break and sub_idx == 0),
                        ))
                        need_page_break = False
                after_heading = False
                continue

            if tag == 'div' and 'index-entries' in cls:
                # Close preceding single-column section and switch to 2-column A4 layout for Index
                body_blocks.append(f'<w:p><w:pPr>{_sect_pr_xml(cols=1, include_footer=True)}</w:pPr></w:p>')
                for sub_idx, sub in enumerate(elem):
                    if _local(sub.tag) == 'p':
                        runs = (pending_bm_xml if sub_idx == 0 else '') + _inline_to_ooxml(
                            sub, RunStyle(size_hp=19), state, chapter_fn_map, used_fn_ids,
                        )
                        if sub_idx == 0:
                            pending_bm_xml = ''
                        body_blocks.append(_make_p(
                            runs, pstyle='IndexEntry',
                            left_twips=280, hanging_twips=280,
                            space_before=0, space_after=25,
                        ))
                # End 2-column section continuously so final imprint sits full-width below
                body_blocks.append(f'<w:p><w:pPr>{_sect_pr_xml(cols=2, continuous=True, include_footer=True)}</w:pPr></w:p>')
                after_heading = True
                continue

            if tag == 'table':
                if need_page_break:
                    body_blocks.append(_make_p(pending_bm_xml, pstyle='BodyFirst', page_break_before=True, space_before=0, space_after=0))
                    pending_bm_xml = ''
                    need_page_break = False
                elif pending_bm_xml:
                    body_blocks.append(_make_p(pending_bm_xml, pstyle='BodyFirst', space_before=0, space_after=0))
                    pending_bm_xml = ''
                body_blocks.extend(_table_to_ooxml(elem, state, chapter_fn_map, used_fn_ids))
                after_heading = True
                continue

        if pending_bm_xml:
            body_blocks.append(_make_p(pending_bm_xml, pstyle='BodyFirst', space_before=0, space_after=0))

        # Preserve any orphan footnote that lacked an inline superscript marker in OCR
        for fn_id, fn_blocks in ordered_fns:
            if fn_id not in used_fn_ids:
                fid = state.add_footnote(fn_blocks)
                orphan_ref = (
                    '<w:r><w:rPr><w:rStyle w:val="FootnoteReference"/></w:rPr>'
                    f'<w:footnoteReference w:id="{fid}"/></w:r>'
                )
                body_blocks.append(_make_p(orphan_ref, pstyle='BodyFirst', space_before=0, space_after=0))

        # Insert clickable CONTENTS page right after Front Matter (chapter 0)
        if ch_idx == 0:
            body_blocks.append(_make_p(
                _text_run('CONTENTS', RunStyle()),
                pstyle='Heading1', page_break_before=True, keep_next=True,
            ))
            for bm_anchor, title_txt in toc_links:
                link_run = _text_run(title_txt, RunStyle(underline=True, color='3D523B', size_hp=22))
                hl = f'<w:hyperlink w:anchor="{bm_anchor}" w:history="1">{link_run}</w:hyperlink>'
                body_blocks.append(_make_p(hl, pstyle='BodyFirst', left_twips=240, space_before=45, space_after=45))

    # Final <w:sectPr> at the end of <w:body> (ECMA-376 requirement)
    body_blocks.append(_sect_pr_xml(cols=1, continuous=True, include_footer=True))

    document_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        f'<w:document xmlns:w="{W_NS}" xmlns:r="{R_NS}">'
        f'<w:body>{"".join(body_blocks)}</w:body>'
        '</w:document>'
    )

    footnotes_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        f'<w:footnotes xmlns:w="{W_NS}" xmlns:r="{R_NS}">'
        '<w:footnote w:type="separator" w:id="-1">'
        '<w:p><w:pPr><w:spacing w:after="0" w:line="240" w:lineRule="auto"/></w:pPr><w:r><w:separator/></w:r></w:p>'
        '</w:footnote>'
        '<w:footnote w:type="continuationSeparator" w:id="0">'
        '<w:p><w:pPr><w:spacing w:after="0" w:line="240" w:lineRule="auto"/></w:pPr><w:r><w:continuationSeparator/></w:r></w:p>'
        '</w:footnote>'
        f'{"".join(state.footnotes_xml)}'
        '</w:footnotes>'
    )

    footer1_xml = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>\n'
        f'<w:ftr xmlns:w="{W_NS}">'
        '<w:p>'
        '<w:pPr><w:jc w:val="center"/></w:pPr>'
        '<w:r><w:rPr><w:sz w:val="19"/><w:color w:val="6B6A5E"/></w:rPr><w:t xml:space="preserve">— </w:t></w:r>'
        '<w:fldSimple w:instr=" PAGE "><w:r><w:rPr><w:sz w:val="19"/><w:color w:val="6B6A5E"/></w:rPr><w:t>1</w:t></w:r></w:fldSimple>'
        '<w:r><w:rPr><w:sz w:val="19"/><w:color w:val="6B6A5E"/></w:rPr><w:t xml:space="preserve"> —</w:t></w:r>'
        '</w:p>'
        '</w:ftr>'
    )

    styles_xml = f'''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:styles xmlns:w="{W_NS}">
  <w:docDefaults>
    <w:rPrDefault>
      <w:rPr>
        <w:rFonts w:ascii="Georgia" w:hAnsi="Georgia" w:cs="Georgia"/>
        <w:color w:val="1F1E1A"/>
        <w:sz w:val="22"/>
        <w:szCs w:val="22"/>
        <w:lang w:val="en-GB" w:eastAsia="en-GB" w:bidi="ar-SA"/>
      </w:rPr>
    </w:rPrDefault>
    <w:pPrDefault>
      <w:pPr>
        <w:widowControl/>
        <w:spacing w:after="60" w:line="312" w:lineRule="auto"/>
      </w:pPr>
    </w:pPrDefault>
  </w:docDefaults>
  <w:style w:type="paragraph" w:default="1" w:styleId="Normal">
    <w:name w:val="Normal"/>
    <w:qFormat/>
    <w:pPr>
      <w:widowControl/>
      <w:spacing w:after="60" w:line="312" w:lineRule="auto"/>
      <w:ind w:firstLine="425"/>
      <w:jc w:val="both"/>
    </w:pPr>
  </w:style>
  <w:style w:type="paragraph" w:styleId="BodyFirst">
    <w:name w:val="Body First"/>
    <w:basedOn w:val="Normal"/>
    <w:next w:val="Normal"/>
    <w:qFormat/>
    <w:pPr>
      <w:ind w:firstLine="0"/>
    </w:pPr>
  </w:style>
  <w:style w:type="paragraph" w:styleId="Heading1">
    <w:name w:val="heading 1"/>
    <w:basedOn w:val="BodyFirst"/>
    <w:next w:val="BodyFirst"/>
    <w:qFormat/>
    <w:pPr>
      <w:keepNext/>
      <w:keepLines/>
      <w:spacing w:before="240" w:after="200" w:line="288" w:lineRule="auto"/>
      <w:jc w:val="center"/>
      <w:outlineLvl w:val="0"/>
    </w:pPr>
    <w:rPr>
      <w:b/>
      <w:bCs/>
      <w:sz w:val="32"/>
      <w:szCs w:val="32"/>
    </w:rPr>
  </w:style>
  <w:style w:type="paragraph" w:styleId="Heading2">
    <w:name w:val="heading 2"/>
    <w:basedOn w:val="BodyFirst"/>
    <w:next w:val="BodyFirst"/>
    <w:qFormat/>
    <w:pPr>
      <w:keepNext/>
      <w:keepLines/>
      <w:spacing w:before="240" w:after="120" w:line="276" w:lineRule="auto"/>
      <w:jc w:val="center"/>
      <w:outlineLvl w:val="1"/>
    </w:pPr>
    <w:rPr>
      <w:b/>
      <w:bCs/>
      <w:sz w:val="26"/>
      <w:szCs w:val="26"/>
    </w:rPr>
  </w:style>
  <w:style w:type="paragraph" w:styleId="Heading3">
    <w:name w:val="heading 3"/>
    <w:basedOn w:val="BodyFirst"/>
    <w:next w:val="BodyFirst"/>
    <w:qFormat/>
    <w:pPr>
      <w:keepNext/>
      <w:keepLines/>
      <w:spacing w:before="180" w:after="80" w:line="264" w:lineRule="auto"/>
      <w:jc w:val="center"/>
      <w:outlineLvl w:val="2"/>
    </w:pPr>
    <w:rPr>
      <w:b/>
      <w:bCs/>
      <w:sz w:val="23"/>
      <w:szCs w:val="23"/>
    </w:rPr>
  </w:style>
  <w:style w:type="paragraph" w:styleId="BlockQuote">
    <w:name w:val="Block Quote"/>
    <w:basedOn w:val="BodyFirst"/>
    <w:pPr>
      <w:spacing w:before="80" w:after="80" w:line="276" w:lineRule="auto"/>
      <w:ind w:left="567" w:right="425" w:firstLine="0"/>
    </w:pPr>
    <w:rPr>
      <w:sz w:val="20"/>
      <w:szCs w:val="20"/>
    </w:rPr>
  </w:style>
  <w:style w:type="paragraph" w:styleId="TableCell">
    <w:name w:val="Table Cell"/>
    <w:basedOn w:val="BodyFirst"/>
    <w:pPr>
      <w:spacing w:before="0" w:after="0" w:line="252" w:lineRule="auto"/>
      <w:ind w:firstLine="0"/>
      <w:jc w:val="left"/>
    </w:pPr>
    <w:rPr>
      <w:sz w:val="20"/>
      <w:szCs w:val="20"/>
    </w:rPr>
  </w:style>
  <w:style w:type="paragraph" w:styleId="IndexEntry">
    <w:name w:val="Index Entry"/>
    <w:basedOn w:val="BodyFirst"/>
    <w:pPr>
      <w:spacing w:before="0" w:after="25" w:line="248" w:lineRule="auto"/>
      <w:jc w:val="left"/>
    </w:pPr>
    <w:rPr>
      <w:sz w:val="19"/>
      <w:szCs w:val="19"/>
    </w:rPr>
  </w:style>
  <w:style w:type="paragraph" w:styleId="FootnoteText">
    <w:name w:val="footnote text"/>
    <w:basedOn w:val="BodyFirst"/>
    <w:pPr>
      <w:spacing w:before="0" w:after="35" w:line="252" w:lineRule="auto"/>
      <w:jc w:val="both"/>
    </w:pPr>
    <w:rPr>
      <w:sz w:val="19"/>
      <w:szCs w:val="19"/>
    </w:rPr>
  </w:style>
  <w:style w:type="character" w:styleId="FootnoteReference">
    <w:name w:val="footnote reference"/>
    <w:rPr>
      <w:color w:val="3D523B"/>
      <w:vertAlign w:val="superscript"/>
    </w:rPr>
  </w:style>
</w:styles>'''

    settings_xml = f'''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<w:settings xmlns:w="{W_NS}">
  <w:mirrorMargins/>
  <w:autoHyphenation w:val="1"/>
  <w:footnotePr>
    <w:pos w:val="pageBottom"/>
    <w:numFmt w:val="decimal"/>
    <w:numRestart w:val="eachPage"/>
    <w:footnote w:id="-1"/>
    <w:footnote w:id="0"/>
  </w:footnotePr>
</w:settings>'''

    content_types_xml = '''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">
  <Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>
  <Default Extension="xml" ContentType="application/xml"/>
  <Override PartName="/word/document.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>
  <Override PartName="/word/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.styles+xml"/>
  <Override PartName="/word/settings.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.settings+xml"/>
  <Override PartName="/word/footnotes.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.footnotes+xml"/>
  <Override PartName="/word/footer1.xml" ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.footer+xml"/>
  <Override PartName="/docProps/core.xml" ContentType="application/vnd.openxmlformats-package.core-properties+xml"/>
  <Override PartName="/docProps/app.xml" ContentType="application/vnd.openxmlformats-officedocument.extended-properties+xml"/>
</Types>'''

    root_rels_xml = '''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>
  <Relationship Id="rId2" Type="http://schemas.openxmlformats.org/package/2006/relationships/metadata/core-properties" Target="docProps/core.xml"/>
  <Relationship Id="rId3" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/extended-properties" Target="docProps/app.xml"/>
</Relationships>'''

    doc_rels_xml = '''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">
  <Relationship Id="rIdStyles" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/>
  <Relationship Id="rIdSettings" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/settings" Target="settings.xml"/>
  <Relationship Id="rIdFootnotes" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/footnotes" Target="footnotes.xml"/>
  <Relationship Id="rIdFooter1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/footer" Target="footer1.xml"/>
</Relationships>'''

    core_xml = '''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<cp:coreProperties xmlns:cp="http://schemas.openxmlformats.org/package/2006/metadata/core-properties"
  xmlns:dc="http://purl.org/dc/elements/1.1/"
  xmlns:dcterms="http://purl.org/dc/terms/"
  xmlns:xsi="http://www.w3.org/2001/XMLSchema-instance">
  <dc:title>The State of the Prisons</dc:title>
  <dc:creator>John Howard</dc:creator>
  <dc:description>Everyman's Library edition (1929), assembled for translation and A4 printing</dc:description>
  <dc:language>en-GB</dc:language>
  <dcterms:created xsi:type="dcterms:W3CDTF">2026-11-25T00:00:00Z</dcterms:created>
</cp:coreProperties>'''

    app_xml = '''<?xml version="1.0" encoding="UTF-8" standalone="yes"?>
<Properties xmlns="http://schemas.openxmlformats.org/officeDocument/2006/extended-properties">
  <Application>Howard Archive Book Exporter</Application>
</Properties>'''

    parts = {
        '[Content_Types].xml': content_types_xml,
        '_rels/.rels': root_rels_xml,
        'docProps/core.xml': core_xml,
        'docProps/app.xml': app_xml,
        'word/_rels/document.xml.rels': doc_rels_xml,
        'word/document.xml': document_xml,
        'word/styles.xml': styles_xml,
        'word/settings.xml': settings_xml,
        'word/footnotes.xml': footnotes_xml,
        'word/footer1.xml': footer1_xml,
    }

    # Strict XML parse verification on every single part
    for name, xml_str in parts.items():
        ET.fromstring(xml_str.encode('utf-8'))

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', compression=zipfile.ZIP_DEFLATED) as zf:
        for name, xml_str in parts.items():
            zf.writestr(name, xml_str.encode('utf-8'))
    return buf.getvalue()


def main() -> None:
    parser = argparse.ArgumentParser(description='Export The State of the Prisons to an A4 Word (.docx) book.')
    parser.add_argument(
        '-o', '--output',
        default='John_Howard_The_State_of_the_Prisons_EN_A4.docx',
        help='Output .docx path (default: John_Howard_The_State_of_the_Prisons_EN_A4.docx)',
    )
    args = parser.parse_args()
    out_path = Path(args.output)
    data = build_docx_bytes()
    out_path.write_bytes(data)
    print(f'Wrote {out_path} ({len(data):,} bytes)')


if __name__ == '__main__':
    main()
