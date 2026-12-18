"""Чистый постраничный документ книги для «Читалки 2.0» (Оригинал EN + Перевод RU).

Строит канонический книжный корпус из собранного EPUB (`export_epub.build_epub_bytes`),
разбивает 20 глав на удобные логические книжные страницы без разрыва абзацев и предложений,
прикрепляет сноски к низу соответствующей страницы и управляет слоем русского LLM-перевода
(`book_translations_ru.json`) и пользовательских правок (`book_translation_edits.json`).
"""

from __future__ import annotations

from dataclasses import dataclass, field
from functools import lru_cache
from hashlib import sha256
from html import escape
import io
import json
from pathlib import Path
import re
import xml.etree.ElementTree as ET
import zipfile

import export_epub
import inline_editor

ROOT = Path(__file__).resolve().parent
BOOK_TRANSLATIONS_PATH = ROOT / 'book_translations_ru.json'
BOOK_EDITS_PATH = ROOT / 'book_translation_edits.json'
BOOK_STATUS_PATH = ROOT / 'book_translation_status.json'
BOOK_VARIANTS_PATH = ROOT / 'book_translation_variants.json'

XHTML_NS = 'http://www.w3.org/1999/xhtml'
EPUB_NS = 'http://www.idpf.org/2007/ops'
NS = {'xhtml': XHTML_NS, 'epub': EPUB_NS}

TARGET_PAGE_CHARS = 3000
HEADING_BREAK_CHARS = 1800

CHAPTER_TITLES_RU: dict[str, str] = {
    '01-frontmatter': 'Титульные листы и биографическая справка',
    '02-editors-introduction': 'Вступительная статья редактора (К. Рак)',
    '03-editors-note': 'От редактора',
    '04-introduction': 'Введение Джона Говарда',
    '05-section-1': 'Раздел I. Общий обзор бедствий в тюрьмах',
    '06-section-2': 'Раздел II. Дурные обычаи в тюрьмах',
    '07-section-3': 'Раздел III. Предлагаемые улучшения в устройстве и управлении тюрем',
    '08-section-4': 'Раздел IV. Отчёт об иностранных тюрьмах',
    '09-section-5': 'Раздел V. Военнопленные в Англии',
    '10-section-6': 'Раздел VI. Шотландские и ирландские тюрьмы',
    '11-section-7': 'Раздел VII. Подробный отчёт об английских тюрьмах',
    '12-quarantine-venice': 'Карантин в Венеции',
    '13-charter-schools': 'Замечания о чартерных школах',
    '14-the-hulks': 'Плавучие тюрьмы (Темза, Плимут, Госпорт, Портсмут)',
    '15-gaol-fever': 'Замечания о тюремной горячке',
    '16-penitentiary-houses': 'Замечания о пенитенциарных домах',
    '17-conclusion': 'Заключение',
    '18-tables': 'Таблицы (I–VIII)',
    '19-notes': 'Редакторские примечания (A–F)',
    '20-index': 'Алфавитный указатель',
}

CHAPTER_START_SPREADS: dict[str, int] = {
    '01-frontmatter': 161,
    '02-editors-introduction': 1,
    '03-editors-note': 5,
    '04-introduction': 6,
    '05-section-1': 8,
    '06-section-2': 13,
    '07-section-3': 17,
    '08-section-4': 31,
    '09-section-5': 78,
    '10-section-6': 80,
    '11-section-7': 85,
    '12-quarantine-venice': 129,
    '13-charter-schools': 130,
    '14-the-hulks': 133,
    '15-gaol-fever': 136,
    '16-penitentiary-houses': 137,
    '17-conclusion': 140,
    '18-tables': 145,
    '19-notes': 153,
    '20-index': 156,
}

SUPERSCRIPT_TO_INT = {
    '⁰': '0', '¹': '1', '²': '2', '³': '3', '⁴': '4',
    '⁵': '5', '⁶': '6', '⁷': '7', '⁸': '8', '⁹': '9',
}
INT_TO_SUPERSCRIPT = {v: k for k, v in SUPERSCRIPT_TO_INT.items()}


def int_to_sup(num_str: str) -> str:
    return ''.join(INT_TO_SUPERSCRIPT.get(ch, ch) for ch in str(num_str))


def sup_to_int(sup_str: str) -> str:
    return ''.join(SUPERSCRIPT_TO_INT.get(ch, ch) for ch in sup_str)


@dataclass
class TableCellSpec:
    tag: str  # 'th' or 'td'
    text: str
    colspan: int = 1
    rowspan: int = 1
    css_class: str = ''


@dataclass
class TableSpec:
    head_rows: list[list[TableCellSpec]] = field(default_factory=list)
    body_rows: list[list[TableCellSpec]] = field(default_factory=list)
    has_caption: bool = False


@dataclass
class DocBlock:
    block_id: str          # 'b0', 'b1', ...
    tag: str               # 'h1', 'h2', 'h3', 'p', 'blockquote', 'div', 'table', 'hr'
    css_class: str
    en_text: str           # editable/plain representation (for tables: TSV rows)
    en_html: str           # rich inner/block HTML for original side
    fn_nums: list[str] = field(default_factory=list)
    page_anchors: list[str] = field(default_factory=list)
    table_spec: TableSpec | None = None


@dataclass
class DocFootnote:
    fn_id: str             # 'fn-1'
    num: str               # '1'
    en_text: str
    en_html: str
    sub_fn_keys: list[str] = field(default_factory=list)


@dataclass
class BookPage:
    page_num: int          # 1-based page in clean assembled document
    chapter_idx: int       # 1..20
    chapter_slug: str
    chapter_title_en: str
    chapter_title_ru: str
    chapter_page_idx: int  # 1-based page within chapter
    chapter_page_count: int
    source_spread: int     # representative scan spread 1..165 for «К скану»
    printed_pages: list[str]
    blocks: list[DocBlock]
    footnotes: list[DocFootnote]


