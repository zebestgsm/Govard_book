"""Russian translation layer shown below the English reader text.

Base translations are versioned in ru_translations_*.py. Editorial context
notes live separately in ru_context.py and are never merged into the editable
translation string. User overrides and their history live in
translation_edits.json; the English text is never read from or written to that
file. All writes replace the JSON file atomically.
"""
from datetime import datetime, timezone
from hashlib import sha256
from html import escape
import json
import os
from pathlib import Path
import re
from tempfile import NamedTemporaryFile

import ru_context

ROOT = Path(__file__).resolve().parent
EDITS_FILE = ROOT / 'translation_edits.json'
MAX_TRANSLATION_CHARS = 50000

# Единственный источник перевода — новый слой ru_translations_v2.py.
# Прежние слои (ru_translations_front/core/core2/tables/tables2/007_009 и
# машинный ru_translations_opus) забракованы заказчиком: они не используются
# ни для показа, ни как образец, ни как основа. Файлы остались в репозитории
# только как архив и на работу читалки не влияют.
try:
    from ru_translations_v2 import TRANSLATIONS as V2
except ImportError:  # the new layer starts empty
    V2 = {}
BASE_TRANSLATIONS = dict(V2)
MANUAL_SPREADS = set(V2)
WORKING_SPREADS = set()
TOTAL_SPREADS = 165


def load_edits():
    if not EDITS_FILE.exists():
        return {'version': 1, 'spreads': {}}
    data = json.loads(EDITS_FILE.read_text(encoding='utf-8'))
    if (not isinstance(data, dict) or data.get('version') != 1
            or not isinstance(data.get('spreads'), dict)):
        raise ValueError('Неверный формат translation_edits.json')
    for number, entry in data['spreads'].items():
        if (not number.isdigit() or not isinstance(entry, dict)
                or not isinstance(entry.get('history', []), list)
                or ('text' in entry and not isinstance(entry['text'], str))):
            raise ValueError('Неверная запись в translation_edits.json')
        for event in entry.get('history', []):
            if (not isinstance(event, dict)
                    or not isinstance(event.get('before', ''), str)
                    or not isinstance(event.get('after', ''), str)):
                raise ValueError('Неверная история в translation_edits.json')
    return data


def save_edits(data):
    """Write beside the destination, then atomically replace it."""
    name = None
    try:
        with NamedTemporaryFile(mode='w', encoding='utf-8', dir=EDITS_FILE.parent,
                                prefix='.translation-', suffix='.tmp', delete=False) as temp:
            name = temp.name
            json.dump(data, temp, ensure_ascii=False, indent=2)
            temp.write('\n')
            temp.flush()
            os.fsync(temp.fileno())
        os.replace(name, EDITS_FILE)
    finally:
        if name and os.path.exists(name):
            os.unlink(name)


def stamp():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def current_text(number, edits=None):
    saved = edits if edits is not None else load_edits()
    entry = saved['spreads'].get(str(number), {})
    text = entry.get('text')
    if isinstance(text, str) and text.strip():
        return text
    return BASE_TRANSLATIONS.get(number, '')


def translation_state(number, edits=None):
    saved = edits if edits is not None else load_edits()
    entry = saved['spreads'].get(str(number), {})
    text = current_text(number, saved)
    user = isinstance(entry.get('text'), str) and bool(entry['text'].strip())
    if user:
        return text, 'ваш перевод', True
    if text:
        return text, 'новый перевод · ждёт проверки', False
    return '', 'перевод готовится', False


def revision(number, edits=None):
    """Optimistic-concurrency token for the text shown in an open form."""
    saved = edits if edits is not None else load_edits()
    entry = saved['spreads'].get(str(number), {})
    kind = 'override' if entry.get('text', '').strip() else 'base'
    return sha256((kind + '\0' + current_text(number, saved)).encode('utf-8')).hexdigest()


def record_change(data, number, text, kind='edit'):
    """Append history without discarding earlier versions.

    An empty submission removes only the override, never the authored base.
    Restoring the base text likewise leaves the override absent.
    """
    before = current_text(number, data)
    if text == before:
        return False
    entry = data['spreads'].setdefault(str(number), {})
    base = BASE_TRANSLATIONS.get(number, '')
    if text and text != base:
        entry['text'] = text
    else:
        entry.pop('text', None)
    entry.setdefault('history', []).append({
        'time': stamp(), 'before': before, 'after': text, 'kind': kind,
    })
    return True


def highlight(text, query):
    if not query:
        return escape(text)
    parts = re.split('(' + re.escape(query) + ')', text, flags=re.IGNORECASE)
    return ''.join('<mark>' + escape(p) + '</mark>' if i % 2 else escape(p)
                   for i, p in enumerate(parts))


