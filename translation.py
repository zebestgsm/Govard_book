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


def render_translation(text, query=''):
    """Render the editable plain text without changing its source string."""
    out = []
    table_index = 0
    for chunk in re.split(r'(\n\n)', text):
        if chunk == '\n\n' or not chunk:
            out.append(chunk)
        elif '\t' in chunk:
            table_index += 1
            out.append(_table_html(chunk, query, table_index))
        elif re.match(r'^(?:[¹²³]\s|\[Сноска \d+, продолжение\])', chunk):
            out.append('<span class="book-footnote verified-footnote">' + highlight(chunk, query) + '</span>')
        elif len(chunk) < 120 and '\n' not in chunk and re.fullmatch(r'[A-ZА-ЯЁ0-9IVX .,—–-]+', chunk) and any(c.isalpha() for c in chunk):
            out.append('<h3 class="chapter-heading">' + highlight(chunk, query) + '</h3>')
        else:
            out.append('<span class="verified-paragraph">' + highlight(chunk, query) + '</span>')
    return ''.join(out)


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
        body = '<div class="translation-text book-text" lang="ru">' + render_translation(text, query) + '</div>'
        if not user and not english_verified:
            body += ('<p class="notice translation-source-note">Русский текст подготовлен, но английский источник этого разворота '
                     'ещё не полностью сверен со сканом. Возможные ошибки распознавания могли перейти в перевод.</p>')
    else:
        body = ('<p class="notice">Русский перевод этого разворота ещё не добавлен. '
                'Он будет появляться здесь по мере последовательной сверки и перевода книги. '
                'Вы можете добавить свой вариант в форме ниже.</p>')
    current = escape(text)
    expected = revision(number, saved)
    edit = (f'<details class="translation-edit"><summary class="button">Редактировать перевод</summary>'
            f'<form method="post" action="/translation/{number}">'
            f'<input type="hidden" name="expected" value="{expected}">'
            f'<label class="label" for="translation-text-{number}">Текст перевода</label>'
            f'<textarea id="translation-text-{number}" class="input translation-textarea" name="text" rows="12">{current}</textarea>'
            f'<p class="small">Пустое поле возвращает подготовленный перевод; прежние варианты остаются в истории. '
            f'В таблицах разделяйте ячейки табуляцией, строки — переносом строки.</p>'
            f'<button class="button primary" type="submit">Сохранить перевод</button>'
            f'</form></details>')
    coverage = (f'Перевод сделан заново для {len(BASE_TRANSLATIONS)} разворотов из {TOTAL_SPREADS}. '
                'Прежний перевод из репозитория не используется: на остальных разворотах '
                'показано «перевод готовится».')
    return (f'<section class="panel translation-panel" id="translation"><div class="panel-header">'
            f'<span class="panel-title">Русский перевод</span><span class="panel-subtitle">{escape(status)}</span></div>'
            f'{body}{context_notes_html(number)}<div class="translation-tools">{edit}'
            f'<a class="button" href="/translation-history/{number}">История перевода</a></div>'
            f'<p class="small translation-coverage">{coverage}</p></section>')