@dataclass
class ChapterSummary:
    chapter_idx: int
    slug: str
    title_en: str
    title_ru: str
    start_page: int
    end_page: int
    page_count: int


@dataclass
class BookCorpus:
    pages: list[BookPage]
    chapters: list[ChapterSummary]
    anchor_to_page: dict[str, int]   # e.g. '07-section-3.xhtml#page-37' -> BookPage.page_num
    spread_to_page: dict[int, int]


def _local_tag(el: ET.Element) -> str:
    return el.tag.split('}')[-1]


def _extract_inline_en(el: ET.Element) -> tuple[str, str, list[str], list[str]]:
    """Return (plain_text_with_sup, rich_inner_html, fn_nums, page_anchors)."""
    plain_parts: list[str] = []
    html_parts: list[str] = []
    fn_nums: list[str] = []
    anchors: list[str] = []

    def walk(node: ET.Element) -> None:
        if node.text:
            plain_parts.append(node.text)
            html_parts.append(escape(node.text))
        for child in list(node):
            ctag = _local_tag(child)
            ccls = child.attrib.get('class', '')
            epub_type = child.attrib.get(f'{{{EPUB_NS}}}type', '')
            if ctag == 'span' and epub_type == 'pagebreak':
                aid = child.attrib.get('id', '')
                if aid:
                    anchors.append(aid)
            elif ctag == 'a' and ('noteref' in ccls or epub_type == 'noteref'):
                href = child.attrib.get('href', '')
                m_fn = re.search(r'#fn-(\d+)', href)
                fn_key = m_fn.group(1) if m_fn else ''.join(child.itertext()).strip()
                if fn_key:
                    fn_nums.append(fn_key)
                    plain_parts.append(f'\x00FN{fn_key}\x00')
                    html_parts.append(f'{{{{FN:{fn_key}}}}}')
            elif ctag == 'br':
                plain_parts.append('\n')
                html_parts.append('<br>')
            elif ctag in ('em', 'i', 'strong', 'b', 'small', 'sup', 'sub'):
                html_parts.append(f'<{ctag}>')
                walk(child)
                html_parts.append(f'</{ctag}>')
            elif ctag == 'a':
                href = child.attrib.get('href', '')
                html_parts.append(f'<a class="doc-int-link" data-epub-href="{escape(href, quote=True)}" href="{escape(href, quote=True)}">')
                walk(child)
                html_parts.append('</a>')
            else:
                walk(child)
            if child.tail:
                plain_parts.append(child.tail)
                html_parts.append(escape(child.tail))

    walk(el)
    plain = re.sub(r'[ \t]+\n', '\n', ''.join(plain_parts)).strip()
    rich = ''.join(html_parts).strip()
    return plain, rich, fn_nums, anchors


def _parse_table(el: ET.Element) -> tuple[TableSpec, str, str, list[str], list[str]]:
    spec = TableSpec()
    tsv_rows: list[str] = []
    fn_nums: list[str] = []
    anchors: list[str] = []

    def parse_tr(tr_el: ET.Element) -> list[TableCellSpec]:
        row_cells: list[TableCellSpec] = []
        row_texts: list[str] = []
        for cell in list(tr_el):
            ctag = _local_tag(cell)
            if ctag not in ('th', 'td'):
                continue
            plain, _, c_fns, c_anc = _extract_inline_en(cell)
            fn_nums.extend(c_fns)
            anchors.extend(c_anc)
            clean_cell = ' '.join(plain.splitlines()).strip()
            colspan = int(cell.attrib.get('colspan', '1') or '1')
            rowspan = int(cell.attrib.get('rowspan', '1') or '1')
            ccls = cell.attrib.get('class', '')
            row_cells.append(TableCellSpec(ctag, clean_cell, colspan, rowspan, ccls))
            row_texts.append(clean_cell)
        tsv_rows.append('\t'.join(row_texts))
        return row_cells

    for child in list(el):
        ctag = _local_tag(child)
        if ctag == 'caption':
            c_plain, _, c_fns, c_anc = _extract_inline_en(child)
            fn_nums.extend(c_fns)
            anchors.extend(c_anc)
            clean_cap = ' '.join(c_plain.splitlines()).strip()
            if clean_cap:
                spec.has_caption = True
                tsv_rows.insert(0, clean_cap)
        elif ctag == 'thead':
            for tr in list(child):
                if _local_tag(tr) == 'tr':
                    spec.head_rows.append(parse_tr(tr))
        elif ctag == 'tbody':
            for tr in list(child):
                if _local_tag(tr) == 'tr':
                    spec.body_rows.append(parse_tr(tr))
        elif ctag == 'tr':
            spec.body_rows.append(parse_tr(child))

    tsv_text = '\n'.join(tsv_rows)
    table_html = render_table_from_spec(spec, tsv_text, lang='en')
    return spec, tsv_text, table_html, fn_nums, anchors


def _linkify_fn_markers(escaped_html: str, lang: str) -> str:
    """Convert superscript digits (¹ ² ¹²) into clickable footnote refs."""
    prefix = 'ru' if lang == 'ru' else 'en'

    def repl(m: re.Match[str]) -> str:
        num = sup_to_int(m.group(0))
        return (
            f'<a class="doc-fn-ref" id="{prefix}-ref-{escape(num)}" '
            f'href="#{prefix}-fn-{escape(num)}"><sup>{escape(num)}</sup></a>'
        )

    return re.sub(r'[⁰¹²³⁴⁵⁶⁷⁸⁹]+', repl, escaped_html)