def _table_html(chunk, query, index):
    lines = chunk.splitlines()
    widths = [len(line.split('\t')) for line in lines]
    columns = max(widths)
    first_cells = [c.strip().lower() for c in lines[0].split('\t')[1:]]
    is_fee = columns == 4 and set(first_cells) <= {'£', 's.', 'd.', 'ф.', 'ш.', 'п.', 'фунт.', 'шил.', 'пенс.'}
    statistical = columns >= 4 and not is_fee
    # The statistical translation has a year row followed by category names.
    header_rows = 2 if columns >= 8 and re.search(r'\b1779\b', lines[0]) else (0 if lines[0].startswith(('From foregoing', 'С предыдущ')) else 1)
    css = 'statistical-table' if statistical else 'fee-table'
    rows = []
    for i, line in enumerate(lines):
        cells = line.split('\t')
        header = i < header_rows
        role = 'columnheader' if header else 'cell'
        first_label = cells[0].strip().lower() if cells else ''
        is_total = (not header and bool(first_label)
                    and (first_label in ('итого', 'всего', 'общий итог', 'великий итог', 'total', 'great total', 'grand total')
                         or first_label.startswith(('итого ', 'всего ', 'общий итог', 'total '))
                         or first_label.endswith((' итого', ' total'))))
        row_class = 'restored-row' + (' table-group-header' if header else '') + (' total-row' if is_total else '')
        rows.append(f'<span class="{row_class}" role="row" style="--numeric-cols:{columns - 1}">')
        for j in range(columns):
            cell = cells[j] if j < len(cells) else ''
            cell_class = 'restored-cell'
            if columns >= 8 and j in (1, 5):
                cell_class += ' group-start'
            rows.append(f'<span class="{cell_class}" role="{role}">{highlight(cell, query)}</span>')
        rows.append('</span>')
    label = f'Таблица в переводе, часть {index}'
    return (f'<span class="restored-table translation-table {css}" role="table" '
            f'aria-label="{label}">' + ''.join(rows) + '</span>')


def _highlight_spread_chunk(text, query, spread_variants=None, var_choices=None):
    if query or not spread_variants:
        return highlight(text, query)
    import book_document
    spans = []
    cmap = var_choices or {}
    for idx, item in spread_variants:
        phrase, is_chosen = book_document.resolve_variant_in_text(item, text, cmap)
        if not phrase:
            continue
        pos = text.find(phrase)
        if pos < 0:
            continue
        end = pos + len(phrase)
        if any(not (end <= s or pos >= e) for s, e, *_ in spans):
            continue
        spans.append((pos, end, idx, item, phrase, is_chosen))
    if not spans:
        return highlight(text, query)
    spans.sort(key=lambda t: t[0])
    out = []
    cur = 0
    for start, end, idx, item, phrase, is_chosen in spans:
        if start > cur:
            out.append(escape(text[cur:start]))
        vid = str(item.get('id', ''))
        en_src = str(item.get('en', ''))
        opts_preview = ' / '.join(str(o) for o in item.get('options', [])[:4])
        tip = f'Спорное место #{idx} (ориг.: {en_src}). Варианты: {opts_preview}'
        cls = 'doc2-variant-hl is-chosen' if is_chosen else 'doc2-variant-hl'
        badge = f'✓{idx}' if is_chosen else f'?{idx}'
        out.append(
            f'<a class="{cls}" id="spread-var-{escape(vid)}" '
            f'href="#spread-var-card-{escape(vid)}" title="{escape(tip, quote=True)}">'
            f'{escape(phrase)}<sup class="doc2-var-badge">{badge}</sup></a>'
        )
        cur = end
    if cur < len(text):
        out.append(escape(text[cur:]))
    return ''.join(out)


def presentation_text(text, spread_number):
    """Repair the known old ordering on spread 15 without touching saved edits.

    Move only the recognizable introduction and tabular chunk immediately
    after note 2. Unknown/custom layouts are left completely unchanged.
    """
    if spread_number != 15:
        return text
    chunks = text.split('\n\n')
    intros = [i for i, chunk in enumerate(chunks)
              if chunk.startswith('Клерк мирового суда в одном из графств требует')]
    notes = [i for i, chunk in enumerate(chunks) if chunk.startswith('² См. таблицу поборов клерков выездных сессий')]
    if len(intros) != 1 or len(notes) != 1:
        return text
    i, note = intros[0], notes[0]
    if i + 1 >= len(chunks) or i >= note or not chunks[i + 1].startswith('Побор\t'):
        return text
    moved = chunks[i:i + 2]
    del chunks[i:i + 2]
    note -= 2
    chunks[note + 1:note + 1] = moved
    return '\n\n'.join(chunks)


