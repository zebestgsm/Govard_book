"""Build a clean, stitched EPUB 3 edition of John Howard's *The State of the Prisons*.

Reads the current state of all 165 spreads from ``reader.segment_state`` (including
all saved user edits in ``text_edits.json``), reorders front/back matter to match
the printed 1929 Everyman's Library edition, removes running heads, lifts and
merges multi-page footnotes, stitches sentences split across page turns, converts
restored tables into semantic HTML ``<table>`` elements, and packages a valid
EPUB 3.0 archive ready for reading, translation, or conversion to DOCX/print.
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass, field
from datetime import datetime, timezone
from html import escape, unescape
from html.parser import HTMLParser
import io
from pathlib import Path
import re
import xml.etree.ElementTree as ET
import zipfile


BOOK_UUID = 'urn:uuid:83501929-486f-4761-9264-507269736f6e'
BOOK_TITLE = 'The State of the Prisons'
BOOK_SUBTITLE = 'Everyman’s Library Edition (1929), with Introduction by Kenneth Ruck'
BOOK_AUTHOR = 'John Howard'


@dataclass
class DomNode:
    tag: str
    attrs: dict[str, str] = field(default_factory=dict)
    children: list[DomNode | str] = field(default_factory=list)

    @property
    def classes(self) -> set[str]:
        return set(self.attrs.get('class', '').split())

    def text(self) -> str:
        out: list[str] = []
        for ch in self.children:
            out.append(ch if isinstance(ch, str) else ch.text())
        return ''.join(out)


VOID_TAGS = {'br', 'hr', 'img', 'input', 'meta', 'link'}


class _FragmentParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root = DomNode('root')
        self.stack: list[DomNode] = [self.root]

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        node = DomNode(tag, {k: (v or '') for k, v in attrs})
        self.stack[-1].children.append(node)
        if tag not in VOID_TAGS:
            self.stack.append(node)

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        node = DomNode(tag, {k: (v or '') for k, v in attrs})
        self.stack[-1].children.append(node)

    def handle_endtag(self, tag: str) -> None:
        for i in range(len(self.stack) - 1, 0, -1):
            if self.stack[i].tag == tag:
                del self.stack[i:]
                break

    def handle_data(self, data: str) -> None:
        if data:
            self.stack[-1].children.append(data)


def parse_html(html: str) -> DomNode:
    parser = _FragmentParser()
    parser.feed(html)
    return parser.root


# ---------------------------------------------------------------------------
# Intermediate block model
# ---------------------------------------------------------------------------

@dataclass
class PageBreak:
    anchor_id: str
    label: str


@dataclass
class Heading:
    level: int
    xhtml: str
    plain: str


@dataclass
class Paragraph:
    xhtml: str
    plain: str
    had_indent: bool = True
    css_class: str = ''
    mergeable: bool = True


@dataclass
class BlockHtml:
    xhtml: str
    plain: str = ''


@dataclass
class FootnoteDef:
    note_id: str
    chapter_idx: int
    parts: list[str] = field(default_factory=list)
    ref_anchor: str = ''
    display_num: int = 0


Block = PageBreak | Heading | Paragraph | BlockHtml


# Chapter split markers matching Everyman's Library CONTENTS (Spread 164)
CHAPTER_SPECS = [
    ('01-frontmatter', 'Title Page & Front Matter'),
    ('02-editors-introduction', 'Editor’s Introduction'),
    ('03-editors-note', 'Editor’s Note'),
    ('04-introduction', 'Introduction'),
    ('05-section-1', 'Section I. General View of Distress in Prisons'),
    ('06-section-2', 'Section II. Bad Customs in Prisons'),
    ('07-section-3', 'Section III. Proposed Improvements in the Structure and Management of Prisons'),
    ('08-section-4', 'Section IV. An Account of Foreign Prisons'),
    ('09-section-5', 'Section V. Prisoners of War in England'),
    ('10-section-6', 'Section VI. Scotch and Irish Prisons'),
    ('11-section-7', 'Section VII. A Particular Account of English Prisons'),
    ('12-quarantine-venice', 'Quarantine in Venice'),
    ('13-charter-schools', 'Remarks on Charter Schools'),
    ('14-the-hulks', 'The Hulks (Thames, Plymouth, Gosport, Portsmouth)'),
    ('15-gaol-fever', 'Remarks on the Gaol-Fever'),
    ('16-penitentiary-houses', 'Remarks on Penitentiary Houses'),
    ('17-conclusion', 'Conclusion'),
    ('18-tables', 'Tables (I–VIII)'),
    ('19-notes', 'Editorial Notes (A–F)'),
    ('20-index', 'Index'),
]


EPUB_CSS = """\
@charset "utf-8";
body {
  font-family: Georgia, "Times New Roman", serif;
  line-height: 1.6;
  color: #1f1f1b;
  margin: 0 auto;
  padding: 0 0.6em;
}
h1, h2, h3 {
  font-weight: normal;
  line-height: 1.3;
  text-align: center;
  letter-spacing: 0.04em;
  page-break-after: avoid;
  break-after: avoid;
}
h1 { font-size: 1.45em; margin: 1.4em 0 0.8em; }
h2 { font-size: 1.18em; margin: 1.3em 0 0.55em; }
h3 { font-size: 1.04em; margin: 1.05em 0 0.4em; }
p {
  margin: 0;
  text-indent: 1.4em;
  text-align: justify;
}
p.no-indent, h1 + p, h2 + p, h3 + p, table + p, blockquote + p, div + p {
  text-indent: 0;
}
p.centered { text-indent: 0; text-align: center; margin: 0.6em 0; }
p.right-note { text-indent: 0; text-align: right; font-style: italic; margin: 0.5em 0; }
p.editorial-gap {
  text-indent: 0;
  text-align: center;
  font-style: italic;
  color: #5a584f;
  border-top: 1px solid #d8d5c8;
  border-bottom: 1px solid #d8d5c8;
  padding: 0.5em 0.8em;
  margin: 1em 0;
}
p.note-reference {
  text-indent: 0;
  text-align: center;
  font-style: italic;
  font-size: 0.92em;
  margin: 0 0 0.6em;
}
p.fee-subheading {
  text-indent: 0;
  text-align: center;
  font-style: italic;
  margin: 0.75em 0 0.3em;
}
blockquote.verse, blockquote.extract {
  margin: 0.9em 1.4em;
  font-size: 0.93em;
  line-height: 1.5;
}
blockquote.verse p, blockquote.extract p {
  text-indent: 0;
  text-align: left;
}
div.book-list {
  margin: 0.65em 0 0.75em 1.2em;
}
div.book-list p {
  text-indent: 0;
  margin: 0.2em 0;
}
div.prison-profile {
  margin: 0.55em 0 0.85em;
  padding-left: 0.6em;
  border-left: 2px solid #dcd8ca;
  font-size: 0.95em;
}
div.prison-profile p {
  text-indent: 0;
  text-align: left;
  margin: 0.12em 0;
}
div.front-box {
  text-align: center;
  margin: 1.6em auto;
  padding: 1em;
}
div.front-box p {
  text-indent: 0;
  text-align: center;
  margin: 0.35em 0;
}
hr.section-rule {
  border: 0;
  border-top: 1px solid #ccc8ba;
  width: 35%;
  margin: 1.4em auto;
}
table.epub-table {
  width: 100%;
  border-collapse: collapse;
  margin: 0.75em 0 1.1em;
  font-size: 0.86em;
  line-height: 1.38;
  font-variant-numeric: tabular-nums;
}
table.epub-table th, table.epub-table td {
  padding: 3px 5px;
  border-bottom: 1px solid #e7e4d8;
  text-align: left;
  vertical-align: bottom;
}
table.epub-table thead th {
  border-bottom: 1.5px solid #8c887a;
  font-weight: bold;
  background: #faf8f0;
}
table.epub-table th.num, table.epub-table td.num {
  text-align: right;
  white-space: nowrap;
}
table.epub-table td.center {
  text-align: center;
  font-style: italic;
}
table.epub-table tr.total-row td {
  border-top: 1px solid #8c887a;
  border-bottom: 1.5px solid #8c887a;
  font-weight: bold;
  background: #faf8f1;
}
table.epub-table tr.group-start td {
  border-top: 1px solid #d5d1c3;
  padding-top: 5px;
}
a.noteref {
  text-decoration: none;
  font-size: 0.78em;
  vertical-align: super;
  line-height: 0;
}
section.footnotes {
  margin-top: 1.8em;
  padding-top: 0.8em;
  border-top: 1px solid #c8c4b6;
  font-size: 0.88em;
  line-height: 1.48;
}
section.footnotes h2 {
  font-size: 1em;
  text-align: left;
  margin: 0 0 0.5em;
}
section.footnotes ol {
  margin: 0;
  padding-left: 1.5em;
}
section.footnotes li {
  margin: 0.35em 0;
}
section.footnotes li p {
  text-indent: 0;
  text-align: justify;
  margin: 0.2em 0;
}
div.index-entries p {
  text-indent: -1.2em;
  padding-left: 1.2em;
  text-align: left;
  font-size: 0.92em;
  line-height: 1.45;
  margin: 0.08em 0;
}
nav#toc ol {
  line-height: 1.65;
}
"""


def _strip_leading_note_number(text: str) -> str:
    return re.sub(r'^[\s\u2003]*(?:[¹²³⁴⁵]|[1-9])\s+', '', text, count=1)


def _clean_cell_text(text: str) -> str:
    return text.lstrip('\t').strip()


def _inline_xhtml(
    node: DomNode | str,
    note_links: dict[str, tuple[int, str, str]],
    emitted_refs: set[tuple[int, str]] | None = None,
    current_ch: int | None = None,
) -> str:
    """Serialize inline children to valid XHTML, mapping footnote refs."""
    if isinstance(node, str):
        return escape(node)
    cls = node.classes
    if 'heading-indent' in cls:
        return ''
    if node.tag == 'br':
        return '<br/>'
    if node.tag == 'a' and ('verified-note-ref' in cls or 'footnote-ref' in cls):
        href = node.attrs.get('href', '')
        raw_id = href.lstrip('#')
        label = node.text().strip() or '1'
        sup_map = {'¹': '1', '²': '2', '³': '3', '⁴': '4', '⁵': '5'}
        label_num = sup_map.get(label, label)
        if raw_id in note_links:
            note_ch, fn_href, ref_id = note_links[raw_id]
            target_ch = note_ch if current_ch is None else current_ch
            id_attr = ''
            if emitted_refs is not None and (target_ch, ref_id) not in emitted_refs:
                emitted_refs.add((target_ch, ref_id))
                id_attr = f' id="{ref_id}"'
            return f'<a class="noteref" epub:type="noteref"{id_attr} href="{fn_href}">{escape(label_num)}</a>'
        return f'<sup>{escape(label_num)}</sup>'
    if 'shared-brace' in cls:
        labels = [c.text().strip() for c in node.children if isinstance(c, DomNode) and 'brace-labels' in c.classes]
        vals = [c.text().strip() for c in node.children if isinstance(c, DomNode) and 'brace-value' in c.classes]
        joined = ' / '.join(' '.join(x.split()) for x in labels) + (' — ' + ' '.join(vals) if vals else '')
        return escape(joined)
    inner = ''.join(_inline_xhtml(c, note_links, emitted_refs, current_ch) for c in node.children)
    if node.tag in ('em', 'i'):
        return f'<em>{inner}</em>'
    if node.tag == 'strong' and 'scan-fold-word' not in cls:
        return f'<strong>{inner}</strong>'
    if node.tag == 'sup':
        return f'<sup>{inner}</sup>'
    return inner


def _render_restored_table(
    table_node: DomNode,
    note_links: dict[str, tuple[int, str, str]],
    emitted_refs: set[tuple[int, str]] | None = None,
    current_ch: int | None = None,
) -> str:
    cls = table_node.classes
    has_header = 'has-header' in cls
    row_nodes = [c for c in table_node.children if isinstance(c, DomNode) and 'restored-row' in c.classes]
    if not row_nodes:
        return ''
    thead_rows: list[str] = []
    tbody_rows: list[str] = []
    for r_idx, r_node in enumerate(row_nodes):
        r_cls = r_node.classes
        is_header_row = has_header and r_idx == 0
        cell_nodes = [c for c in r_node.children if isinstance(c, DomNode) and 'restored-cell' in c.classes]
        cells_html: list[str] = []
        for c_idx, c_node in enumerate(cell_nodes):
            c_cls = c_node.classes
            raw_cell = _inline_xhtml(c_node, note_links, emitted_refs, current_ch)
            # Strip leading literal tab preserved for inline editor
            raw_cell = re.sub(r'^\t+', '', raw_cell).strip()
            tag = 'th' if is_header_row else 'td'
            td_classes: list[str] = []
            if 'and-cell' in c_cls:
                td_classes.append('center')
            elif c_idx > 0 and 'mixed-table' not in cls and 'diet-table' not in cls:
                td_classes.append('num')
            attr_cls = f' class="{" ".join(td_classes)}"' if td_classes else ''
            cells_html.append(f'<{tag}{attr_cls}>{raw_cell}</{tag}>')
        tr_classes: list[str] = []
        if 'total-row' in r_cls:
            tr_classes.append('total-row')
        if 'circuit-group-start' in r_cls:
            tr_classes.append('group-start')
        tr_attr = f' class="{" ".join(tr_classes)}"' if tr_classes else ''
        row_xhtml = f'<tr{tr_attr}>{"".join(cells_html)}</tr>'
        if is_header_row:
            thead_rows.append(row_xhtml)
        else:
            tbody_rows.append(row_xhtml)
    thead = f'<thead>{"".join(thead_rows)}</thead>' if thead_rows else ''
    tbody = f'<tbody>{"".join(tbody_rows or thead_rows)}</tbody>'
    if not tbody_rows and thead_rows:
        thead = ''
    return f'<table class="epub-table">{thead}{tbody}</table>'


def _render_book_table(
    table_node: DomNode,
    note_links: dict[str, tuple[int, str, str]],
    emitted_refs: set[tuple[int, str]] | None = None,
    current_ch: int | None = None,
) -> str:
    rows_out: list[str] = []
    caption_out = ''
    for child in table_node.children:
        if not isinstance(child, DomNode):
            continue
        if child.tag == 'caption':
            caption_out = f'<caption>{_inline_xhtml(child, note_links, emitted_refs, current_ch).strip()}</caption>'
        elif child.tag in ('thead', 'tbody'):
            sub_rows: list[str] = []
            for tr in child.children:
                if isinstance(tr, DomNode) and tr.tag == 'tr':
                    cells = []
                    for c_idx, cell in enumerate([x for x in tr.children if isinstance(x, DomNode) and x.tag in ('th', 'td')]):
                        cls_attr = ' class="num"' if c_idx > 0 else ''
                        cells.append(f'<{cell.tag}{cls_attr}>{_inline_xhtml(cell, note_links, emitted_refs, current_ch).strip()}</{cell.tag}>')
                    sub_rows.append(f'<tr>{"".join(cells)}</tr>')
            if sub_rows:
                rows_out.append(f'<{child.tag}>{"".join(sub_rows)}</{child.tag}>')
    return f'<table class="epub-table">{caption_out}{"".join(rows_out)}</table>'


def _render_prison_profile(
    node: DomNode,
    note_links: dict[str, tuple[int, str, str]],
    emitted_refs: set[tuple[int, str]] | None = None,
    current_ch: int | None = None,
) -> str:
    lines: list[str] = []
    for ch in node.children:
        if not isinstance(ch, DomNode):
            continue
        c_cls = ch.classes
        if 'profile-row' in c_cls:
            parts = []
            for sub in ch.children:
                if isinstance(sub, DomNode):
                    txt = _inline_xhtml(sub, note_links, emitted_refs, current_ch).strip()
                    if not txt:
                        continue
                    if 'profile-label' in sub.classes:
                        parts.append(f'<strong>{txt}</strong>')
                    else:
                        parts.append(txt)
            if parts:
                lines.append(f'<p>{" ".join(parts)}</p>')
        elif 'profile-whole' in c_cls:
            txt = _inline_xhtml(ch, note_links, emitted_refs, current_ch).strip()
            if txt:
                lines.append(f'<p>{txt}</p>')
    return f'<div class="prison-profile">{"".join(lines)}</div>' if lines else ''


def _make_paragraph(xhtml_inner: str, plain_raw: str, css_class: str = '', mergeable: bool = True) -> Paragraph | None:
    had_indent = plain_raw.startswith('\u2003') or plain_raw.startswith('  ')
    cleaned_xhtml = re.sub(r'^[\u2003 ]+', '', xhtml_inner).strip()
    cleaned_plain = plain_raw.lstrip('\u2003 ').strip()
    if not cleaned_plain and not cleaned_xhtml:
        return None
    # Preserve multi-line prose breaks inside a single paragraph when intended
    if '\n' in cleaned_xhtml:
        cleaned_xhtml = '<br/>'.join(part.lstrip('\u2003 ').strip() for part in cleaned_xhtml.splitlines() if part.strip())
    return Paragraph(
        xhtml=cleaned_xhtml,
        plain=cleaned_plain,
        had_indent=had_indent,
        css_class=css_class,
        mergeable=mergeable and not css_class,
    )


def _ends_sentence(text: str) -> bool:
    t = text.rstrip()
    if not t:
        return True
    # Strip trailing footnote digits / closing quotes / parens
    return bool(re.search(r'[.!?:][\s”’"\')\]0-9¹²³⁴⁵]*$', t))


def _stitch_blocks(blocks: list[Block]) -> list[Block]:
    """Join prose paragraphs split across page turns or intra-page OCR segments."""
    out: list[Block] = []
    pending_anchors: list[PageBreak] = []

    for blk in blocks:
        if isinstance(blk, PageBreak):
            pending_anchors.append(blk)
            continue

        if isinstance(blk, Paragraph) and blk.mergeable:
            # Check if previous emitted item is a mergeable Paragraph
            if out and isinstance(out[-1], Paragraph) and out[-1].mergeable:
                prev = out[-1]
                if prev.plain.endswith('treatment of their criminals') and blk.plain.startswith('Secondly,'):
                    prev.xhtml += '.'
                    prev.plain += '.'
                elif prev.plain.endswith('read to them once a month') and blk.plain.startswith('“‘That they'):
                    prev.xhtml += ':'
                    prev.plain += ':'
                elif prev.plain.endswith('It is evident then, that all fees') and blk.plain.startswith('The Clerk of the Peace'):
                    pass
                should_join = (
                    (not blk.had_indent and not _ends_sentence(prev.plain) and not blk.plain.startswith('The Clerk of the Peace'))
                    or (not blk.had_indent and bool(re.match(r'^[a-z]', blk.plain)))
                )
                if should_join:
                    anchor_html = ''.join(
                        f'<span id="{a.anchor_id}" epub:type="pagebreak" title="{escape(a.label)}"></span>'
                        for a in pending_anchors
                    )
                    pending_anchors.clear()
                    # Hyphenated compound at end of prev? (e.g. 'thirty-' + 'two')
                    if prev.plain.endswith('-') and re.match(r'^[a-z]', blk.plain):
                        prev.xhtml = prev.xhtml.rstrip() + anchor_html + blk.xhtml
                        prev.plain = prev.plain.rstrip() + blk.plain
                    else:
                        prev.xhtml = prev.xhtml.rstrip() + ' ' + anchor_html + blk.xhtml
                        prev.plain = prev.plain.rstrip() + ' ' + blk.plain
                    continue

        # Flush any pending page anchors before this block
        for a in pending_anchors:
            out.append(a)
        pending_anchors.clear()
        out.append(blk)

    for a in pending_anchors:
        out.append(a)
    return out


def _link_page_refs_in_notes(xhtml: str, page_to_chapter: dict[str, str]) -> str:
    def repl(m: re.Match[str]) -> str:
        pg = m.group(1)
        ch_file = page_to_chapter.get(pg)
        if ch_file:
            return f'(See <a href="{ch_file}#page-{pg}">page {pg}</a>)'
        return m.group(0)
    return re.sub(r'\(See page (\d+)\)', repl, xhtml)


def _link_page_refs_in_index(line_escaped: str, page_to_chapter: dict[str, str]) -> str:
    def repl(m: re.Match[str]) -> str:
        prefix, pg, suffix = m.group(1), m.group(2), m.group(3)
        ch_file = page_to_chapter.get(pg)
        if ch_file:
            return f'{prefix}<a href="{ch_file}#page-{pg}">{pg}</a>{suffix}'
        return m.group(0)
    return re.sub(r'(,\s*|;\s*|\s)(\d{1,3})(\s*n\.|(?=[,;\s]|$))', repl, line_escaped)


def build_epub_bytes(edits: dict | None = None, rules_all: dict | None = None) -> bytes:
    import inline_editor
    import reader

    if edits is None:
        edits = inline_editor.load_edits()
    if rules_all is None:
        rules_all = reader.load_corrections()

    # Pass 1: collect all footnote definitions & assign chapter + sequential IDs
    # First determine spread/article -> chapter mapping and collect raw ASTs
    spread_trees: dict[int, list[DomNode]] = {}
    for n in range(1, len(reader.PAGES) + 1):
        html, _ = reader.segment_state(n, edits, rules=rules_all.get(str(n), []))
        # This display-only wrapper must not change EPUB extraction or its
        # downstream paginated block IDs and existing user translations.
        html = html.replace('<span class="book-footnote verified-footnote fee-note-group">', '')
        html = html.replace('</span><!--fee-note-group-end-->', '')
        tree = parse_html(html)
        articles: list[DomNode] = []
        for spread_div in tree.children:
            if isinstance(spread_div, DomNode):
                for child in spread_div.children:
                    if isinstance(child, DomNode) and child.tag == 'article' and 'blank' not in child.classes and 'publisher-blank' not in child.classes:
                        articles.append(child)
        spread_trees[n] = articles

    # Ordered list of (spread_num, page_idx, article_node)
    ordered_pages: list[tuple[int, int, DomNode]] = []
    # 1. Front matter from spreads 161, 162, 163, 164 (left copyright page only; skip 164 right CONTENTS)
    for fm_spread in (161, 162, 163):
        for idx, art in enumerate(spread_trees.get(fm_spread, [])):
            ordered_pages.append((fm_spread, idx, art))
    if spread_trees.get(164):
        ordered_pages.append((164, 0, spread_trees[164][0]))
    # 2. Main sequence: spreads 1..160 (note: 160 page 1 is Everyman ornament, skip or put in frontmatter)
    for n in range(1, 161):
        for idx, art in enumerate(spread_trees.get(n, [])):
            if n == 160 and 'everyman-page' in art.classes:
                continue
            ordered_pages.append((n, idx, art))
    # 3. Final publisher imprint (165)
    for idx, art in enumerate(spread_trees.get(165, [])):
        ordered_pages.append((165, idx, art))

    # Helper to detect chapter transitions inside the stream
    def detect_chapter_switch(spread_n: int, page_idx: int, heading_plain: str, current_ch: int) -> int:
        h = ' '.join(heading_plain.split()).upper()
        if spread_n in (161, 162, 163) or (spread_n == 164 and page_idx == 0):
            return 0
        if spread_n == 1 and page_idx == 0:
            return 1
        if spread_n == 5:
            return 2
        if spread_n == 6:
            return 3
        if h in ('SECTION 1', 'SECTION I'):
            return 4
        if h == 'SECTION II':
            return 5
        if h == 'SECTION III':
            return 6
        if h == 'SECTION IV':
            return 7
        if h == 'SECTION V':
            return 8
        if h == 'SECTION VI':
            return 9
        if h == 'SECTION VII':
            return 10
        if spread_n == 129 and page_idx == 0 and current_ch < 11:
            return 11
        if h.startswith('REMARKS ON CHARTER SCHOOLS'):
            return 12
        if h == 'HULKS ON THE THAMES' and current_ch < 13:
            return 13
        if h.startswith('REMARKS ON THE GAOL-FEVER'):
            return 14
        if h == 'REMARKS ON PENITENTIARY HOUSES':
            return 15
        if h == 'CONCLUSION' and spread_n == 140:
            return 16
        if spread_n == 145 and page_idx == 0 and current_ch < 17:
            return 17
        if h == 'NOTES' and spread_n == 153:
            return 18
        if spread_n == 156 and page_idx == 0 and current_ch < 19:
            return 19
        return current_ch

    # Two-pass footnote linking:
    # First pass collects all footnote target IDs -> chapter_idx & FootnoteDef
    footnotes_by_id: dict[str, FootnoteDef] = {}
    chapter_footnotes: list[list[FootnoteDef]] = [[] for _ in CHAPTER_SPECS]
    note_links: dict[str, tuple[int, str, str]] = {}

    def register_note(note_id: str, ch_idx: int, initial_html: str) -> FootnoteDef:
        ch_slug = CHAPTER_SPECS[ch_idx][0] + '.xhtml'
        seq = len(chapter_footnotes[ch_idx]) + 1
        fn_dom_id = f'fn-{seq}'
        ref_dom_id = f'ref-{seq}'
        fn = FootnoteDef(
            note_id=note_id,
            chapter_idx=ch_idx,
            parts=[initial_html] if initial_html else [],
            ref_anchor=f'{ch_slug}#{ref_dom_id}',
            display_num=seq,
        )
        chapter_footnotes[ch_idx].append(fn)
        if note_id:
            footnotes_by_id[note_id] = fn
            note_links[note_id] = (ch_idx, f'{ch_slug}#{fn_dom_id}', ref_dom_id)
        return fn

    # Pass 1 scan over ordered_pages to register note IDs so inline refs know their hrefs
    ref_target_chapter: dict[str, int] = {}
    sim_ch = 0
    for spread_n, page_idx, art in ordered_pages:
        sim_ch = detect_chapter_switch(spread_n, page_idx, '', sim_ch)
        for child in art.children:
            if isinstance(child, DomNode) and child.tag == 'header' and 'running-head' in child.classes:
                rt = next((c.text().strip() for c in child.children if isinstance(c, DomNode) and 'running-title' in c.classes), '')
                if (spread_n, page_idx) in ((127, 0), (128, 0), (128, 1), (129, 0)) and rt:
                    sim_ch = detect_chapter_switch(spread_n, page_idx, rt, sim_ch)

        def scan_refs(node: DomNode) -> None:
            nonlocal sim_ch
            cls = node.classes
            if node.tag == 'header' and 'running-head' in cls:
                return
            if node.tag in ('h3', 'span') and ('chapter-heading' in cls or 'restored-heading' in cls or 's153-title' in cls):
                sim_ch = detect_chapter_switch(spread_n, page_idx, node.text(), sim_ch)
            if node.tag == 'a' and ('verified-note-ref' in cls or 'footnote-ref' in cls):
                raw_id = node.attrs.get('href', '').lstrip('#')
                if raw_id and raw_id not in ref_target_chapter:
                    ref_target_chapter[raw_id] = sim_ch
            for ch in node.children:
                if isinstance(ch, DomNode):
                    scan_refs(ch)

        scan_refs(art)

    sim_ch = 0
    last_fn: FootnoteDef | None = None
    for spread_n, page_idx, art in ordered_pages:
        sim_ch = detect_chapter_switch(spread_n, page_idx, '', sim_ch)
        for child in art.children:
            if isinstance(child, DomNode) and child.tag == 'header' and 'running-head' in child.classes:
                rt = next((c.text().strip() for c in child.children if isinstance(c, DomNode) and 'running-title' in c.classes), '')
                if (spread_n, page_idx) in ((127, 0), (128, 0), (128, 1), (129, 0)) and rt:
                    sim_ch = detect_chapter_switch(spread_n, page_idx, rt, sim_ch)

        def scan_notes(node: DomNode) -> None:
            nonlocal sim_ch, last_fn
            cls = node.classes
            if node.tag == 'header' and 'running-head' in cls:
                return
            if node.tag in ('h3', 'span') and ('chapter-heading' in cls or 'restored-heading' in cls or 's153-title' in cls):
                sim_ch = detect_chapter_switch(spread_n, page_idx, node.text(), sim_ch)
            if 'book-footnote' in cls or 's153-footnote' in cls or 'long-note-part' in cls:
                nid = node.attrs.get('id', '')
                raw_txt = node.text()
                is_cont = bool(cls & {'footnote-continuation', 'previous-page-note', 'previous-spread-note', 'long-note-part'})
                if spread_n == 137 and 'previous-page-note' in cls and '1 Blackstone' in raw_txt:
                    register_note('footnote-137-s3-1', ref_target_chapter.get('footnote-137-s3-1', 15), '')
                    return
                if spread_n == 137 and nid == 'footnote-137-s3-1':
                    last_fn = register_note('footnote-137-s3-2', ref_target_chapter.get('footnote-137-s3-2', sim_ch), '')
                    return
                if spread_n == 137 and nid == 'footnote-137-s3-2':
                    return
                if is_cont and last_fn is not None:
                    return
                target_ch = ref_target_chapter.get(nid, sim_ch) if nid else sim_ch
                last_fn = register_note(nid, target_ch, '')
                return
            for ch in node.children:
                if isinstance(ch, DomNode):
                    scan_notes(ch)

        scan_notes(art)

    # Pass 2: build chapter blocks & populate footnote XHTML bodies
    chapter_blocks: list[list[Block]] = [[] for _ in CHAPTER_SPECS]
    page_to_chapter: dict[str, str] = {}
    index_lines: list[str] = []
    emitted_refs: set[tuple[int, str]] = set()

    cur_ch = 0
    last_populated_fn: FootnoteDef | None = None
    missing_86_87_noted = False
    all_body_pages = {
        p for n in range(8, 161) for p in reader.page_labels(n) if p
    }

    def render_note_content(node: DomNode) -> str:
        """Render inner HTML of a footnote span (supporting embedded mini-tables & citations)."""
        if 'restored-table' in node.classes:
            return _render_restored_table(node, note_links)
        pieces: list[str] = []
        buf: list[str] = []

        def flush_buf() -> None:
            if not buf:
                return
            raw = ''.join(buf)
            buf.clear()
            raw = _strip_leading_note_number(raw)
            for para in raw.split('\n'):
                p_clean = para.lstrip('\u2003 ').strip()
                if p_clean:
                    pieces.append(f'<p>{p_clean}</p>')

        for ch in node.children:
            if isinstance(ch, DomNode) and 'restored-table' in ch.classes:
                flush_buf()
                pieces.append(_render_restored_table(ch, note_links))
            elif isinstance(ch, DomNode) and 'footnote-citation' in ch.classes:
                flush_buf()
                pieces.append(f'<p class="right-note">{_inline_xhtml(ch, note_links).strip()}</p>')
            else:
                buf.append(_inline_xhtml(ch, note_links))
        flush_buf()
        return ''.join(pieces)

    for spread_n, page_idx, art in ordered_pages:
        cur_ch = detect_chapter_switch(spread_n, page_idx, '', cur_ch)
        art_cls = art.classes

        # Insert editorial gap notice between spreads 50 and 51 if pp. 86-87 are still absent
        if spread_n == 51 and page_idx == 0 and not missing_86_87_noted:
            missing_86_87_noted = True
            if '86' not in all_body_pages and '87' not in all_body_pages:
                chapter_blocks[cur_ch].append(Paragraph(
                    xhtml='[Pages 86–87 are absent from the current scan set.]',
                    plain='[Pages 86–87 are absent from the current scan set.]',
                    had_indent=True,
                    css_class='editorial-gap',
                    mergeable=False,
                ))

        # Check running-head for page number and special section titles on 127/128/129
        for child in art.children:
            if isinstance(child, DomNode) and child.tag == 'header' and 'running-head' in child.classes:
                rp = next((c.text().strip() for c in child.children if isinstance(c, DomNode) and 'running-page' in c.classes), '')
                rt = next((c.text().strip() for c in child.children if isinstance(c, DomNode) and 'running-title' in c.classes), '')
                if rp and rp != '—':
                    is_front = spread_n < 8 or (spread_n == 8 and page_idx == 0)
                    anchor_id = f'fpage-{rp}' if is_front else f'page-{rp}'
                    chapter_blocks[cur_ch].append(PageBreak(anchor_id=anchor_id, label=rp))
                    if not is_front:
                        page_to_chapter[rp] = CHAPTER_SPECS[cur_ch][0] + '.xhtml'
                if (spread_n, page_idx) in ((127, 0), (128, 0), (128, 1), (129, 0)) and rt:
                    cur_ch = detect_chapter_switch(spread_n, page_idx, rt, cur_ch)
                    chapter_blocks[cur_ch].append(Heading(level=2, xhtml=escape(rt), plain=rt))

        # Front matter & final publisher pages
        if spread_n in (161, 162, 163, 164, 165):
            lines_html: list[str] = []
            for child in art.children:
                if isinstance(child, DomNode) and child.tag == 'header':
                    continue
                if isinstance(child, DomNode):
                    txt = child.text().strip().replace('INTRO-\nDUCTION', 'INTRODUCTION')
                    if txt:
                        for para in txt.split('\n\n'):
                            p_lines = '<br/>'.join(escape(ln.lstrip('\u2003 ').strip()) for ln in para.splitlines() if ln.strip())
                            if p_lines:
                                lines_html.append(f'<p>{p_lines}</p>')
            if lines_html:
                chapter_blocks[cur_ch].append(BlockHtml(f'<div class="front-box">{"".join(lines_html)}</div><hr class="section-rule"/>'))
            continue

        # Index pages (156..160)
        if 156 <= spread_n <= 160:
            for child in art.children:
                if isinstance(child, DomNode) and 'index-column' in child.classes:
                    col_text = child.text()
                    for raw_ln in col_text.splitlines():
                        s = raw_ln.strip()
                        if not s:
                            continue
                        # Join continuation lines (indented or after hyphen)
                        if index_lines and index_lines[-1].endswith('-'):
                            index_lines[-1] = index_lines[-1][:-1] + s
                        elif index_lines and (raw_ln.startswith((' ', '\u2003')) or (s[0].islower() and not re.match(r'^[a-z]\.\s', s))):
                            index_lines[-1] = index_lines[-1] + ' ' + s
                        else:
                            index_lines.append(s)
            continue

        # Standard prose / table / notes pages (spreads 1..155)
        def process_container(container: DomNode) -> None:
            nonlocal cur_ch, last_populated_fn
            c_cls = container.classes
            if container.tag == 'header' and 'running-head' in c_cls:
                return
            if container.tag == 'div' and (c_cls & {'chapter-start-number', 's153-page-number', 's164-page-number'}):
                return
            if container.tag == 'div' and 'table-wrap' in c_cls:
                for sub in container.children:
                    if isinstance(sub, DomNode) and sub.tag == 'table':
                        chapter_blocks[cur_ch].append(BlockHtml(_render_book_table(sub, note_links, emitted_refs, cur_ch)))
                return
            if container.tag == 'div' and 'epitaph' in c_cls:
                ep_lines = [escape(sub.text().strip()) for sub in container.children if isinstance(sub, DomNode) and sub.text().strip()]
                chapter_blocks[cur_ch].append(BlockHtml('<div class="front-box">' + ''.join(f'<p>{ln}</p>' for ln in ep_lines) + '</div>'))
                return
            if container.tag == 'blockquote':
                q_txt = _inline_xhtml(container, note_links, emitted_refs, cur_ch).strip()
                if q_txt:
                    chapter_blocks[cur_ch].append(BlockHtml(f'<blockquote class="extract"><p>{q_txt}</p></blockquote>'))
                return
            if container.tag == 'h3':
                plain_h = container.text().strip()
                if not plain_h:
                    return
                new_ch = detect_chapter_switch(spread_n, page_idx, plain_h, cur_ch)
                if new_ch != cur_ch:
                    # Move any pagebreak at the very end of old chapter to start of new chapter
                    if chapter_blocks[cur_ch] and isinstance(chapter_blocks[cur_ch][-1], PageBreak):
                        pb = chapter_blocks[cur_ch].pop()
                        chapter_blocks[new_ch].append(pb)
                        if pb.anchor_id.startswith('page-'):
                            page_to_chapter[pb.label] = CHAPTER_SPECS[new_ch][0] + '.xhtml'
                    cur_ch = new_ch
                lvl = 1 if plain_h.upper().startswith(('SECTION ', 'TABLE ', 'EDITOR', 'INTRODUCTION')) else 2
                chapter_blocks[cur_ch].append(Heading(level=lvl, xhtml=_inline_xhtml(container, note_links, emitted_refs, cur_ch).strip(), plain=plain_h))
                return

            # <p> or <pre> container: walk child spans and text chunks
            text_acc: list[str] = []
            plain_acc: list[str] = []

            def flush_text_acc() -> None:
                if not text_acc:
                    return
                xh = ''.join(text_acc)
                pl = ''.join(plain_acc)
                text_acc.clear()
                plain_acc.clear()
                for xh_part, pl_part in zip(re.split(r'\n\s*\n|\n(?=\u2003)', xh), re.split(r'\n\s*\n|\n(?=\u2003)', pl)):
                    p_obj = _make_paragraph(xh_part, pl_part)
                    if p_obj:
                        chapter_blocks[cur_ch].append(p_obj)

            for ch in container.children:
                if isinstance(ch, str):
                    text_acc.append(escape(ch))
                    plain_acc.append(ch)
                    continue
                sub_cls = ch.classes
                # Footnotes and continuations
                if sub_cls & {'book-footnote', 's153-footnote', 'long-note-part'}:
                    flush_text_acc()
                    nid = ch.attrs.get('id', '')
                    raw_txt = ch.text()
                    is_cont = bool(sub_cls & {'footnote-continuation', 'previous-page-note', 'previous-spread-note', 'long-note-part'})
                    if spread_n == 137 and 'previous-page-note' in sub_cls and '1 Blackstone' in raw_txt:
                        before_b, after_b = raw_txt.split('1 Blackstone', 1)
                        if last_populated_fn is not None and before_b.strip():
                            last_populated_fn.parts.append(f'<p>{escape(before_b.strip())}</p>')
                        fn_b = footnotes_by_id.get('footnote-137-s3-1')
                        if fn_b is not None:
                            fn_b.parts.append(f'<p>{escape(("Blackstone" + after_b).strip())}</p>')
                        continue
                    if spread_n == 137 and nid == 'footnote-137-s3-1':
                        fn2 = footnotes_by_id.get('footnote-137-s3-2')
                        if fn2 is not None:
                            fn2.parts.append(render_note_content(ch))
                            last_populated_fn = fn2
                        continue
                    if spread_n == 137 and nid == 'footnote-137-s3-2':
                        if last_populated_fn is not None:
                            last_populated_fn.parts.append(render_note_content(ch))
                        continue
                    if is_cont and last_populated_fn is not None:
                        last_populated_fn.parts.append(render_note_content(ch))
                    else:
                        fn_obj = footnotes_by_id.get(nid) if nid else None
                        if fn_obj is None:
                            # Fallback match by chapter
                            for cand in chapter_footnotes[cur_ch]:
                                if not cand.parts:
                                    fn_obj = cand
                                    break
                        if fn_obj is not None:
                            fn_obj.parts.append(render_note_content(ch))
                            last_populated_fn = fn_obj
                    continue

                if 'restored-heading' in sub_cls or 's153-title' in sub_cls or 's153-subtitle' in sub_cls:
                    flush_text_acc()
                    plain_h = ch.text().strip()
                    if not plain_h:
                        continue
                    # Avoid duplicate 'NOTES' running heads on spreads 154/155
                    if plain_h == 'NOTES' and spread_n in (154, 155):
                        continue
                    new_ch = detect_chapter_switch(spread_n, page_idx, plain_h, cur_ch)
                    if new_ch != cur_ch:
                        cur_ch = new_ch
                    lvl = 1 if plain_h.upper().startswith(('SECTION ', 'NOTES')) or plain_h in ('CONCLUSION', 'REMARKS ON PENITENTIARY HOUSES', 'HULKS ON THE THAMES') else 2
                    if 'circuit-heading' in sub_cls or 's153-subtitle' in sub_cls or 'subtable-heading' in sub_cls:
                        lvl = 3
                    xh_full = _inline_xhtml(ch, note_links, emitted_refs, cur_ch).strip()
                    if '\n' in plain_h:
                        p_lines = plain_h.split('\n')
                        x_lines = xh_full.split('\n')
                        if len(p_lines) >= 2 and len(p_lines[1].strip()) > 80:
                            chapter_blocks[cur_ch].append(Heading(level=3, xhtml=x_lines[0].strip(), plain=p_lines[0].strip()))
                            for x_tail, p_tail in zip(x_lines[1:], p_lines[1:]):
                                p_obj = _make_paragraph(x_tail, p_tail)
                                if p_obj:
                                    chapter_blocks[cur_ch].append(p_obj)
                            continue
                    chapter_blocks[cur_ch].append(Heading(level=lvl, xhtml=xh_full, plain=plain_h))
                    continue

                if 's153-reference' in sub_cls:
                    flush_text_acc()
                    ref_txt = ch.text().strip()
                    chapter_blocks[cur_ch].append(Paragraph(xhtml=escape(ref_txt), plain=ref_txt, css_class='note-reference', mergeable=False))
                    continue

                if 's153-source' in sub_cls or 'book-signatures' in sub_cls:
                    flush_text_acc()
                    s_txt = ch.text().strip()
                    chapter_blocks[cur_ch].append(Paragraph(xhtml=escape(s_txt), plain=s_txt, css_class='right-note', mergeable=False))
                    continue

                if 'fee-subheading' in sub_cls:
                    flush_text_acc()
                    sub_txt = ch.text().strip()
                    chapter_blocks[cur_ch].append(Paragraph(xhtml=_inline_xhtml(ch, note_links, emitted_refs, cur_ch).strip(), plain=sub_txt, css_class='fee-subheading', mergeable=False))
                    continue

                if 'restored-table' in sub_cls:
                    flush_text_acc()
                    tbl_html = _render_restored_table(ch, note_links, emitted_refs, cur_ch)
                    if tbl_html:
                        chapter_blocks[cur_ch].append(BlockHtml(tbl_html))
                    continue

                if 'prison-profile' in sub_cls:
                    flush_text_acc()
                    prof_html = _render_prison_profile(ch, note_links, emitted_refs, cur_ch)
                    if prof_html:
                        chapter_blocks[cur_ch].append(BlockHtml(prof_html))
                    continue

                if 'book-verse' in sub_cls or 'inscription' in sub_cls:
                    flush_text_acc()
                    v_lines = '<br/>'.join(
                        ln.strip() for ln in _inline_xhtml(ch, note_links, emitted_refs, cur_ch).splitlines() if ln.strip()
                    )
                    if v_lines:
                        chapter_blocks[cur_ch].append(BlockHtml(f'<blockquote class="verse"><p>{v_lines}</p></blockquote>'))
                    continue

                if 'book-list' in sub_cls:
                    flush_text_acc()
                    items = [
                        f'<p>{ln.lstrip("  ").strip()}</p>'
                        for ln in _inline_xhtml(ch, note_links, emitted_refs, cur_ch).splitlines()
                        if ln.strip()
                    ]
                    if items:
                        chapter_blocks[cur_ch].append(BlockHtml(f'<div class="book-list">{"".join(items)}</div>'))
                    continue

                if 'verified-paragraph' in sub_cls:
                    flush_text_acc()
                    xh = _inline_xhtml(ch, note_links, emitted_refs, cur_ch)
                    pl = ch.text()
                    # A single verified-paragraph can hold multiple \n-separated paragraphs
                    xh_lines = xh.split('\n')
                    pl_lines = pl.split('\n')
                    for x_ln, p_ln in zip(xh_lines, pl_lines):
                        p_obj = _make_paragraph(x_ln, p_ln)
                        if p_obj:
                            chapter_blocks[cur_ch].append(p_obj)
                    continue

                # Inline node inside direct <p>/<pre> prose (e.g. spreads 5, 6, 151, 152, 153)
                text_acc.append(_inline_xhtml(ch, note_links, emitted_refs, cur_ch))
                plain_acc.append(ch.text())

            flush_text_acc()

        for child in art.children:
            if isinstance(child, DomNode):
                process_container(child)

    # Append linked Index entries to chapter 19 ('20-index')
    if index_lines:
        idx_paras = [
            f'<p>{_link_page_refs_in_index(escape(line), page_to_chapter)}</p>'
            for line in index_lines
        ]
        chapter_blocks[19].insert(0, Heading(level=1, xhtml='INDEX', plain='INDEX'))
        # Place index entries before the final publisher imprint box
        imprint_tail = [b for b in chapter_blocks[19] if isinstance(b, BlockHtml)]
        other_head = [b for b in chapter_blocks[19] if not isinstance(b, BlockHtml)]
        chapter_blocks[19] = other_head + [BlockHtml(f'<div class="index-entries">{"".join(idx_paras)}</div>')] + imprint_tail

    # Assemble & XML-validate all chapter XHTML files
    chapter_files: list[tuple[str, str, str]] = []  # (slug, title, xhtml_str)
    page_list_entries: list[tuple[str, str, str]] = []  # (label, href, title)

    for ch_idx, (slug, ch_title) in enumerate(CHAPTER_SPECS):
        stitched = _stitch_blocks(chapter_blocks[ch_idx])
        if not stitched and not chapter_footnotes[ch_idx]:
            continue
        body_parts: list[str] = []
        # Add chapter title if the chapter doesn't start with an <h1>/<h2>
        first_real = next((b for b in stitched if not isinstance(b, PageBreak)), None)
        if ch_idx in (1, 2, 3, 17) and not isinstance(first_real, Heading):
            body_parts.append(f'<h1>{escape(ch_title)}</h1>')

        for blk in stitched:
            if isinstance(blk, PageBreak):
                body_parts.append(f'<span id="{blk.anchor_id}" epub:type="pagebreak" title="{escape(blk.label)}"></span>')
                if blk.anchor_id.startswith('page-'):
                    page_list_entries.append((blk.label, f'{slug}.xhtml#{blk.anchor_id}', f'Page {blk.label}'))
            elif isinstance(blk, Heading):
                tag = f'h{min(max(blk.level, 1), 3)}'
                body_parts.append(f'<{tag}>{blk.xhtml}</{tag}>')
            elif isinstance(blk, Paragraph):
                xh = blk.xhtml
                if ch_idx == 18 and blk.css_class == 'note-reference':
                    xh = _link_page_refs_in_notes(xh, page_to_chapter)
                cls_attr = f' class="{blk.css_class}"' if blk.css_class else ''
                body_parts.append(f'<p{cls_attr}>{xh}</p>')
            elif isinstance(blk, BlockHtml):
                body_parts.append(blk.xhtml)

        # Render chapter footnotes
        fns = [f for f in chapter_footnotes[ch_idx] if f.parts]
        if fns:
            fn_items: list[str] = []
            for fn in fns:
                merged_parts: list[str] = []
                for part in fn.parts:
                    if not part:
                        continue
                    if (
                        merged_parts
                        and merged_parts[-1].endswith('</p>')
                        and part.startswith('<p>')
                        and not _ends_sentence(re.sub(r'<[^>]+>', '', merged_parts[-1]))
                    ):
                        prev_p = merged_parts[-1][:-4].rstrip()
                        next_p = part[3:].lstrip()
                        if prev_p.endswith('-') and re.match(r'^[a-z]', re.sub(r'<[^>]+>', '', next_p)):
                            merged_parts[-1] = prev_p + next_p
                        else:
                            merged_parts[-1] = prev_p + ' ' + next_p
                    else:
                        merged_parts.append(part)
                fn_body = ''.join(merged_parts)
                ref_dom = f'ref-{fn.display_num}'
                if (ch_idx, ref_dom) in emitted_refs:
                    backlink = f' <a href="{fn.ref_anchor}" aria-label="Back to text">↩</a>'
                    if fn_body.endswith('</p>'):
                        fn_body = fn_body[:-4] + backlink + '</p>'
                    else:
                        fn_body += f'<p>{backlink}</p>'
                fn_items.append(f'<li id="fn-{fn.display_num}" epub:type="footnote">{fn_body}</li>')
            body_parts.append(
                '<section class="footnotes" epub:type="footnotes">'
                '<h2>Footnotes</h2>'
                f'<ol>{"".join(fn_items)}</ol>'
                '</section>'
            )

        xhtml_doc = (
            '<?xml version="1.0" encoding="utf-8"?>\n'
            '<!DOCTYPE html>\n'
            '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" xml:lang="en" lang="en">\n'
            '<head>\n'
            f'  <meta charset="utf-8"/>\n'
            f'  <title>{escape(ch_title)} — {escape(BOOK_TITLE)}</title>\n'
            '  <link rel="stylesheet" type="text/css" href="styles.css"/>\n'
            '</head>\n'
            '<body>\n'
            + '\n'.join(body_parts)
            + '\n</body>\n</html>\n'
        )
        # Strict XML validation on every generated chapter
        ET.fromstring(xhtml_doc.encode('utf-8'))
        chapter_files.append((slug, ch_title, xhtml_doc))

    # Build nav.xhtml (EPUB 3 TOC + Page List)
    toc_lis = '\n'.join(
        f'      <li><a href="{slug}.xhtml">{escape(title)}</a></li>'
        for slug, title, _ in chapter_files
    )
    page_lis = '\n'.join(
        f'      <li><a href="{href}">{escape(lbl)}</a></li>'
        for lbl, href, _ in page_list_entries
    )
    nav_xhtml = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<!DOCTYPE html>\n'
        '<html xmlns="http://www.w3.org/1999/xhtml" xmlns:epub="http://www.idpf.org/2007/ops" xml:lang="en" lang="en">\n'
        '<head>\n'
        '  <meta charset="utf-8"/>\n'
        f'  <title>Contents — {escape(BOOK_TITLE)}</title>\n'
        '  <link rel="stylesheet" type="text/css" href="styles.css"/>\n'
        '</head>\n'
        '<body>\n'
        '  <nav id="toc" epub:type="toc">\n'
        '    <h1>Contents</h1>\n'
        f'    <ol>\n{toc_lis}\n    </ol>\n'
        '  </nav>\n'
        '  <nav id="page-list" epub:type="page-list" hidden="hidden">\n'
        '    <h2>Pages</h2>\n'
        f'    <ol>\n{page_lis}\n    </ol>\n'
        '  </nav>\n'
        '</body>\n</html>\n'
    )
    ET.fromstring(nav_xhtml.encode('utf-8'))

    # Build toc.ncx for backwards compatibility
    nav_points = '\n'.join(
        f'    <navPoint id="navPoint-{i}" playOrder="{i}">'
        f'<navLabel><text>{escape(title)}</text></navLabel>'
        f'<content src="{slug}.xhtml"/></navPoint>'
        for i, (slug, title, _) in enumerate(chapter_files, 1)
    )
    toc_ncx = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<ncx xmlns="http://www.daisy.org/z3986/2005/ncx/" version="2005-1">\n'
        '  <head>\n'
        f'    <meta name="dtb:uid" content="{BOOK_UUID}"/>\n'
        '    <meta name="dtb:depth" content="1"/>\n'
        '    <meta name="dtb:totalPageCount" content="0"/>\n'
        '    <meta name="dtb:maxPageNumber" content="0"/>\n'
        '  </head>\n'
        f'  <docTitle><text>{escape(BOOK_TITLE)}</text></docTitle>\n'
        f'  <docAuthor><text>{escape(BOOK_AUTHOR)}</text></docAuthor>\n'
        f'  <navMap>\n{nav_points}\n  </navMap>\n'
        '</ncx>\n'
    )
    ET.fromstring(toc_ncx.encode('utf-8'))

    modified = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
    manifest_items = [
        '    <item id="css" href="styles.css" media-type="text/css"/>',
        '    <item id="nav" href="nav.xhtml" media-type="application/xhtml+xml" properties="nav"/>',
        '    <item id="ncx" href="toc.ncx" media-type="application/x-dtbncx+xml"/>',
    ]
    spine_items = ['    <itemref idref="nav"/>']
    for i, (slug, _, _) in enumerate(chapter_files, 1):
        item_id = f'ch{i:02d}'
        manifest_items.append(f'    <item id="{item_id}" href="{slug}.xhtml" media-type="application/xhtml+xml"/>')
        if i == 1:
            spine_items.insert(0, f'    <itemref idref="{item_id}"/>')
        else:
            spine_items.append(f'    <itemref idref="{item_id}"/>')

    content_opf = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<package xmlns="http://www.idpf.org/2007/opf" version="3.0" unique-identifier="bookid" xml:lang="en">\n'
        '  <metadata xmlns:dc="http://purl.org/dc/elements/1.1/">\n'
        f'    <dc:identifier id="bookid">{BOOK_UUID}</dc:identifier>\n'
        f'    <dc:title>{escape(BOOK_TITLE)}</dc:title>\n'
        f'    <dc:creator>{escape(BOOK_AUTHOR)}</dc:creator>\n'
        f'    <dc:description>{escape(BOOK_SUBTITLE)}</dc:description>\n'
        '    <dc:language>en</dc:language>\n'
        '    <dc:publisher>J. M. Dent &amp; Sons Ltd. / Everyman’s Library (1929)</dc:publisher>\n'
        f'    <meta property="dcterms:modified">{modified}</meta>\n'
        '  </metadata>\n'
        '  <manifest>\n'
        + '\n'.join(manifest_items)
        + '\n  </manifest>\n'
        '  <spine toc="ncx">\n'
        + '\n'.join(spine_items)
        + '\n  </spine>\n'
        '</package>\n'
    )
    ET.fromstring(content_opf.encode('utf-8'))

    container_xml = (
        '<?xml version="1.0" encoding="utf-8"?>\n'
        '<container version="1.0" xmlns="urn:oasis:names:tc:opendocument:xmlns:container">\n'
        '  <rootfiles>\n'
        '    <rootfile full-path="OEBPS/content.opf" media-type="application/oebps-package+xml"/>\n'
        '  </rootfiles>\n'
        '</container>\n'
    )

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as zf:
        # Per EPUB OCF spec: 'mimetype' MUST be first and uncompressed (ZIP_STORED)
        mi = zipfile.ZipInfo('mimetype')
        mi.compress_type = zipfile.ZIP_STORED
        zf.writestr(mi, b'application/epub+zip')
        zf.writestr('META-INF/container.xml', container_xml.encode('utf-8'), compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr('OEBPS/styles.css', EPUB_CSS.encode('utf-8'), compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr('OEBPS/content.opf', content_opf.encode('utf-8'), compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr('OEBPS/nav.xhtml', nav_xhtml.encode('utf-8'), compress_type=zipfile.ZIP_DEFLATED)
        zf.writestr('OEBPS/toc.ncx', toc_ncx.encode('utf-8'), compress_type=zipfile.ZIP_DEFLATED)
        for slug, _, xhtml_doc in chapter_files:
            zf.writestr(f'OEBPS/{slug}.xhtml', xhtml_doc.encode('utf-8'), compress_type=zipfile.ZIP_DEFLATED)
    return buf.getvalue()


def main() -> None:
    parser = argparse.ArgumentParser(description='Export The State of the Prisons to EPUB 3.')
    parser.add_argument('-o', '--output', default='John_Howard_The_State_of_the_Prisons_EN.epub',
                        help='Output .epub file path')
    args = parser.parse_args()
    data = build_epub_bytes()
    out_path = Path(args.output)
    out_path.write_bytes(data)
    print(f'Wrote {out_path} ({len(data):,} bytes)')


if __name__ == '__main__':
    main()