def render_table_from_spec(spec: TableSpec, tsv_text: str, lang: str = 'ru', query_re: re.Pattern[str] | None = None) -> str:
    lines = [ln.split('\t') for ln in (tsv_text or '').splitlines()]
    line_idx = 0

    def fmt_cell(text: str) -> str:
        if query_re is not None:
            parts: list[str] = []
            last = 0
            for m in query_re.finditer(text):
                parts.append(escape(text[last:m.start()]))
                parts.append(f'<mark>{escape(m.group(0))}</mark>')
                last = m.end()
            parts.append(escape(text[last:]))
            esc = ''.join(parts)
        else:
            esc = escape(text)
        return _linkify_fn_markers(esc, lang=lang)

    def build_rows(row_specs: list[list[TableCellSpec]]) -> str:
        nonlocal line_idx
        out_rows: list[str] = []
        for rspec in row_specs:
            vals = lines[line_idx] if line_idx < len(lines) else []
            line_idx += 1
            cells_html: list[str] = []
            for c_i, cspec in enumerate(rspec):
                val = vals[c_i].strip() if c_i < len(vals) else ''
                attrs = []
                if cspec.css_class:
                    attrs.append(f'class="{escape(cspec.css_class, quote=True)}"')
                if cspec.colspan > 1:
                    attrs.append(f'colspan="{cspec.colspan}"')
                if cspec.rowspan > 1:
                    attrs.append(f'rowspan="{cspec.rowspan}"')
                attr_s = (' ' + ' '.join(attrs)) if attrs else ''
                cells_html.append(f'<{cspec.tag}{attr_s}>{fmt_cell(val)}</{cspec.tag}>')
            out_rows.append('<tr>' + ''.join(cells_html) + '</tr>')
        return ''.join(out_rows)

    cap_html = ''
    if spec.has_caption and lines:
        cap_val = ' '.join(lines[0]).strip()
        line_idx = 1
        if cap_val:
            cap_html = f'<caption style="caption-side:top;text-align:center;font-style:italic;padding:0 0 6px;color:#3d3a33">{fmt_cell(cap_val)}</caption>'

    head_html = f'<thead>{build_rows(spec.head_rows)}</thead>' if spec.head_rows else ''
    body_html = f'<tbody>{build_rows(spec.body_rows)}</tbody>' if spec.body_rows else ''
    return f'<div class="doc-table-wrap"><table class="epub-table doc-book-table">{cap_html}{head_html}{body_html}</table></div>'


def _parse_multi_p_div(el: ET.Element) -> tuple[str, str, list[str], list[str]]:
    tag = _local_tag(el)
    cls = el.attrib.get('class', '')
    lines_plain: list[str] = []
    inner_html: list[str] = []
    fn_nums: list[str] = []
    anchors: list[str] = []
    children = [c for c in list(el) if _local_tag(c) in ('p', 'div', 'h2', 'h3')]
    if children:
        for ch in children:
            ctag = _local_tag(ch)
            ccls = ch.attrib.get('class', '')
            p_plain, p_rich, c_fns, c_anc = _extract_inline_en(ch)
            fn_nums.extend(c_fns)
            anchors.extend(c_anc)
            if p_plain:
                lines_plain.append(p_plain)
                cls_attr = f' class="{escape(ccls, quote=True)}"' if ccls else ''
                inner_html.append(f'<{ctag}{cls_attr}>{p_rich}</{ctag}>')
        plain = '\n'.join(lines_plain)
        cls_attr = f' class="{escape(cls, quote=True)}"' if cls else ''
        return plain, f'<{tag}{cls_attr}>{"".join(inner_html)}</{tag}>', fn_nums, anchors

    p_plain, p_rich, c_fns, c_anc = _extract_inline_en(el)
    cls_attr = f' class="{escape(cls, quote=True)}"' if cls else ''
    return p_plain, f'<{tag}{cls_attr}>{p_rich}</{tag}>', c_fns, c_anc


def _parse_footnotes(sec_el: ET.Element) -> dict[str, DocFootnote]:
    out: dict[str, DocFootnote] = {}
    for li in sec_el.iter():
        if _local_tag(li) == 'li' and li.attrib.get('id', '').startswith('fn-'):
            fid = li.attrib['id']
            num = fid.split('-', 1)[1]
            # Strip backlink arrow ↩
            plain_parts: list[str] = []
            html_parts: list[str] = []
            sub_fns: list[str] = []
            for p in list(li):
                if _local_tag(p) != 'p':
                    continue
                if p.text:
                    plain_parts.append(p.text)
                    html_parts.append(escape(p.text))
                for ch in list(p):
                    ctag = _local_tag(ch)
                    ccls = ch.attrib.get('class', '')
                    epub_type = ch.attrib.get(f'{{{EPUB_NS}}}type', '')
                    if ctag == 'a' and 'Back to text' in ch.attrib.get('aria-label', ''):
                        continue
                    txt = ''.join(ch.itertext())
                    if ctag == 'a' and ('noteref' in ccls or epub_type == 'noteref'):
                        href = ch.attrib.get('href', '')
                        m_fn = re.search(r'#fn-(\d+)', href)
                        fk = m_fn.group(1) if m_fn else txt.strip()
                        if fk:
                            sub_fns.append(fk)
                            plain_parts.append(f'\x00FN{fk}\x00')
                            html_parts.append(f'{{{{FN:{fk}}}}}')
                    elif ctag in ('em', 'i', 'strong', 'b'):
                        plain_parts.append(txt)
                        html_parts.append(f'<{ctag}>{escape(txt)}</{ctag}>')
                    elif ctag == 'a':
                        href = ch.attrib.get('href', '')
                        plain_parts.append(txt)
                        html_parts.append(
                            f'<a class="doc-int-link" data-epub-href="{escape(href, quote=True)}" href="{escape(href, quote=True)}">{escape(txt)}</a>'
                        )
                    else:
                        plain_parts.append(txt)
                        html_parts.append(escape(txt))
                    if ch.tail:
                        plain_parts.append(ch.tail)
                        html_parts.append(escape(ch.tail))
            plain = ' '.join(''.join(plain_parts).split()).strip()
            rich = ''.join(html_parts).strip()
            out[num] = DocFootnote(fn_id=fid, num=num, en_text=plain, en_html=rich, sub_fn_keys=sub_fns)
    return out