def render_translation(text, query='', spread_number=None):
    """Render the editable plain text without changing its source string."""
    spread_variants = None
    var_choices = None
    if spread_number is not None and not query:
        try:
            import book_document
            spread_variants = book_document.variants_for_spread(int(spread_number))
            var_choices = book_document.load_variant_choices() if spread_variants else None
        except Exception:
            spread_variants = None
    text = presentation_text(text, spread_number)
    out = []
    table_index = 0
    fee_note_open = False
    fee_note_chunks = re.search(
        r'(?:^|\n\n)² См\. таблицу поборов клерков выездных сессий[^\n]*\n\n'
        r'Клерк мирового суда в одном из графств требует[^\n]*\n\nПобор\t', text)
    for chunk in re.split(r'(\n\n)', text):
        if fee_note_open and re.match(r'^[¹³⁴⁵⁶⁷⁸⁹]\s', chunk):
            out.append('</span>')
            fee_note_open = False
        if spread_number == 15 and fee_note_chunks and chunk.startswith('² См. таблицу поборов клерков выездных сессий'):
            out.append('<span class="book-footnote verified-footnote fee-note-group">')
            fee_note_open = True
        if chunk == '\n\n' or not chunk:
            out.append(chunk)
        elif '\t' in chunk:
            table_index += 1
            out.append(_table_html(chunk, query, table_index))
        elif re.match(r'^(?:[¹²³⁴⁵⁶⁷⁸⁹]\s|\[Сноска \d+, продолжение\])', chunk):
            out.append('<span class="book-footnote verified-footnote">' + _highlight_spread_chunk(chunk, query, spread_variants, var_choices) + '</span>')
        elif len(chunk) < 120 and '\n' not in chunk and re.fullmatch(r'[A-ZА-ЯЁ0-9IVX .,—–-]+', chunk) and any(c.isalpha() for c in chunk):
            out.append('<h3 class="chapter-heading">' + highlight(chunk, query) + '</h3>')
        else:
            out.append('<span class="verified-paragraph">' + _highlight_spread_chunk(chunk, query, spread_variants, var_choices) + '</span>')
    if fee_note_open:
        out.append('</span>')
    return ''.join(out)


def spread_variants_html(number, current_txt):
    """Interactive selector of translation variants for disputed moments on a spread."""
    if not current_txt:
        return ''
    try:
        import book_document
        svars = book_document.variants_for_spread(int(number))
        if not svars:
            return ''
        choices = book_document.load_variant_choices()
    except Exception:
        return ''

    cards = []
    pending_cnt = 0
    for idx, item in svars:
        matched, is_chosen = book_document.resolve_variant_in_text(item, current_txt, choices)
        if not matched:
            continue
        if not is_chosen:
            pending_cnt += 1
        vid = str(item.get('id', ''))
        en_src = str(item.get('en', ''))
        note = str(item.get('note', ''))
        opts = [str(o).strip() for o in item.get('options', []) if str(o).strip()]
        badge_cls = ' is-chosen' if is_chosen else ''
        badge_lbl = f'✓{idx} Выбрано' if is_chosen else f'?{idx} На выбор'
        btns = []
        for o_i, opt in enumerate(opts, 1):
            active = (opt == matched)
            act_cls = ' is-active' if active else ''
            btns.append(
                f'<button type="submit" name="chosen_text" value="{escape(opt, quote=True)}" '
                f'class="doc2-var-opt-btn{act_cls}">'
                f'<span class="doc2-var-opt-num">{o_i}.</span> {escape(opt)}'
                f'{" ✓" if (active and is_chosen) else (" (в тексте)" if active else "")}</button>'
            )
        reset_btn = (
            '<button type="submit" name="action" value="unresolve" class="button" style="font-size:12px;padding:4px 9px">Сбросить выбор</button>'
            if is_chosen else ''
        )
        cards.append(
            f'<div class="doc2-var-card{badge_cls}" id="spread-var-card-{escape(vid)}">'
            f'<div class="doc2-var-head">'
            f'<a class="doc2-var-jump" href="#spread-var-{escape(vid)}">{escape(badge_lbl)}</a> '
            f'<span class="doc2-var-en">Оригинал: <b lang="en">“{escape(en_src)}”</b></span>'
            f'</div>'
            f'{f"""<p class="doc2-var-note">{escape(note)}</p>""" if note else ""}'
            f'<form method="post" action="/spread-variant/{number}" class="doc2-var-form">'
            f'<input type="hidden" name="variant_id" value="{escape(vid, quote=True)}">'
            f'<div class="doc2-var-opts">{"".join(btns)}</div>'
            f'<div class="doc2-var-custom">'
            f'<input class="input" type="text" name="custom_text" placeholder="Или введите свой вариант…" style="max-width:280px;font-size:13px;padding:4px 8px">'
            f'<button class="button" type="submit" name="action" value="custom" style="font-size:12px;padding:4px 10px">Применить свой</button>'
            f'{reset_btn}'
            f'</div></form></div>'
        )
    if not cards:
        return ''
    sub = f'ожидают выбора: {pending_cnt}' if pending_cnt else 'все варианты проверены ✓'
    return (
        f'<details class="doc2-variants-panel" open>'
        f'<summary class="doc2-variants-summary">Спорные моменты в переводе · {len(cards)} ({sub})</summary>'
        f'<p class="small" style="margin:6px 0 10px">Спорные места подсвечены прямо в тексте выше '
        f'(значки <b>?1</b>, <b>?2</b>…). Нажмите на любой готовый вариант или введите свой — текст разворота сразу обновится.</p>'
        f'<div class="doc2-var-list">{"".join(cards)}</div>'
        f'</details>'
    )