def _representative_spread_for_chapter(spec: tuple) -> int:
    return CHAPTER_START_SPREADS.get(spec[0], 1)


def _rewrite_internal_links(html_s: str, anchor_to_page: dict[str, int], current_slug: str) -> str:
    def repl(m: re.Match[str]) -> str:
        href = m.group(1)
        target = href
        if target.startswith('#'):
            target = f'{current_slug}.xhtml{target}'
        page_num = anchor_to_page.get(target)
        if page_num is None and '#' in target:
            fname = target.split('#', 1)[0]
            page_num = anchor_to_page.get(fname)
        if page_num is not None:
            return f'href="/parallel/{page_num}"'
        return f'href="{escape(href, quote=True)}"'

    return re.sub(r'data-epub-href="([^"]+)"\s+href="[^"]+"', repl, html_s)


@lru_cache(maxsize=2)
def _build_cached_corpus(edits_mtime_ns: int, corrections_mtime_ns: int) -> BookCorpus:
    del edits_mtime_ns, corrections_mtime_ns
    epub_bytes = export_epub.build_epub_bytes()
    zf = zipfile.ZipFile(io.BytesIO(epub_bytes))

    raw_chapter_pages: list[tuple[int, str, str, str, int, list[list[DocBlock]], dict[str, DocFootnote]]] = []

    for ch_idx, spec in enumerate(export_epub.CHAPTER_SPECS, 1):
        slug = spec[0]
        title_en = spec[1]
        title_ru = CHAPTER_TITLES_RU.get(slug, title_en)
        rep_spread = _representative_spread_for_chapter(spec)
        raw_xml = zf.read(f'OEBPS/{slug}.xhtml').decode('utf-8')
        root = ET.fromstring(raw_xml)
        body = root.find('xhtml:body', NS)
        if body is None:
            continue

        fn_map: dict[str, DocFootnote] = {}
        blocks: list[DocBlock] = []
        pending_anchors: list[str] = []

        def emit_element(el: ET.Element) -> None:
            nonlocal pending_anchors
            tag = _local_tag(el)
            cls = el.attrib.get('class', '')
            epub_type = el.attrib.get(f'{{{EPUB_NS}}}type', '')

            if tag in ('section', 'aside') and 'footnotes' in cls:
                fn_map.update(_parse_footnotes(el))
                return
            if tag == 'span' and epub_type == 'pagebreak':
                aid = el.attrib.get('id', '')
                if aid:
                    pending_anchors.append(aid)
                return
            if tag == 'div' and 'index-entries' in cls:
                for child in list(el):
                    emit_element(child)
                return
            if tag == 'hr':
                blocks.append(DocBlock(
                    block_id='',
                    tag='hr',
                    css_class=cls,
                    en_text='* * *',
                    en_html='<hr class="doc-section-rule">',
                    page_anchors=list(pending_anchors),
                ))
                pending_anchors.clear()
                return
            if tag == 'table':
                tspec, tsv, thtml, fns, anc = _parse_table(el)
                all_anc = list(pending_anchors) + anc
                pending_anchors.clear()
                blocks.append(DocBlock(
                    block_id='',
                    tag='table',
                    css_class=cls,
                    en_text=tsv,
                    en_html=thtml,
                    fn_nums=fns,
                    page_anchors=all_anc,
                    table_spec=tspec,
                ))
                return
            if tag in ('div', 'blockquote'):
                plain, bhtml, fns, anc = _parse_multi_p_div(el)
                if not plain.strip():
                    return
                all_anc = list(pending_anchors) + anc
                pending_anchors.clear()
                blocks.append(DocBlock(
                    block_id='',
                    tag=tag,
                    css_class=cls,
                    en_text=plain,
                    en_html=bhtml,
                    fn_nums=fns,
                    page_anchors=all_anc,
                ))
                return

            plain, rich, fns, anc = _extract_inline_en(el)
            if not plain.strip():
                return
            all_anc = list(pending_anchors) + anc
            pending_anchors.clear()
            cls_attr = f' class="{escape(cls, quote=True)}"' if cls else ''
            blocks.append(DocBlock(
                block_id='',
                tag=tag,
                css_class=cls,
                en_text=plain,
                en_html=f'<{tag}{cls_attr}>{rich}</{tag}>',
                fn_nums=fns,
                page_anchors=all_anc,
            ))

        for child in list(body):
            emit_element(child)

        # Paginate chapter blocks cleanly
        ch_pages: list[list[DocBlock]] = []
        cur: list[DocBlock] = []
        cur_chars = 0
        for blk in blocks:
            blen = max(len(blk.en_text), 80)
            is_heading = blk.tag in ('h1', 'h2', 'h3', 'h4')
            prev_all_headings = bool(cur) and all(x.tag in ('h1', 'h2', 'h3', 'h4') for x in cur)
            prev_is_heading = bool(cur and cur[-1].tag in ('h1', 'h2', 'h3', 'h4'))
            if cur and not prev_all_headings:
                if is_heading and not prev_is_heading and cur_chars >= HEADING_BREAK_CHARS:
                    ch_pages.append(cur)
                    cur = []
                    cur_chars = 0
                elif not prev_is_heading and (cur_chars + blen > TARGET_PAGE_CHARS):
                    ch_pages.append(cur)
                    cur = []
                    cur_chars = 0
            cur.append(blk)
            cur_chars += blen
        if cur:
            ch_pages.append(cur)

        raw_chapter_pages.append((ch_idx, slug, title_en, title_ru, rep_spread, ch_pages, fn_map))

    # Build BookPage objects + anchor maps
    all_pages: list[BookPage] = []
    chapters: list[ChapterSummary] = []
    anchor_to_page: dict[str, int] = {}
    spread_to_page: dict[int, int] = {}

    global_page = 0
    for ch_idx, slug, title_en, title_ru, rep_spread, ch_pages, fn_map in raw_chapter_pages:
        start_p = global_page + 1
        ch_total = len(ch_pages)
        anchor_to_page[f'{slug}.xhtml'] = start_p
        if rep_spread not in spread_to_page:
            spread_to_page[rep_spread] = start_p

        for p_i, p_blocks in enumerate(ch_pages, 1):
            global_page += 1
            page_fns: list[DocFootnote] = []
            fn_key_to_local: dict[str, str] = {}
            printed_labels: list[str] = []

            def register_fn(fkey: str) -> None:
                if fkey in fn_key_to_local or fkey not in fn_map:
                    return
                local_num = str(len(page_fns) + 1)
                fn_key_to_local[fkey] = local_num
                orig_fn = fn_map[fkey]
                new_fn = DocFootnote(
                    fn_id=f'fn-{local_num}',
                    num=local_num,
                    en_text=orig_fn.en_text,
                    en_html=orig_fn.en_html,
                    sub_fn_keys=list(orig_fn.sub_fn_keys),
                )
                page_fns.append(new_fn)
                for sfk in orig_fn.sub_fn_keys:
                    register_fn(sfk)

            for blk in p_blocks:
                for fkey in blk.fn_nums:
                    register_fn(fkey)

            if fn_key_to_local:
                for pfn in page_fns:
                    for fkey, lnum in fn_key_to_local.items():
                        pfn.en_text = pfn.en_text.replace(f'\x00FN{fkey}\x00', int_to_sup(lnum))
                        pfn.en_html = pfn.en_html.replace(
                            f'{{{{FN:{fkey}}}}}',
                            f'<a class="doc-fn-ref" href="#en-fn-{escape(lnum)}"><sup>{escape(lnum)}</sup></a>',
                        )
                    pfn.en_text = re.sub(r'\x00FN(\d+)\x00', lambda m: int_to_sup(m.group(1)), pfn.en_text)
                    pfn.en_html = re.sub(r'\{\{FN:(\d+)\}\}', lambda m: f'<sup>{escape(m.group(1))}</sup>', pfn.en_html)

            for b_i, blk in enumerate(p_blocks):
                blk.block_id = f'b{b_i}'
                for anc in blk.page_anchors:
                    anchor_to_page[f'{slug}.xhtml#{anc}'] = global_page
                    lbl = re.sub(r'^f?page-', '', anc)
                    if lbl and lbl not in printed_labels:
                        printed_labels.append(lbl)
                if fn_key_to_local:
                    for fkey, lnum in fn_key_to_local.items():
                        blk.en_text = blk.en_text.replace(f'\x00FN{fkey}\x00', int_to_sup(lnum))
                        blk.en_html = blk.en_html.replace(
                            f'{{{{FN:{fkey}}}}}',
                            f'<a class="doc-fn-ref" id="en-ref-{escape(lnum)}" href="#en-fn-{escape(lnum)}"><sup>{escape(lnum)}</sup></a>',
                        )
                    if blk.table_spec is not None:
                        blk.en_html = render_table_from_spec(blk.table_spec, blk.en_text, lang='en')
                # Clean any unreferenced leftover markers just in case
                blk.en_text = re.sub(r'\x00FN(\d+)\x00', lambda m: int_to_sup(m.group(1)), blk.en_text)
                blk.en_html = re.sub(
                    r'\{\{FN:(\d+)\}\}',
                    lambda m: f'<sup>{escape(m.group(1))}</sup>',
                    blk.en_html,
                )
                blk.fn_nums = [fn_key_to_local[fk] for fk in blk.fn_nums if fk in fn_key_to_local]

            all_pages.append(BookPage(
                page_num=global_page,
                chapter_idx=ch_idx,
                chapter_slug=slug,
                chapter_title_en=title_en,
                chapter_title_ru=title_ru,
                chapter_page_idx=p_i,
                chapter_page_count=ch_total,
                source_spread=rep_spread,
                printed_pages=printed_labels,
                blocks=p_blocks,
                footnotes=page_fns,
            ))

        chapters.append(ChapterSummary(
            chapter_idx=ch_idx,
            slug=slug,
            title_en=title_en,
            title_ru=title_ru,
            start_page=start_p,
            end_page=global_page,
            page_count=ch_total,
        ))

    # Rewrite internal chapter/page links to /parallel/<page_num>
    for bp in all_pages:
        for blk in bp.blocks:
            if 'data-epub-href=' in blk.en_html:
                blk.en_html = _rewrite_internal_links(blk.en_html, anchor_to_page, bp.chapter_slug)
        for fn in bp.footnotes:
            if 'data-epub-href=' in fn.en_html:
                fn.en_html = _rewrite_internal_links(fn.en_html, anchor_to_page, bp.chapter_slug)

    return BookCorpus(
        pages=all_pages,
        chapters=chapters,
        anchor_to_page=anchor_to_page,
        spread_to_page=spread_to_page,
    )


def get_corpus() -> BookCorpus:
    edits_file = ROOT / 'text_edits.json'
    corr_file = ROOT / 'corrections.json'
    e_ns = edits_file.stat().st_mtime_ns if edits_file.exists() else 0
    c_ns = corr_file.stat().st_mtime_ns if corr_file.exists() else 0
    return _build_cached_corpus(e_ns, c_ns)


# ==============================================================================
# Слой переводов документа (LLM + пользовательские правки + статусы)
# ==============================================================================

def _read_json_dict(path: Path) -> dict:
    if not path.exists():
        return {}
    try:
        data = json.loads(path.read_text(encoding='utf-8'))
        return data if isinstance(data, dict) else {}
    except (OSError, json.JSONDecodeError):
        return {}


def _read_json_for_update(path: Path) -> dict:
    """Do not overwrite an unreadable or malformed existing data file."""
    if not path.exists():
        return {}
    data = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(data, dict):
        raise ValueError(f'Некорректный файл: {path.name}')
    return data


def _write_json_atomic(path: Path, data: dict) -> None:
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True), encoding='utf-8')
    tmp.replace(path)


def load_base_translations() -> dict[str, dict[str, str]]:
    """Базовый слой LLM-переводов: {str(page_num): {'b0': '...', 'fn-1': '...'}}."""
    raw = _read_json_dict(BOOK_TRANSLATIONS_PATH)
    pages = raw.get('pages', raw) if 'pages' in raw and isinstance(raw.get('pages'), dict) else raw
    return {str(k): dict(v) for k, v in pages.items() if isinstance(v, dict)}