def context_notes_html(number):
    """Editorial glosses, kept outside the editable translation string."""
    notes = ru_context.notes_for(number)
    if not notes:
        return ''
    items = ''.join('<li><strong>' + escape(title) + '.</strong> ' + escape(text) + '</li>'
                    for title, text in notes)
    return ('<details class="context-notes"><summary>Пояснения к переводу · '
            f'{len(notes)}</summary><p class="small">Редакционные пояснения к терминам и контексту; '
            'это не часть текста Говарда и не часть редактируемого перевода.</p>'
            f'<ul>{items}</ul></details>')


def panel(number, query='', english_verified=False, edits=None):
    saved = edits if edits is not None else load_edits()
    text, status, user = translation_state(number, saved)
    if text and not user and not english_verified:
        status = 'перевод по черновому английскому тексту'
    if text:
        index_class = ' translation-index' if 156 <= number <= 165 else ''
        body = '<div class="translation-text book-text' + index_class + '" lang="ru">' + render_translation(text, query, spread_number=number) + '</div>'
        if not user and not english_verified:
            body += ('<p class="notice translation-source-note">Русский текст подготовлен, но английский источник этого разворота '
                     'ещё не полностью сверен со сканом. Возможные ошибки распознавания могли перейти в перевод.</p>')
    else:
        body = ('<p class="notice">Русский перевод этого разворота ещё не добавлен. '
                'Он будет появляться здесь по мере последовательной сверки и перевода книги. '
                'Вы можете добавить свой вариант в форме ниже.</p>')
    displayed_text = presentation_text(text, number)
    current = escape(displayed_text)
    expected = revision(number, saved)
    edit = (f'<details class="translation-edit"><summary class="button">Редактировать перевод</summary>'
            f'<form method="post" action="/translation/{number}">'
            f'<input type="hidden" name="expected" value="{expected}">'
            f'<label class="label" for="translation-text-{number}">Текст перевода</label>'
            f'<textarea id="translation-text-{number}" class="input translation-textarea" name="text" rows="12">{current}</textarea>'
            + ('<p class="small">Таблица показана после примечания 2; при сохранении новый порядок запишется в эту отдельную версию, прежняя сохранится в истории.</p>' if displayed_text != text else '')
            + f'<p class="small">Пустое поле возвращает подготовленный перевод; прежние варианты остаются в истории. '
            f'В таблицах разделяйте ячейки табуляцией, строки — переносом строки.</p>'
            f'<button class="button primary" type="submit">Сохранить перевод</button>'
            f'</form></details>')
    if len(BASE_TRANSLATIONS) == TOTAL_SPREADS and all(BASE_TRANSLATIONS.values()):
        coverage = (f'Новый базовый перевод подготовлен для всех {TOTAL_SPREADS} разворотов; '
                    'он предназначен для ручной вычитки. Прежний перевод из репозитория не используется.')
    else:
        coverage = (f'Перевод сделан заново для {len(BASE_TRANSLATIONS)} разворотов из {TOTAL_SPREADS}. '
                    'Прежний перевод из репозитория не используется: на остальных разворотах '
                    'показано «перевод готовится».')
    return (f'<section class="panel translation-panel" id="translation"><div class="panel-header">'
            f'<span class="panel-title">Русский перевод</span><span class="panel-subtitle">{escape(status)}</span></div>'
            f'{body}{spread_variants_html(number, text)}{context_notes_html(number)}<div class="translation-tools">{edit}'
            f'<a class="button" href="/translation-history/{number}">История перевода</a></div>'
            f'<p class="small translation-coverage">{coverage}</p></section>')