def load_user_page_edits() -> dict[str, dict[str, str]]:
    """Пользовательские правки поверх базового LLM-перевода."""
    raw = _read_json_dict(BOOK_EDITS_PATH)
    pages = raw.get('pages', {}) if isinstance(raw.get('pages'), dict) else {}
    return {str(k): dict(v) for k, v in pages.items() if isinstance(v, dict)}


def load_translation_variants() -> list[dict]:
    """Список спорных/неоднозначных мест перевода с предлагаемыми вариантами."""
    raw = _read_json_dict(BOOK_VARIANTS_PATH)
    items = raw.get('items', [])
    if not isinstance(items, list):
        return []
    out: list[dict] = []
    for it in items:
        if isinstance(it, dict) and it.get('id') and isinstance(it.get('options'), list) and it['options']:
            out.append(it)
    return out


def variants_for_page(page_num: int) -> list[tuple[int, dict]]:
    """Return [(1-based_idx_on_page, item_dict), ...] for a BookPage."""
    matched = [it for it in load_translation_variants() if it.get('page') == page_num]
    return list(enumerate(matched, 1))


def variants_for_spread(spread_num: int) -> list[tuple[int, dict]]:
    """Return [(1-based_idx_on_spread, item_dict), ...] for a scan spread."""
    matched = [it for it in load_translation_variants() if it.get('spread') == spread_num]
    return list(enumerate(matched, 1))


def load_variant_choices() -> dict[str, str]:
    """Выбранные пользователем варианты для спорных мест (хранятся в book_translation_edits.json)."""
    raw = _read_json_dict(BOOK_EDITS_PATH)
    vc = raw.get('variant_choices', {})
    if not isinstance(vc, dict):
        return {}
    return {str(k): str(v) for k, v in vc.items() if isinstance(v, str) and v.strip()}


def resolve_variant_in_text(item: dict, text: str, choices: dict[str, str]) -> tuple[str | None, bool]:
    """Return (matched_phrase_in_text, is_confirmed_by_user)."""
    if not text:
        return None, False
    vid = str(item.get('id', ''))
    chosen = choices.get(vid, '').strip()
    if chosen and chosen in text:
        return chosen, True
    opts = [str(o).strip() for o in item.get('options', []) if str(o).strip()]
    if not opts:
        return None, False
    default_opt = opts[0]
    # Check longer options first so a shorter prefix option never shadows a longer option
    for opt in sorted(opts, key=len, reverse=True):
        if opt in text:
            is_chosen = (vid in choices and choices[vid] == opt) or (opt != default_opt)
            return opt, is_chosen
    return None, False


def apply_variant_choice(
    variant_id: str,
    chosen_text: str = '',
    unresolve: bool = False,
) -> tuple[bool, dict | None]:
    """Apply or reset a translation variant choice in book_translation_edits.json (and spread layer if present)."""
    target = None
    for it in load_translation_variants():
        if str(it.get('id')) == str(variant_id):
            target = it
            break
    if target is None:
        return False, None

    page_num = int(target.get('page', 0) or 0)
    block_id = str(target.get('block_id', ''))
    opts = [str(o).strip() for o in target.get('options', []) if str(o).strip()]
    if not opts:
        return False, target

    raw = _read_json_for_update(BOOK_EDITS_PATH)
    pages = raw.setdefault('pages', {})
    vc = raw.setdefault('variant_choices', {})
    if not isinstance(vc, dict):
        vc = {}
        raw['variant_choices'] = vc

    new_phrase = opts[0] if unresolve else chosen_text.replace('\r\n', ' ').replace('\n', ' ').strip()
    if not new_phrase:
        return False, target

    old_recorded = str(vc.get(variant_id, '')).strip()
    candidates = []
    if old_recorded:
        candidates.append(old_recorded)
    for o in sorted(opts, key=len, reverse=True):
        if o not in candidates:
            candidates.append(o)

    if page_num > 0 and block_id:
        pkey = str(page_num)
        base_page = load_base_translations().get(pkey, {})
        user_page = dict(pages.get(pkey, {})) if isinstance(pages.get(pkey), dict) else {}
        cur_val = user_page.get(block_id, base_page.get(block_id, ''))
        if cur_val:
            replaced_val = cur_val
            for cand in candidates:
                if cand and cand in cur_val:
                    replaced_val = cur_val.replace(cand, new_phrase, 1)
                    break
            base_val = base_page.get(block_id, '').strip()
            if replaced_val.strip() != base_val:
                user_page[block_id] = replaced_val.strip()
            else:
                user_page.pop(block_id, None)
            if user_page:
                pages[pkey] = user_page
            else:
                pages.pop(pkey, None)

    if unresolve:
        vc.pop(variant_id, None)
    else:
        vc[variant_id] = new_phrase
    _write_json_atomic(BOOK_EDITS_PATH, raw)

    # Also keep /spread/<N> layer in sync if this variant maps to a translated spread
    spread_num = int(target.get('spread', 0) or 0)
    if spread_num > 0:
        try:
            import translation
            if spread_num in translation.BASE_TRANSLATIONS:
                tdata = translation.load_edits()
                cur_spread_txt = translation.current_text(spread_num, tdata)
                new_spread_txt = cur_spread_txt
                for cand in candidates:
                    if cand and cand in cur_spread_txt:
                        new_spread_txt = cur_spread_txt.replace(cand, new_phrase, 1)
                        break
                if new_spread_txt != cur_spread_txt:
                    translation.record_change(tdata, spread_num, new_spread_txt, 'edit')
                    translation.save_edits(tdata)
        except Exception:
            pass

    return True, target


def page_translation_revision(page: BookPage) -> str:
    """Fingerprint the displayed page, saved overrides and relevant choices."""
    merged, _ = get_page_translation(page)
    choices = load_variant_choices()
    relevant_choices = {str(item['id']): choices.get(str(item['id']))
                        for _, item in variants_for_page(page.page_num)}
    source = [(b.block_id, b.tag, b.en_text) for b in page.blocks]
    notes = [(fn.fn_id, fn.en_text) for fn in page.footnotes]
    payload = [page.page_num, source, notes, merged, relevant_choices]
    return sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True).encode('utf-8')).hexdigest()


def save_user_page_edits(page_num: int, new_blocks: dict[str, str], reset: bool = False) -> bool:
    raw = _read_json_for_update(BOOK_EDITS_PATH)
    pages = raw.setdefault('pages', {})
    key = str(page_num)
    if reset:
        changed = False
        if key in pages:
            del pages[key]
            changed = True
        vc = raw.get('variant_choices')
        if isinstance(vc, dict):
            page_vids = {str(it['id']) for _, it in variants_for_page(page_num)}
            for vid in list(vc.keys()):
                if vid in page_vids:
                    del vc[vid]
                    changed = True
        if changed:
            _write_json_atomic(BOOK_EDITS_PATH, raw)
        return changed

    base = load_base_translations().get(key, {})
    # Preserve overrides whose source blocks are not present in this form;
    # pagination can change, and dropping those keys would destroy edits.
    existing = pages.get(key, {})
    overrides = dict(existing) if isinstance(existing, dict) else {}
    for bid, val in new_blocks.items():
        cleaned = val.replace('\r\n', '\n').replace('\r', '\n').strip()
        base_val = base.get(bid, '').strip()
        if cleaned != base_val and (cleaned or base_val):
            overrides[bid] = cleaned
        else:
            overrides.pop(bid, None)
    if overrides:
        pages[key] = overrides
    else:
        pages.pop(key, None)
    _write_json_atomic(BOOK_EDITS_PATH, raw)
    return True


def load_page_statuses() -> dict[int, str]:
    raw = _read_json_dict(BOOK_STATUS_PATH)
    out: dict[int, str] = {}
    for k, v in raw.items():
        if str(k).isdigit() and v in ('accepted', 'needs_work', 'redo'):
            out[int(k)] = v
    return out


def set_page_status(page_num: int, status: str) -> None:
    raw = _read_json_for_update(BOOK_STATUS_PATH)
    key = str(page_num)
    if status in ('accepted', 'needs_work', 'redo'):
        raw[key] = status
    else:
        raw.pop(key, None)
    _write_json_atomic(BOOK_STATUS_PATH, raw)


def get_page_translation(page: BookPage) -> tuple[dict[str, str], str]:
    """Return (merged_blocks_dict, state_kind: 'user' | 'llm' | 'partial' | 'empty')."""
    key = str(page.page_num)
    base = load_base_translations().get(key, {})
    user = load_user_page_edits().get(key, {})
    merged = {**base, **user}

    expected_ids = [b.block_id for b in page.blocks if b.tag != 'hr'] + [f'fn-{fn.num}' for fn in page.footnotes]
    filled = sum(1 for eid in expected_ids if merged.get(eid, '').strip())
    if not expected_ids or filled == 0:
        return merged, 'empty'
    if user:
        return merged, 'user'
    if filled >= len(expected_ids):
        return merged, 'llm'
    return merged, 'partial'


def _highlight_escaped(text: str, query_re: re.Pattern[str] | None, lang: str = 'ru') -> str:
    if query_re is not None:
        parts: list[str] = []
        last = 0
        for m in query_re.finditer(text):
            parts.append(escape(text[last:m.start()]))
            parts.append(f'<mark>{escape(m.group(0))}</mark>')
            last = m.end()
        parts.append(escape(text[last:]))
        esc = ''.join(parts)
    else:
        esc = escape(text)
    return _linkify_fn_markers(esc, lang=lang)


def highlight_with_variants(
    text: str,
    query_re: re.Pattern[str] | None,
    block_variants: list[tuple[int, dict]] | None = None,
    choices: dict[str, str] | None = None,
    lang: str = 'ru',
    card_prefix: str = 'var-card',
    inline_prefix: str = 'ru-var',
) -> str:
    """Escape text, linkify footnote markers, and highlight disputed translation spans inline."""
    if query_re is not None or not block_variants:
        return _highlight_escaped(text, query_re, lang=lang)
    cmap = choices or {}
    spans: list[tuple[int, int, int, dict, str, bool]] = []
    for idx, item in block_variants:
        phrase, is_chosen = resolve_variant_in_text(item, text, cmap)
        if not phrase:
            continue
        pos = text.find(phrase)
        if pos < 0:
            continue
        end = pos + len(phrase)
        # Skip if overlapping with an already matched span
        if any(not (end <= s or pos >= e) for s, e, *_ in spans):
            continue
        spans.append((pos, end, idx, item, phrase, is_chosen))
    if not spans:
        return _highlight_escaped(text, None, lang=lang)
    spans.sort(key=lambda t: t[0])
    out: list[str] = []
    cur = 0
    for start, end, idx, item, phrase, is_chosen in spans:
        if start > cur:
            out.append(_linkify_fn_markers(escape(text[cur:start]), lang=lang))
        vid = str(item.get('id', ''))
        en_src = str(item.get('en', ''))
        opts_preview = ' / '.join(str(o) for o in item.get('options', [])[:4])
        tip = f'Спорное место #{idx} (ориг.: {en_src}). Варианты: {opts_preview}'
        cls = 'doc2-variant-hl is-chosen' if is_chosen else 'doc2-variant-hl'
        badge = f'✓{idx}' if is_chosen else f'?{idx}'
        inner = _linkify_fn_markers(escape(phrase), lang=lang)
        out.append(
            f'<a class="{cls}" id="{inline_prefix}-{escape(vid)}" '
            f'href="#{card_prefix}-{escape(vid)}" title="{escape(tip, quote=True)}">'
            f'{inner}<sup class="doc2-var-badge">{badge}</sup></a>'
        )
        cur = end
    if cur < len(text):
        out.append(_linkify_fn_markers(escape(text[cur:]), lang=lang))
    return ''.join(out)


def highlight_en_html(
    en_html: str,
    query_re: re.Pattern[str] | None,
    block_variants: list[tuple[int, dict]] | None = None,
    choices: dict[str, str] | None = None,
) -> str:
    from html import unescape
    if query_re is not None:
        tokens = re.split(r'(<[^>]+>)', en_html)
        out: list[str] = []
        for tok in tokens:
            if tok.startswith('<'):
                out.append(tok)
            elif tok:
                raw = unescape(tok)
                parts: list[str] = []
                last = 0
                for m in query_re.finditer(raw):
                    parts.append(escape(raw[last:m.start()]))
                    parts.append(f'<mark>{escape(m.group(0))}</mark>')
                    last = m.end()
                parts.append(escape(raw[last:]))
                out.append(''.join(parts))
        return ''.join(out)

    if not block_variants:
        return en_html

    cmap = choices or {}
    result = en_html
    for idx, item in block_variants:
        en_phrase = str(item.get('en', '')).strip()
        if not en_phrase:
            continue
        vid = str(item.get('id', ''))
        is_chosen = vid in cmap
        cls = 'doc2-en-variant-hl is-chosen' if is_chosen else 'doc2-en-variant-hl'
        badge = f'✓{idx}' if is_chosen else f'?{idx}'
        tip = f'Спорное место #{idx}: нажмите, чтобы посмотреть варианты перевода'
        tokens = re.split(r'(<[^>]+>)', result)
        replaced = False
        new_tokens: list[str] = []
        pat = re.compile(re.escape(en_phrase), re.IGNORECASE)
        for tok in tokens:
            if replaced or tok.startswith('<') or not tok:
                new_tokens.append(tok)
                continue
            raw = unescape(tok)
            m = pat.search(raw)
            if m:
                replaced = True
                before = escape(raw[:m.start()])
                hit = escape(raw[m.start():m.end()])
                after = escape(raw[m.end():])
                new_tokens.append(
                    f'{before}<a class="{cls}" href="#var-card-{escape(vid)}" '
                    f'title="{escape(tip, quote=True)}">{hit}<sup class="doc2-var-badge">{badge}</sup></a>{after}'
                )
            else:
                new_tokens.append(tok)
        result = ''.join(new_tokens)
    return result


def render_ru_block_html(
    blk: DocBlock,
    ru_text: str,
    query_re: re.Pattern[str] | None = None,
    block_variants: list[tuple[int, dict]] | None = None,
    choices: dict[str, str] | None = None,
) -> str:
    if blk.tag == 'hr':
        return '<hr class="doc-section-rule">'
    if not ru_text.strip():
        return (
            f'<div class="doc-untranslated-block" data-bid="{blk.block_id}">'
            f'<span class="small">Блок ожидает перевода…</span></div>'
        )
    if blk.tag == 'table' and blk.table_spec is not None:
        return render_table_from_spec(blk.table_spec, ru_text, lang='ru', query_re=query_re)
    if blk.tag in ('div', 'blockquote'):
        cls_attr = f' class="{escape(blk.css_class, quote=True)}"' if blk.css_class else ''
        paras = [
            f'<p>{highlight_with_variants(ln.strip(), query_re, block_variants=block_variants, choices=choices, lang="ru")}</p>'
            for ln in ru_text.splitlines()
            if ln.strip()
        ]
        return f'<{blk.tag}{cls_attr}>{"".join(paras)}</{blk.tag}>'

    cls_attr = f' class="{escape(blk.css_class, quote=True)}"' if blk.css_class else ''
    inner = '<br>'.join(
        highlight_with_variants(ln, query_re, block_variants=block_variants, choices=choices, lang='ru')
        for ln in ru_text.splitlines()
    )
    return f'<{blk.tag}{cls_attr}>{inner}</{blk.tag}>'
