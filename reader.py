#!/usr/bin/env python3
"""Local, server-rendered reader for the OCR book. Run: python3 reader.py."""
from html import escape
from hashlib import sha256
from contextvars import ContextVar
from email.parser import BytesParser
from email.policy import default as email_policy
from tempfile import NamedTemporaryFile
import math
from threading import RLock
import json
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit
import os
import re
from functools import lru_cache
import inline_editor
import omission_detection
import reference_sources
import translation
import restored_tables_145
from verified_index import INDEX_LINES
import sync_reader

SYNC = None

try:
    import pymupdf
except ImportError as exc:
    raise SystemExit("Install dependencies first: python -m pip install -r requirements.txt") from exc

ROOT = Path(__file__).resolve().parent
BOOK = ROOT / 'John_Howard_The_State_of_the_Prisons_English.txt'
parts = re.split(r'\n={60}\nSOURCE: (govard\d+\.pdf)\n={60}\n', BOOK.read_text(encoding='utf-8'))
PAGES = [(parts[i], parts[i + 1].strip()) for i in range(1, len(parts), 2)]
if not PAGES:
    raise RuntimeError('No scanned spreads found in the OCR text')

# Only the rotated scan has been visually checked as a physical scan issue.
# Other marks indicate an OCR/layout risk, not a claim of image quality.
SCAN_ISSUES = {14: 'Исходный скан в PDF повёрнут; в читалке изображение развёрнуто.'}
OCR_ISSUES = {
    4: 'Низкая уверенность повторного OCR на правой странице (73/100).',
    18: 'Низкая уверенность повторного OCR на левой странице (72/100).',
    93: 'Низкая уверенность повторного OCR на правой странице (79/100).',
    110: 'Низкая уверенность повторного OCR на правой странице (78/100).',
    126: 'Низкая уверенность повторного OCR на правой странице (79/100).',
    144: 'Низкая уверенность повторного OCR на правой странице (78/100).',
    145: 'Сложная таблица: повторный OCR правой страницы 57/100.',
    146: 'Сложная таблица: повторный OCR 65/100 и 48/100.',
    147: 'Сложная таблица: повторный OCR 63/100 на обеих страницах.',
    148: 'Сложная таблица: повторный OCR правой страницы 68/100.',
    149: 'Сложная таблица: повторный OCR 64/100 и 62/100.',
    150: 'Сложная таблица: повторный OCR правой страницы 68/100.',
    153: 'Разворот пересечён границей OCR: исходное автоматическое распознавание перепутало две страницы. Базовый текст сверен со сканом; сохранённые правки имеют приоритет.',
    164: 'Содержание: повторный OCR правой страницы 66/100.',
    165: 'Страница смещена относительно середины скана; автоматическое разделение текста ненадёжно.',
}

# Manual scan proofreading is distinct from automated whole-book collation.
# Restored fragments/tables alone do not certify an entire spread.
VERIFIED_SPREADS = {1, 2, 3, 4, 5, 6, 7, 8, 9, 10, 11, 12, 13, 14, 15, 16, 17, 18, 19, 20, 21, 22, 23, 24, 25, 26, 27, 28, 29, 30, 31, 32, 33, 34, 35, 36, 37, 38, 39, 40, 41, 42, 43, 44, 45, 46, 47, 48, 49, 50, 51, 52, 53, 54, 55, 56, 57, 58, 59, 60, 61, 62, 63, 64, 65, 66, 67, 68, 69, 70, 71, 72, 73, 74, 75, 76, 77, 78, 79, 80, 81, 82, 83, 84, 85, 86, 87, 88, 89, 90, 91, 92, 93, 94, 95, 96, 97, 98, 99, 100, 101, 102, 103, 104, 105, 106,
                    107, 108, 109, 110, 111, 112, 113, 114, 115, 116, 117, 118, 119, 120, 121, 122, 123, 124, 125, 126, 127, 128, 129, 130, 131, 132, 133, 134, 135, 136, 137, 138, 139, 140, 141, 142, 143, 144, 145, 146, 147, 148, 149, 150, 151, 152, 153, 154, 155, 156, 157, 158, 159, 160, 161, 162, 163, 164, 165}
for _number in range(1, len(PAGES) + 1):
    if _number in VERIFIED_SPREADS:
        OCR_ISSUES.pop(_number, None)
    else:
        OCR_ISSUES.setdefault(_number, 'Текст и оформление требуют сверки с оригинальным сканом; пока используется OCR.')

QUALITY_FILE = ROOT / 'scan_quality.json'
SCAN_OVERRIDES = ROOT / 'scan_overrides'
MAX_SCAN_BYTES = 20 * 1024 * 1024
_SCAN_LOCK = RLock()

TRANSLATION_STATUS_FILE = ROOT / 'translation_status.json'
_TRANSLATION_STATUS_LOCK = RLock()
STATUS_CHOICES = {'accepted': 'Принято', 'needs_work': 'Доработать', 'redo': 'Переделать'}
STATUS_COLORS = {'accepted': '#d4edda', 'needs_work': '#fff3cd', 'redo': '#f8d7da'}

def load_translation_status():
    if not TRANSLATION_STATUS_FILE.exists():
        return {}
    try:
        data = json.loads(TRANSLATION_STATUS_FILE.read_text(encoding='utf-8'))
        if not isinstance(data, dict):
            return {}
        # фильтруем только допустимые значения
        return {k: v for k, v in data.items() if k.isdigit() and v in STATUS_CHOICES}
    except Exception:
        return {}

def save_translation_status(data):
    with _TRANSLATION_STATUS_LOCK:
        atomic_write(TRANSLATION_STATUS_FILE, (json.dumps(data, ensure_ascii=False, indent=2, sort_keys=True) + '\n').encode('utf-8'))

def get_translation_status(number):
    return load_translation_status().get(str(number), '')

def set_translation_status(number, status):
    if status not in STATUS_CHOICES and status != '':
        raise ValueError('Неизвестный статус')
    with _TRANSLATION_STATUS_LOCK:
        data = load_translation_status()
        if status:
            data[str(number)] = status
        else:
            data.pop(str(number), None)
        save_translation_status(data)

@lru_cache(maxsize=1)
def dismissed_issues():
    """Separate scan and OCR decisions; migrate old combined decisions lazily."""
    if not QUALITY_FILE.exists():
        return {'scan': frozenset(), 'ocr': frozenset()}
    data = json.loads(QUALITY_FILE.read_text(encoding='utf-8'))
    if not isinstance(data, dict):
        raise ValueError('Некорректный файл пометок сканов.')
    legacy = data.get('dismissed', [])
    scan = data.get('dismissed_scan', legacy)
    ocr = data.get('dismissed_ocr', legacy)
    if not all(isinstance(x, list) for x in (legacy, scan, ocr)):
        raise ValueError('Некорректный файл пометок сканов.')
    def numbers(values):
        return frozenset(n for n in values if isinstance(n, int) and not isinstance(n, bool))
    return {'scan': numbers(scan), 'ocr': numbers(ocr)}

def set_issue_dismissed(number, dismissed, kind):
    if kind not in ('scan', 'ocr'):
        raise ValueError('Неизвестный тип пометки.')
    with _SCAN_LOCK:
        current = dismissed_issues()
        marks = {key: set(current[key]) for key in ('scan', 'ocr')}
        if dismissed:
            marks[kind].add(number)
        else:
            marks[kind].discard(number)
        data = json.loads(QUALITY_FILE.read_text(encoding='utf-8')) if QUALITY_FILE.exists() else {}
        data['dismissed_scan'] = sorted(marks['scan'])
        data['dismissed_ocr'] = sorted(marks['ocr'])
        atomic_write(QUALITY_FILE, (json.dumps(data, ensure_ascii=False, indent=2) + '\n').encode('utf-8'))
        dismissed_issues.cache_clear()

def atomic_write(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    name = None
    try:
        with NamedTemporaryFile(dir=path.parent, prefix='.scan-', delete=False) as temp:
            name = temp.name
            temp.write(data)
            temp.flush()
            os.fsync(temp.fileno())
        os.replace(name, path)
    finally:
        if name and os.path.exists(name):
            os.unlink(name)

def replacement_path(number):
    return SCAN_OVERRIDES / f'{number:03}.bin'

def scan_kind(data):
    if data.startswith(b'%PDF-'):
        return 'pdf'
    if data.startswith(b'\x89PNG\r\n\x1a\n'):
        return 'png'
    if data.startswith(b'\xff\xd8\xff'):
        return 'jpeg'
    raise ValueError('Поддерживаются только JPG, PNG и одностраничный PDF.')

def render_replacement(data, detail=False):
    kind = scan_kind(data)
    with pymupdf.open(stream=data, filetype=kind) as doc:
        if doc.needs_pass or doc.page_count != 1:
            raise ValueError('Нужен PDF без пароля с одним разворотом на одной странице.')
        page = doc[0]
        width, height = page.rect.width, page.rect.height
        if not all(math.isfinite(v) and 0 < v <= 20000 for v in (width, height)) or width * height > 60_000_000:
            raise ValueError('Слишком большие размеры изображения.')
        scale = min(3.5 if detail else 1.8, math.sqrt(20_000_000 / (width * height)))
        pix = page.get_pixmap(matrix=pymupdf.Matrix(scale, scale), alpha=False)
        return pix.tobytes('jpg', jpg_quality=85)

def scan_url(number):
    path = replacement_path(number)
    try:
        version = str(path.stat().st_mtime_ns)
    except FileNotFoundError:
        version = 'original-v2'
    return f'/scan/{number}.jpg?v={version}'

def scan_dropdown_label(number):
    """Mark only an actually observed defect in the currently shown scan."""
    if (number not in SCAN_ISSUES or number in dismissed_issues()['scan']
            or replacement_path(number).exists()):
        return ''
    return '⚠ скан повёрнут'

def quality_label(number):
    labels = []
    scan_label = scan_dropdown_label(number)
    if scan_label:
        labels.append(scan_label)
    if number in OCR_ISSUES and number not in dismissed_issues()['ocr']:
        labels.append('☑ OCR')
    return ' · '.join(labels)

def quality_description(number):
    notes = []
    if scan_dropdown_label(number):
        notes.append(SCAN_ISSUES[number])
    if number in OCR_ISSUES and number not in dismissed_issues()['ocr']:
        notes.append(OCR_ISSUES[number])
    return ' '.join(notes)


# Pilot suggestions are generated by comparing independent OCR to the current
# source text. They are proposals only, never applied without confirmation.
OCR_REVIEW_FILE = ROOT / 'ocr_review' / 'suggestions.json'
def review_suggestions(number):
    if not OCR_REVIEW_FILE.exists():
        return []
    return json.loads(OCR_REVIEW_FILE.read_text(encoding='utf-8')).get(str(number), [])

OCR_FLAGS_FILE = ROOT / 'ocr_review' / 'annotations.json'
def review_flags(number):
    if not OCR_FLAGS_FILE.exists():
        return None
    return json.loads(OCR_FLAGS_FILE.read_text(encoding='utf-8')).get(str(number))

def has_review(number):
    return bool(review_suggestions(number)) or review_flags(number) is not None


# User corrections are kept separately from the scan and the original OCR.
CORRECTIONS_FILE = ROOT / 'corrections.json'
_CORRECTIONS_LOCK = RLock()
_current_corrections = ContextVar('current_corrections', default=())
_replacement_probe = ContextVar('replacement_probe', default=None)

def load_corrections():
    if not CORRECTIONS_FILE.exists():
        return {}
    try:
        data = json.loads(CORRECTIONS_FILE.read_text(encoding='utf-8'))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError('Не удалось прочитать corrections.json; исправьте файл или восстановите его из копии.') from exc
    if not isinstance(data, dict):
        raise RuntimeError('Некорректный формат corrections.json')
    return data

def store_corrections(data):
    temp = CORRECTIONS_FILE.with_suffix('.json.tmp')
    temp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    os.replace(temp, CORRECTIONS_FILE)

def corrected(text):
    for rule in _current_corrections.get():
        if isinstance(rule, dict) and isinstance(rule.get('old'), str) and rule['old'] and isinstance(rule.get('new'), str):
            text = text.replace(rule['old'], rule['new'])
    return text


STYLE = '''
:root{color-scheme:light;--ink:#292923;--muted:#76766c;--line:#deddd5;--green:#52664f;--paper:#fffefa}
*{box-sizing:border-box}body{margin:0;background:#f2f1eb;color:var(--ink);font-family:Arial,sans-serif}a{color:inherit;text-decoration:none}a:hover{color:var(--green)}
.header{height:68px;background:#fffefa;border-bottom:1px solid var(--line);display:flex;align-items:center;justify-content:space-between;padding:0 32px;gap:20px}.logo{font-family:Georgia,serif;font-size:21px;letter-spacing:-.04em}.logo i{font-size:16px;color:var(--green);margin-right:9px}.header-note{font-size:12px;color:var(--muted);letter-spacing:.06em}
.layout{max-width:1800px;margin:auto;display:grid;grid-template-columns:225px minmax(0,1fr);min-height:calc(100vh - 68px)}.sidebar{padding:36px 22px;background:#f9f8f3;border-right:1px solid var(--line)}.eyebrow{font-size:10px;letter-spacing:.14em;text-transform:uppercase;color:var(--green);font-weight:700}.sidebar h1{font:25px/1.2 Georgia,serif;margin:13px 0 7px}.author{color:var(--muted);font-size:13px}.divider{border:0;border-top:1px solid var(--line);margin:27px 0}.label{display:block;font-size:10px;letter-spacing:.13em;text-transform:uppercase;color:#737368;font-weight:700;margin-bottom:10px}.input,select{width:100%;border:1px solid #d6d5cc;border-radius:5px;background:white;color:var(--ink);font-size:13px;padding:11px}.button{display:inline-flex;justify-content:center;align-items:center;border:1px solid #d6d5cc;border-radius:5px;padding:10px 13px;font:600 12px Arial,sans-serif;background:white;color:#3b3b35;cursor:pointer}.button:hover{border-color:#82927c;color:var(--green)}.button.primary{background:var(--green);border-color:var(--green);color:white}.sidebar button{width:100%;margin-top:8px}.small{font-size:12px;line-height:1.6;color:var(--muted)}.sidebar-links a{display:block;font-size:13px;padding:8px 0;color:#51564d}.sidebar-links a.current{font-weight:bold;color:var(--green)}
.content{padding:32px clamp(20px,3vw,48px) 48px;min-width:0}.heading-row{display:flex;justify-content:space-between;align-items:end;gap:16px;margin-bottom:22px}.heading-row h2{font:normal 30px Georgia,serif;margin:7px 0}.heading-row p{margin:0;color:var(--muted);font-size:13px}.top-actions{display:flex;gap:8px;flex-wrap:wrap}.nav{display:flex;justify-content:space-between;align-items:center;gap:12px;background:#fffefa;border:1px solid var(--line);border-radius:8px;padding:10px 12px;margin-bottom:16px}.nav-group{display:flex;gap:8px;align-items:center}.nav .muted{font-size:12px;color:var(--muted)}.disabled{opacity:.4;pointer-events:none}.reader{display:grid;grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:16px;align-items:start}.panel{background:var(--paper);border:1px solid var(--line);border-radius:8px;overflow:hidden;min-width:0}.panel-header{min-height:54px;padding:15px 20px;display:flex;justify-content:space-between;align-items:center;gap:10px;border-bottom:1px solid var(--line)}.panel-title{font-size:12px;font-weight:700}.panel-subtitle{font-size:11px;color:var(--muted)}.book-text{font:18px/1.85 Georgia,serif;padding:30px clamp(22px,3.1vw,52px);overflow-wrap:anywhere}.book-text p{margin:0 0 1.2em}.scan-frame{display:block;width:100%;height:auto;background:#eeede8}.scan-wrap{background:#eeede8;overflow:auto}.scan-wrap a{display:block}.scan-wrap img{width:100%;height:auto;display:block}.scan-fallback{padding:0 20px 15px;font-size:12px;color:var(--muted)}.notice{font-size:12px;color:var(--muted);line-height:1.6;margin:15px 0}.page-separator{border:0;border-top:1px solid #cdc9bd;margin:2.3em 0 1.4em}.page-number{font:600 11px Arial,sans-serif;letter-spacing:.12em;text-transform:uppercase;color:var(--green);margin:0 0 1.4em}.table-wrap{overflow-x:auto;margin:1.5em 0}.book-table{border-collapse:collapse;width:100%;font:15px/1.5 Georgia,serif}.book-table caption{text-align:left;font-weight:bold;margin:0 0 .8em}.book-table th,.book-table td{border-bottom:1px solid #deddd5;padding:8px 6px;text-align:left}.book-table th:last-child,.book-table td:last-child{text-align:right;white-space:nowrap}.ocr-table{white-space:pre-wrap;font:14px/1.6 monospace;overflow-wrap:anywhere;background:#f6f5ef;padding:12px}.table-warning{font:12px/1.5 Arial,sans-serif;color:var(--muted)}
.results{max-width:920px}.results h2{font:normal 31px Georgia,serif}.result{display:block;background:var(--paper);border:1px solid var(--line);border-radius:8px;padding:20px 24px;margin-bottom:10px}.result:hover{border-color:#8a9985}.result strong{font-size:13px;color:var(--green)}.result p{font:16px/1.6 Georgia,serif;margin:8px 0 0;color:#4f5049}mark{background:#f4dfaa;color:inherit}.empty{padding:30px;background:white;border:1px solid var(--line);border-radius:8px}
@media(max-width:950px){.reader{grid-template-columns:1fr}.layout{grid-template-columns:190px minmax(0,1fr)}}@media(max-width:650px){.header{padding:0 18px;height:58px}.header-note{display:none}.layout{display:block}.sidebar{padding:20px;border-right:0;border-bottom:1px solid var(--line)}.sidebar h1{font-size:21px}.sidebar .divider{margin:15px 0}.sidebar-links{display:flex;gap:16px}.content{padding:22px 14px}.heading-row{align-items:start;flex-direction:column}.heading-row h2{font-size:27px}.book-text{padding:24px;font-size:17px}.nav{flex-wrap:wrap}}
/* The text is presented as an open book; the facsimile follows below. */
.reader{display:block}.reader>.panel{margin-bottom:22px}.book-text{padding:0;font:18px/1.78 Georgia,serif}.book-spread{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));background:#faf8f1}.book-page{background:#fffefa;padding:34px clamp(24px,3.1vw,52px) 42px;min-height:560px;box-shadow:inset -14px 0 18px -22px #777}.book-page:nth-child(2){box-shadow:inset 14px 0 18px -22px #777}.book-page.blank{background:#f8f6ef;min-height:300px}.running-head{display:flex;gap:12px;justify-content:space-between;align-items:baseline;border-bottom:1px solid #e7e3d9;padding-bottom:14px;margin-bottom:32px;color:#6b6a5e;font:600 10px/1.5 Arial,sans-serif;letter-spacing:.13em;text-transform:uppercase}.running-title{overflow-wrap:anywhere}.running-page{white-space:nowrap;color:#546550}.chapter-heading{font:normal 19px/1.35 Georgia,serif;text-align:center;letter-spacing:.05em;margin:1.5em 0 1.1em}.book-page p{margin:0}.scan-panel{margin-top:24px}.scan-wrap{max-width:1250px;margin:auto}.scan-frame{object-fit:contain}.scan-panel .panel-header{padding:20px 24px}.scan-fallback{padding:14px 24px}.jump-link{color:#52664f;text-decoration:underline}.bottom-nav{margin:20px 0}.book-text .page-number{margin:0}.book-note{max-width:80ch}.reader-heading{display:flex;justify-content:space-between;align-items:center;gap:10px}.reader-heading .panel-title{font-size:14px}.book-page .ocr-table{font-size:13px}.book-table{font-size:14px}
@media(max-width:760px){.book-spread{grid-template-columns:1fr}.book-page{min-height:0;padding:28px 25px 36px}.book-page.blank{display:none}.book-page:nth-child(2){border-top:1px solid #e7e3d9;box-shadow:none}.running-head{margin-bottom:24px}.book-text{font-size:17px}.scan-panel .panel-header{padding:15px}}
/* Desktop: keep the text at the left and the source scan visible to its right. */
@media(min-width:1051px){.layout{grid-template-columns:200px minmax(0,1fr)}.sidebar{padding-left:18px;padding-right:18px}.content{padding:24px 18px 48px}.reader{display:grid;grid-template-columns:minmax(0,1.65fr) minmax(280px,1fr);gap:14px;align-items:start}.reader>.panel{margin-bottom:0}.scan-panel{position:sticky;top:12px;margin-top:0}.scan-wrap{max-height:calc(100vh - 190px);overflow:auto}.book-page{padding:30px clamp(18px,2vw,32px) 38px}.book-text{font-size:17px}}
.chapter-cover{display:flex;flex-direction:column;align-items:center;justify-content:center;text-align:center;background:#f7f5ed;padding:42px 28px;min-height:560px}.chapter-cover .cover-kicker{font:600 10px/1.5 Arial,sans-serif;text-transform:uppercase;letter-spacing:.2em;color:#7a826e}.chapter-cover .cover-rule{width:42px;border:0;border-top:1px solid #99a48b;margin:25px auto}.chapter-cover .cover-title{font:normal clamp(23px,2.5vw,38px)/1.25 Georgia,serif;letter-spacing:.06em;text-transform:uppercase;color:#343b31;margin:0;overflow-wrap:anywhere}.chapter-cover .cover-author{font:13px/1.5 Georgia,serif;color:#878679;margin-top:28px}
@media(max-width:760px){.chapter-cover{min-height:280px;padding:38px 22px}.chapter-cover .cover-title{font-size:26px}}
/* Verified printed footnote; marker is CSS-generated so the editable text is unchanged. */
.footnote-ref{color:var(--green);text-decoration:none}.footnote-ref::after{content:"1";font:600 .7em Arial,sans-serif;vertical-align:super;margin-left:1px}.book-footnote{display:block;border-top:1px solid #d8d4c8;margin-top:1.2em;padding-top:.8em;font:14px/1.55 Georgia,serif;white-space:pre-line;scroll-margin-top:20px}
/* In-place editing keeps the book and its scan visible side by side. */
.edit-actions{display:flex;flex-wrap:wrap;gap:8px;align-items:center}.edit-status{font:12px/1.5 Arial,sans-serif;color:#52664f;margin:10px 15px;padding:10px 12px;background:#eff5ea;border-radius:5px}.is-editing [data-edit-id]{outline:1px dashed #a1b49b;outline-offset:3px;cursor:text;white-space:pre-wrap}.is-editing [data-edit-id]:empty{display:block;min-height:1.4em}.is-editing [data-edit-id]:empty:before{content:"Пустой фрагмент — нажмите, чтобы добавить текст";color:#999;font:12px Arial,sans-serif}.is-editing [data-edit-id]:focus{outline:2px solid #52664f;background:#f5faef;border-radius:2px}.button[hidden],.edit-status[hidden]{display:none}.button:disabled{opacity:.5;cursor:not-allowed}.history-item{margin-bottom:14px}.history-values{display:grid;grid-template-columns:1fr 1fr;gap:12px}.history-text{font:15px/1.6 Georgia,serif;white-space:pre-wrap;overflow-wrap:anywhere;background:#f6f5ef;padding:12px;border-radius:5px}.history-text strong{display:block;font:600 10px Arial,sans-serif;letter-spacing:.1em;text-transform:uppercase;color:#777;margin-bottom:8px}@media(max-width:700px){.history-values{grid-template-columns:1fr}}
.history-review{border-top:1px solid var(--line);margin-top:15px;padding-top:8px}.history-review form{display:flex;flex-wrap:wrap;gap:8px}.history-review .button[disabled]{opacity:.6;cursor:default}
.spread-review{background:#fffefa;border:1px solid var(--line);border-radius:8px;padding:14px 18px;margin:0 0 16px;display:flex;flex-wrap:wrap;align-items:center;gap:10px 16px;font-size:13px}.spread-review form{display:flex;flex-wrap:wrap;gap:8px}.spread-review .small{flex-basis:100%;margin:0}.spread-review details{flex-basis:100%}.spread-review summary{cursor:pointer;color:var(--green)}.spread-review .button:disabled{opacity:.45;cursor:not-allowed}
/* Second-pass OCR review */
.review-layout{display:grid;grid-template-columns:minmax(0,1fr) minmax(300px,.9fr);gap:15px;align-items:start}.review-list{min-width:0}.review-card{padding:18px 20px;margin-bottom:10px;background:var(--paper);border:1px solid var(--line);border-radius:8px}.review-top{display:flex;align-items:center;justify-content:space-between;gap:12px;font:11px Arial,sans-serif;color:var(--muted)}.review-comparison{display:grid;grid-template-columns:1fr 1fr;gap:12px;margin:12px 0}.review-word{background:#f5f4ee;padding:11px;overflow-wrap:anywhere;font:16px/1.45 Georgia,serif}.review-word small{display:block;font:10px Arial,sans-serif;text-transform:uppercase;color:var(--muted);margin-bottom:7px}.review-context{font:14px/1.6 Georgia,serif;color:#62635a}.review-actions{display:flex;gap:8px;flex-wrap:wrap;margin-top:12px}.review-actions form{margin:0}.review-scan{position:sticky;top:8px}.review-summary{display:flex;gap:15px;flex-wrap:wrap;font:12px Arial,sans-serif;color:var(--muted);margin:14px 0}.review-state{font:12px Arial,sans-serif;color:var(--green)}.ocr-flags{padding-left:20px}.ocr-flags li{font:12px/1.5 Arial,sans-serif;margin:0 0 14px}.ocr-flags p{font:14px/1.5 Georgia,serif;margin:5px 0;color:#555}.editor-card summary{cursor:pointer;font-size:13px;color:var(--green)}@media(max-width:1050px){.review-layout{grid-template-columns:1fr}.review-scan{position:static;order:-1}}@media(max-width:600px){.review-comparison{grid-template-columns:1fr}}
/* Accessible, explicit word-replacement editor. */
.editor{max-width:1080px}.editor h2{font:normal 30px Georgia,serif}.editor-card{background:var(--paper);border:1px solid var(--line);border-radius:8px;padding:24px;margin:16px 0}.editor-form{display:grid;grid-template-columns:1fr 1fr auto;gap:12px;align-items:end}.editor-form label{font-size:12px;font-weight:bold}.editor-form input{display:block;margin-top:7px}.editor-form button{height:40px}.editor-message{border-radius:5px;padding:12px 15px;background:#eaf1e7;color:#344b32;font-size:13px}.editor-message.error{background:#f8e9e6;color:#883f35}.correction-row{display:flex;align-items:center;justify-content:space-between;gap:15px;padding:12px 0;border-top:1px solid var(--line)}.correction-words{font:15px/1.5 Georgia,serif;overflow-wrap:anywhere}.correction-words span{color:var(--muted);margin:0 8px}.editor-preview{max-height:600px;overflow:auto;border:1px solid var(--line);border-radius:6px}.editor-help{font:13px/1.6 Arial,sans-serif;color:var(--muted)}
@media(max-width:700px){.editor-form{grid-template-columns:1fr}.editor-card{padding:17px}.correction-row{align-items:flex-start;flex-direction:column}}
/* An inscription and a quoted passage on the third spread. */
.epitaph{text-align:center;margin:1.6em auto 1.8em;line-height:1.5}.epitaph-name{font:normal 1em/1.4 Georgia,serif;letter-spacing:.05em}.epitaph-inscription{white-space:pre-line;font:600 .72em/1.6 Georgia,serif;letter-spacing:.09em;margin:.25em 0}.epitaph-year{font:.8em/1.5 Georgia,serif}.book-quotation{margin:1.4em 1em;padding:0 .5em;font-size:.86em;line-height:1.65}.book-quotation p{margin:0}
/* Verified opening pages and Everyman's Library title spread. */
.chapter-start-page .running-head{display:block;text-align:center;border:0;margin:15px 0 26px;font:normal 20px Georgia,serif;letter-spacing:.12em}.chapter-start-page .running-page{display:none}.chapter-start-page .running-title{display:block}.chapter-start-number{text-align:center;font:14px Georgia,serif;margin-top:18px}.spread-5 [data-edit-id="s3"],.spread-5 [data-edit-id="s4"],.spread-5 [data-edit-id="s5"],.spread-5 [data-edit-id="s6"]{display:inline;margin:0}.spread-5 p[data-edit-id="s2"]{margin:0}.spread-5 [data-edit-id="s5"]::before{content:""}.s162-front .running-head,.s162-title-page .running-head{display:none}.s162-front p{white-space:pre-line;text-align:center;font:15px/1.55 Georgia,serif;max-width:330px;margin:10px auto}.s162-title-page{display:flex;flex-direction:column}.s162-title-page p{display:flex;flex-direction:column;flex:1;min-height:520px;white-space:pre-line;text-align:center;font:17px/1.5 Georgia,serif;letter-spacing:.04em}.s162-top,.s162-middle,.s162-bottom{display:block}.s162-middle{margin:auto 0}.s162-bottom{margin-top:auto}
.s164-publisher .running-head{display:none}.s164-publisher p{text-align:center;white-space:pre-line;font:italic 14px/1.4 Georgia,serif;margin:0}.s164-contents{display:flex;flex-direction:column}.s164-contents .running-head{display:block;border:0;text-align:center;font:normal 23px Georgia,serif;letter-spacing:.1em;margin:25px 0 15px}.s164-contents .running-page{display:none}.s164-contents [data-edit-id="s4"]{order:0;text-align:right;font:12px Georgia,serif;margin:0}.s164-contents [data-edit-id="s3"]{order:1;font:13px/1.35 Georgia,serif;text-align:left;margin:0}.s164-contents [data-edit-id="s5"]{order:2;font:13px/1.35 Georgia,serif;white-space:normal;margin:0}.s164-row{display:flex;gap:12px;justify-content:space-between}.s164-number{white-space:pre}.s164-subrow{padding-left:14px}.s164-page-number{order:3;text-align:center;margin-top:auto;padding-top:30px;font:14px Georgia,serif}
.wide-table-spread{grid-template-columns:minmax(0,1fr)}.wide-table-spread .book-page:nth-child(2){border-top:1px solid #e7e3d9}.table151-page pre.table151-text{font:14px/1.55 Georgia,serif;white-space:pre-wrap;overflow-wrap:anywhere;margin:0}.restored-table{display:block;max-width:100%;font:clamp(8px,.7vw,12px)/1.35 Georgia,serif;white-space:normal}.restored-row{display:grid;grid-template-columns:minmax(55px,2.5fr) repeat(var(--numeric-cols),minmax(0,1fr));min-width:0;border-bottom:1px solid #e7e3d9;white-space:normal}.restored-cell{display:block;min-width:0;overflow-wrap:anywhere;text-align:right;padding:3px 1px}.restored-cell:first-child{text-align:left}.restored-table.mixed-table{font-size:12px;line-height:1.45}.mixed-table .restored-row{grid-template-columns:minmax(0,1fr) repeat(var(--numeric-cols),minmax(0,1fr))}.mixed-table .restored-cell{text-align:left}.restored-table.diet-table{font-size:13px;line-height:1.5}.diet-table .restored-row{grid-template-columns:minmax(80px,1fr) minmax(0,3fr)}.diet-table .restored-cell{text-align:left}.restored-table.statistical-table{font-size:11px;line-height:1.4}.statistical-table .restored-row{grid-template-columns:minmax(58px,2.4fr) repeat(8,minmax(0,1fr))}.table-wrap{overflow:visible}.book-table{table-layout:fixed;width:100%;overflow-wrap:anywhere}.book-table th:last-child,.book-table td:last-child{width:22%;white-space:normal}.reference-excerpt{margin:12px 0;padding:10px;border-left:3px solid #c7d1c1}.reference-excerpt p{white-space:pre-wrap;font:14px/1.5 Georgia,serif;overflow-wrap:anywhere}.restored-heading{display:block;text-align:center;font:normal 19px Georgia,serif;letter-spacing:.08em}
.everyman-page{display:flex;align-items:center;justify-content:center;background:#f6f1e6}.everyman-frame{border:2px solid #3c3a34;padding:clamp(18px,2.4vw,34px);text-align:center;width:100%;max-width:420px;color:#33312c}.everyman-name{font:600 clamp(19px,1.7vw,26px)/1.25 Georgia,serif;letter-spacing:.16em;text-transform:uppercase;border-bottom:2px solid #3c3a34;padding-bottom:.25em}.everyman-library{font:normal clamp(17px,1.5vw,23px)/1.4 Georgia,serif;letter-spacing:.28em;text-transform:uppercase;margin-top:.2em}.everyman-editor{font:600 10px/1.5 Arial,sans-serif;letter-spacing:.16em;text-transform:uppercase;margin:1.5em 0}.everyman-knot{font-size:34px;color:#2f2d29;margin:.6em 0;letter-spacing:.1em}.everyman-list{font:600 11px/1.9 Arial,sans-serif;letter-spacing:.14em;text-transform:uppercase;margin:1.2em 0}.everyman-bindings{font:italic 12px/1.8 Georgia,serif;font-style:italic;margin-top:1.4em}.everyman-bindings::first-line{font-style:italic}@media(max-width:760px){.everyman-knot{font-size:26px}}.index-spread{grid-template-columns:minmax(0,1fr) minmax(0,1fr)}.single-page-spread{grid-template-columns:minmax(0,1fr)}.single-page-spread .book-page{max-width:640px;margin:0 auto}.single-page-spread .book-page.blank{display:none}.index-column{font:13px/1.45 Georgia,serif;white-space:pre-wrap;overflow-wrap:anywhere;margin:0}.is-editing .index-column{white-space:pre-wrap}
/* Spread 153: last page of Tables followed by the opening notes page. */
.s153-page pre.s153-text{font:16px/1.55 Georgia,serif;white-space:pre-wrap;overflow-wrap:anywhere;margin:0;text-align:justify}.s153-page .s153-source{display:block;text-align:right}.s153-page .s153-footnote{display:block;font-size:12px;line-height:1.4}.s153-notes-page .running-head{display:none}.s153-title,.s153-subtitle,.s153-reference{display:block;text-align:center;white-space:normal}.s153-title{font-size:22px;letter-spacing:.11em;padding-top:45px}.s153-subtitle{font-size:15px}.s153-reference{font-style:italic;font-size:14px}.s153-page-number{text-align:center;font:14px Georgia,serif;margin-top:16px}
/* Faithful styling for the publisher imprint on spread 165. */
.book-page.publisher-page{display:flex;flex-direction:column}.publisher-page .running-head,.publisher-blank .running-head{display:none}.publisher-page [data-edit-id="s0"]{display:flex;flex:1;min-height:520px;flex-direction:column;text-align:center;white-space:pre-line;line-height:1.55;font-size:16px}.publishers-main{display:block;margin:auto 0;letter-spacing:.025em}.publishers-imprint{display:block;margin-top:auto;font-size:12px;font-style:italic}.publisher-blank{background:#f8f6ef}.epigraph-page .running-head,.biography-page .running-head{display:none}.epigraph-page p{text-align:center;white-space:pre-line;margin-top:12px}.biography-page p{max-width:300px;margin:8px auto;text-align:left;font-size:15px}.title-page{display:flex;flex-direction:column;text-align:center}.title-page .running-head{display:block;text-align:center;border:0;font:normal 23px Georgia,serif;margin-bottom:80px;letter-spacing:.02em}.title-page .running-page{display:none}.title-page .chapter-heading{font-size:19px;margin:0}.title-page p{white-space:pre-line;font-size:13px;line-height:1.6;margin-top:auto}.quality-badge{display:inline-block;border-radius:4px;background:#fff1dc;color:#7c5123;font:600 11px/1.4 Arial,sans-serif;padding:5px 8px;margin:5px 0}.scan-controls{padding:14px 20px;display:grid;gap:10px}.scan-controls details form{display:grid;gap:8px;margin-top:12px}.scan-controls input[type=file]{max-width:100%;font-size:12px}.scan-controls label{font:12px/1.5 Arial,sans-serif}.scan-controls p{margin:0}.scan-controls summary{cursor:pointer;list-style:none}.quality-list{max-width:900px}.quality-item{display:flex;justify-content:space-between;gap:16px;padding:15px 18px;margin-bottom:8px;background:var(--paper);border:1px solid var(--line);border-radius:6px;font:13px/1.5 Arial,sans-serif}.quality-item strong{white-space:nowrap;color:var(--green)}.quality-legend{font:12px/1.6 Arial,sans-serif;color:var(--muted)}
/* On a desktop the controls occupy a compact top bar, not a permanent
   side column: leave the full viewport width to the book and the scan. */
@media(min-width:1051px){
 .header{height:52px;padding:0 14px}
 .layout{display:block;max-width:none;min-height:calc(100vh - 52px)}
 .sidebar{display:flex;align-items:center;gap:14px;padding:9px 14px;border-right:0;border-bottom:1px solid var(--line)}
 .sidebar>.eyebrow,.sidebar>h1,.sidebar>.author,.sidebar>.divider,.sidebar>.small{display:none}
 .sidebar-links{display:flex;align-items:center;gap:12px;flex-shrink:0}
 .sidebar-links a{padding:0;white-space:nowrap;font-size:12px}
 .sidebar form{display:flex;align-items:center;gap:6px;margin:0}
 .sidebar form:first-of-type{flex:1;max-width:500px}
 .sidebar form:last-of-type{flex:0 1 320px;margin-left:auto}
 .sidebar form .label{display:none}
 .sidebar input,.sidebar select{padding:9px 10px;min-width:0}
 .sidebar button{width:auto;white-space:nowrap;margin:0;padding:9px 12px}
 .content{padding:14px 12px 40px}
 .heading-row{margin-bottom:12px;align-items:center}
 .heading-row h2{font-size:24px;margin:3px 0}
 .heading-row p{font-size:12px}
 .nav{margin-bottom:12px;padding:7px 9px}
 /* Give the scan half the available width while keeping the text alongside. */
 .reader{grid-template-columns:minmax(0,1fr) minmax(0,1fr);gap:10px}
 .book-page{padding:26px clamp(16px,1.7vw,30px) 34px}
 .scan-panel{top:8px}
 .scan-wrap{max-height:calc(100vh - 150px)}
 .scan-panel .panel-header{padding:14px 16px}
 .scan-fallback{padding:10px 16px}
}


/* Scan zoom stays within the scan pane, leaving the editable text in place. */
.scan-zoom-toolbar{display:flex;flex-wrap:wrap;align-items:center;gap:7px;padding:10px 16px;border-bottom:1px solid var(--line);background:#f9f8f3}
.scan-zoom-toolbar[hidden]{display:none}.scan-zoom-toolbar .button{min-width:38px;padding:7px 10px}.scan-zoom-toolbar output{min-width:3.2em;text-align:center;font-size:12px;color:var(--muted)}
.scan-zoom-viewport:focus-visible{outline:3px solid var(--green);outline-offset:-3px}.scan-zoom-viewport.is-zoomed{max-height:min(70vh,850px);overflow:auto;overscroll-behavior:contain}
.scan-zoom-viewport .scan-zoom-image{max-width:none}.scan-zoom-hint{font-size:12px;color:var(--muted)}

/* Scan 001: OCR split two printed paragraphs into separate editable pieces. */
.spread-1 p[data-edit-id="s2"],.spread-1 p[data-edit-id="s3"],.spread-1 p[data-edit-id="s5"],.spread-1 p[data-edit-id="s6"]{display:inline;margin:0}
.spread-1 p[data-edit-id="s2"] .verified-paragraph,.spread-1 p[data-edit-id="s3"] .verified-paragraph,.spread-1 p[data-edit-id="s5"] .verified-paragraph,.spread-1 p[data-edit-id="s6"] .verified-paragraph{display:inline;margin:0}
.spread-1 p[data-edit-id="s3"]::before,.spread-1 p[data-edit-id="s6"]::before{content:" "}
.spread-1 p[data-edit-id="s3"]::after,.spread-1 p[data-edit-id="s6"]::after{content:"";display:block;margin:0}

/* Restore printed paragraph flow without changing editable segment IDs. */
.spread-2 p[data-edit-id="s3"],.spread-2 p[data-edit-id="s4"],.spread-2 p[data-edit-id="s8"],.spread-2 p[data-edit-id="s9"],
.spread-3 p[data-edit-id="s5"],.spread-3 p[data-edit-id="s6"],.spread-3 p[data-edit-id="s10"],.spread-3 p[data-edit-id="s11"],.spread-3 p[data-edit-id="s16"],.spread-3 p[data-edit-id="s17"]{display:inline;margin:0}
.spread-2 p[data-edit-id="s3"] .verified-paragraph,.spread-2 p[data-edit-id="s4"] .verified-paragraph,.spread-2 p[data-edit-id="s8"] .verified-paragraph,.spread-2 p[data-edit-id="s9"] .verified-paragraph,
.spread-3 p[data-edit-id="s5"] .verified-paragraph,.spread-3 p[data-edit-id="s6"] .verified-paragraph,.spread-3 p[data-edit-id="s10"] .verified-paragraph,.spread-3 p[data-edit-id="s11"] .verified-paragraph,.spread-3 p[data-edit-id="s16"] .verified-paragraph,.spread-3 p[data-edit-id="s17"] .verified-paragraph{display:inline;margin:0}
.spread-2 p[data-edit-id="s4"]::before,.spread-2 p[data-edit-id="s9"]::before,.spread-3 p[data-edit-id="s6"]::before,.spread-3 p[data-edit-id="s11"]::before,.spread-3 p[data-edit-id="s17"]::before{content:" "}
.spread-2 p[data-edit-id="s4"]::after,.spread-2 p[data-edit-id="s9"]::after,.spread-3 p[data-edit-id="s6"]::after,.spread-3 p[data-edit-id="s11"]::after{content:"";display:block;margin:0}

/* Printed paragraphs split by OCR on the next three spreads. */
.spread-4 p[data-edit-id="s1"],.spread-4 p[data-edit-id="s2"],.spread-4 p[data-edit-id="s3"],.spread-4 p[data-edit-id="s5"],.spread-4 p[data-edit-id="s6"],
.spread-5 p[data-edit-id="s3"],.spread-5 p[data-edit-id="s4"],.spread-5 p[data-edit-id="s5"],.spread-5 p[data-edit-id="s6"],
.spread-6 p[data-edit-id="s4"],.spread-6 p[data-edit-id="s5"]{display:inline;margin:0}
.spread-4 p[data-edit-id="s1"] .verified-paragraph,.spread-4 p[data-edit-id="s2"] .verified-paragraph,.spread-4 p[data-edit-id="s3"] .verified-paragraph,.spread-4 p[data-edit-id="s5"] .verified-paragraph:last-child,.spread-4 p[data-edit-id="s6"] .verified-paragraph{display:inline;margin:0}
.spread-4 p[data-edit-id="s2"]::before,.spread-4 p[data-edit-id="s3"]::before,.spread-4 p[data-edit-id="s6"]::before,.spread-5 p[data-edit-id="s4"]::before,.spread-5 p[data-edit-id="s6"]::before,.spread-6 p[data-edit-id="s5"]::before{content:" "}
.spread-4 p[data-edit-id="s3"]::after,.spread-4 p[data-edit-id="s6"]::after{content:"";display:block;margin:0}.spread-5 p[data-edit-id="s4"]::after{content:"";display:block;margin:0}

/* Rejoin OCR fragments belonging to the same printed paragraph. */
.spread-7 p[data-edit-id="s2"],.spread-7 p[data-edit-id="s3"],.spread-7 p[data-edit-id="s9"],.spread-7 p[data-edit-id="s10"],.spread-7 p[data-edit-id="s12"],.spread-7 p[data-edit-id="s13"],.spread-7 p[data-edit-id="s14"],.spread-7 p[data-edit-id="s15"],.spread-8 p[data-edit-id="s5"],.spread-8 p[data-edit-id="s6"],.spread-8 p[data-edit-id="s7"],.spread-8 p[data-edit-id="s11"],.spread-8 p[data-edit-id="s12"],.spread-9 p[data-edit-id="s2"],.spread-9 p[data-edit-id="s3"],.spread-9 p[data-edit-id="s4"],.spread-9 p[data-edit-id="s6"],.spread-9 p[data-edit-id="s7"],.spread-9 p[data-edit-id="s11"],.spread-9 p[data-edit-id="s12"]{display:inline;margin:0}
.spread-7 p[data-edit-id="s2"] .verified-paragraph,.spread-7 p[data-edit-id="s3"] .verified-paragraph,.spread-7 p[data-edit-id="s9"] .verified-paragraph,.spread-7 p[data-edit-id="s10"] .verified-paragraph,.spread-7 p[data-edit-id="s12"] .verified-paragraph,.spread-7 p[data-edit-id="s13"] .verified-paragraph,.spread-7 p[data-edit-id="s14"] .verified-paragraph,.spread-7 p[data-edit-id="s15"] .verified-paragraph,.spread-8 p[data-edit-id="s5"] .verified-paragraph,.spread-8 p[data-edit-id="s6"] .verified-paragraph,.spread-8 p[data-edit-id="s7"] .verified-paragraph,.spread-8 p[data-edit-id="s11"] .verified-paragraph,.spread-8 p[data-edit-id="s12"] .verified-paragraph,.spread-9 p[data-edit-id="s2"] .verified-paragraph,.spread-9 p[data-edit-id="s3"] .verified-paragraph,.spread-9 p[data-edit-id="s4"] .verified-paragraph,.spread-9 p[data-edit-id="s6"] .verified-paragraph,.spread-9 p[data-edit-id="s7"] .verified-paragraph,.spread-9 p[data-edit-id="s11"] .verified-paragraph,.spread-9 p[data-edit-id="s12"] .verified-paragraph{display:inline;margin:0}
.spread-7 p[data-edit-id="s3"]::before,.spread-7 p[data-edit-id="s10"]::before,.spread-7 p[data-edit-id="s13"]::before,.spread-7 p[data-edit-id="s15"]::before,.spread-8 p[data-edit-id="s6"]::before,.spread-8 p[data-edit-id="s7"]::before,.spread-8 p[data-edit-id="s12"]::before,.spread-9 p[data-edit-id="s3"]::before,.spread-9 p[data-edit-id="s4"]::before,.spread-9 p[data-edit-id="s7"]::before,.spread-9 p[data-edit-id="s12"]::before{content:" "}
.spread-7 p[data-edit-id="s3"]::after,.spread-7 p[data-edit-id="s10"]::after,.spread-7 p[data-edit-id="s13"]::after,.spread-7 p[data-edit-id="s15"]::after,.spread-8 p[data-edit-id="s7"]::after,.spread-8 p[data-edit-id="s12"]::after,.spread-9 p[data-edit-id="s4"]::after,.spread-9 p[data-edit-id="s7"]::after,.spread-9 p[data-edit-id="s12"]::after{content:"";display:block;margin:0}

/* On spread 7, s5 contains the end of one paragraph and the start of the next. */
.spread-7 p[data-edit-id="s4"],.spread-7 p[data-edit-id="s5"],.spread-7 p[data-edit-id="s6"],.spread-7 p[data-edit-id="s7"],.spread-7 p[data-edit-id="s8"]{display:inline;margin:0}
.spread-7 p[data-edit-id="s4"] .verified-paragraph,.spread-7 p[data-edit-id="s5"] .verified-paragraph,.spread-7 p[data-edit-id="s6"] .verified-paragraph,.spread-7 p[data-edit-id="s7"] .verified-paragraph,.spread-7 p[data-edit-id="s8"] .verified-paragraph{display:inline;margin:0}
.spread-7 p[data-edit-id="s5"]::before,.spread-7 p[data-edit-id="s6"]::before,.spread-7 p[data-edit-id="s7"]::before,.spread-7 p[data-edit-id="s8"]::before{content:" "}
.spread-7 p[data-edit-id="s5"] .verified-paragraph + .verified-paragraph::before{content:"";display:block;margin:0}
.spread-7 p[data-edit-id="s8"]::after{content:"";display:block;margin:0}

/* Keep scan-verified paragraphs continuous across OCR segment boundaries. */
.spread-16 p[data-edit-id="s3"],.spread-16 p[data-edit-id="s4"],.spread-16 p[data-edit-id="s5"],.spread-16 p[data-edit-id="s6"],.spread-17 p[data-edit-id="s5"],.spread-17 p[data-edit-id="s6"]{display:inline;margin:0}
.spread-16 p[data-edit-id="s3"] .verified-paragraph,.spread-16 p[data-edit-id="s4"] .verified-paragraph,.spread-16 p[data-edit-id="s5"] .verified-paragraph,.spread-16 p[data-edit-id="s6"] .verified-paragraph,.spread-17 p[data-edit-id="s5"] .verified-paragraph,.spread-17 p[data-edit-id="s6"] .verified-paragraph{display:inline;margin:0}
.spread-16 p[data-edit-id="s4"]::before,.spread-16 p[data-edit-id="s5"]::before,.spread-16 p[data-edit-id="s6"]::before,.spread-17 p[data-edit-id="s6"]::before{content:" "}
.spread-16 p[data-edit-id="s5"] .verified-paragraph + .verified-paragraph::before,.spread-17 p[data-edit-id="s6"] .verified-paragraph + .verified-paragraph::before{content:"";display:block;margin:0}
.spread-16 p[data-edit-id="s6"]::after,.spread-17 p[data-edit-id="s6"]::after{content:"";display:block;margin:0}
.spread-17 h3[data-edit-id="s3"]{margin-bottom:0}.spread-17 h3[data-edit-id="s4"]{margin-top:0}

/* Scale the transcription only; the scan and editor controls remain unchanged. */
.text-size-tools{display:flex;align-items:center;flex-wrap:wrap;gap:6px;padding:8px 20px;border-bottom:1px solid var(--line);font:12px Arial,sans-serif;color:var(--muted)}
.text-size-tools .button{padding:5px 10px;min-width:34px}.text-size-tools output{min-width:3.5em;text-align:center}.book-text{zoom:var(--text-size-scale,1)}

/* The note on page 270 continues from the preceding spread. */
.spread-142 .previous-spread-note::before{content:"Сноска 2 · продолжение с предыдущего разворота";display:block;font:600 10px/1.4 Arial,sans-serif;color:var(--green);margin-bottom:.45em}
.spread-141 [data-edit-id="s1"] .restored-heading{margin:2em 0 .8em}
/* The conclusion starts on page 267, without a running head in the scan. */
.spread-140:nth-child(2) .running-head{display:none}
.spread-140:nth-child(2)::after{content:"267";display:block;text-align:center;font:14px Georgia,serif;margin-top:1.5em}
.spread-138:nth-child(2) .restored-heading{font-size:15px;line-height:1.35;margin:2em 0 1em}
.spread-119 .restored-heading{font-size:15px;line-height:1.35;letter-spacing:.04em;max-width:30em;margin:1em auto .55em}
.spread-119 .book-list{padding-left:0;font-size:.88em;line-height:1.55}
.spread-140:nth-child(2) .restored-heading:first-child{margin-top:2em}

/* Full-workspace scan viewer. The original image link remains usable without JS. */
.scan-fullscreen[hidden]{display:none}.scan-fullscreen{position:fixed;inset:0;z-index:1000;background:#282a27;color:#fff;display:flex;flex-direction:column;min-width:0}
.scan-fullscreen-bar{display:flex;flex-wrap:wrap;align-items:center;gap:8px;padding:10px 16px;background:#f9f8f3;color:var(--ink);border-bottom:1px solid var(--line)}
.scan-fullscreen-title{font:600 14px Arial,sans-serif;margin-right:auto}.scan-fullscreen-bar .button{min-width:38px;padding:8px 11px}.scan-fullscreen-bar output{min-width:3.2em;text-align:center;font:12px Arial,sans-serif}.scan-fullscreen-view{flex:1;min-height:0;min-width:0;overflow:auto;overscroll-behavior:contain;touch-action:pan-x pan-y;outline-offset:-3px}.scan-fullscreen-view:focus-visible{outline:3px solid #b9d3a9}
.scan-fullscreen-stage{display:grid;place-items:center;min-width:100%;min-height:100%;width:max-content}.scan-fullscreen-image{display:block;max-width:none;height:auto;box-shadow:0 4px 24px #0008}.scan-fullscreen-help{font:12px Arial,sans-serif;color:#657061}.scan-zoom-image{cursor:zoom-in}
@media(max-width:650px){.scan-fullscreen-bar{padding:8px;gap:5px}.scan-fullscreen-title{flex-basis:100%}.scan-fullscreen-help{display:none}}

/* Sequential transcription: paragraph breaks, page-local notes and poetry. */
.translation-panel{margin-top:18px}.translation-text{font:16px/1.65 Georgia,serif}.translation-text .verified-paragraph{display:block;margin:0 0 .85em}.translation-edit{margin-top:12px}.translation-textarea{width:100%;min-height:220px;font:14px/1.5 Georgia,serif;white-space:pre-wrap}.translation-panel .fee-table{font-size:13px}.verified-prose-page p:empty,.book-page p[data-edit-id]:empty{display:none}.verified-prose-page .verified-paragraph{display:block;margin:0 0 .85em;white-space:pre-line}.verified-prose-page .verified-paragraph:last-child{margin-bottom:0}.book-page [data-edit-id]{white-space:pre-line}.verified-prose-page .verified-footnote{font-size:.78em;line-height:1.5;margin-top:1em}.verified-note-ref{vertical-align:super;font-size:.72em;line-height:0;color:var(--green);scroll-margin-top:20px}.verified-footnote{scroll-margin-top:20px}.book-verse{display:block;white-space:pre-line;font-size:.86em;line-height:1.5;margin:1.2em auto;max-width:34em}.diet-note{border:0;padding-top:0}.regulation-extract{font-size:.88em;line-height:1.55}.book-list{display:block;white-space:pre-line;padding-left:1em;line-height:1.55}.is-editing .book-list{display:inline}.inscription{text-align:center}.fee-table{font:14px/1.5 Georgia,serif;margin:.5em 0 1em}.fee-table .restored-row{grid-template-columns:minmax(0,1fr) repeat(var(--numeric-cols),minmax(0,.18fr));padding:3px 0}.fee-table .restored-cell{padding:3px 2px}.fee-table.has-header .restored-row:first-child{font-weight:700;border-bottom:1px solid #aaa797}.is-editing .verified-prose-page p:empty,.is-editing .book-page p[data-edit-id]:empty{display:block}.is-editing .book-page [data-edit-id].is-merged-empty:empty{display:none}.is-editing .verified-paragraph,.is-editing .book-verse{display:inline}.is-editing .verified-footnote{display:inline;border:0;margin:0;padding:0;font:inherit;font-size:.78em}.is-editing .verified-note-ref{vertical-align:baseline;font:inherit}
/* Segments split by OCR remain parts of the same printed paragraphs. */
.spread-19 p[data-edit-id="s2"],.spread-19 p[data-edit-id="s3"],.spread-19 p[data-edit-id="s6"],.spread-19 p[data-edit-id="s7"]{display:inline;margin:0}
.spread-19 p[data-edit-id="s2"] .verified-paragraph,.spread-19 p[data-edit-id="s3"] .verified-paragraph:first-child,.spread-19 p[data-edit-id="s6"] .verified-paragraph:last-child,.spread-19 p[data-edit-id="s7"] .verified-paragraph:first-child{display:inline;margin:0}
.spread-19 p[data-edit-id="s3"]::before,.spread-19 p[data-edit-id="s7"]::before{content:" "}
.spread-19 p[data-edit-id="s6"] .verified-paragraph:first-child{display:block;margin:0}
.spread-25 .footnote-continuation{white-space:pre-line}.footnote-continuation~.footnote-continuation{border-top:0;margin-top:.4em;padding-top:0}
.spread-137 .previous-page-note::before{content:"Сноска 3 · продолжение с предыдущего разворота";display:block;font:600 10px/1.4 Arial,sans-serif;color:var(--green);margin-bottom:.45em}.spread-137 .long-note-part{display:block;font-size:.78em;line-height:1.5;margin:.6em 0;white-space:pre-line}
/* The printed Rotterdam dietary regulation is one note with a small table. */
.spread-33 .diet-regulation{white-space:pre-line}.spread-33 .beer-allowance{font:inherit;white-space:normal;margin:.5em 0}.spread-33 .beer-allowance .restored-row{grid-template-columns:minmax(0,1fr) minmax(2.6em,.12fr)}.spread-33 .beer-allowance .restored-cell:last-child{text-align:right}
/* This execution list has no printed column headings; diet notes keep line breaks. */
.spread-35 .fee-table .restored-row:first-child{font-weight:normal;border-bottom:1px solid #e7e3d9}
.spread-36 .verified-footnote,.spread-37 .verified-footnote{white-space:pre-line}
/* On spread 17 the first rows are data, not column headings. */
.spread-17 .fee-table .restored-row:first-child{font-weight:normal;border-bottom:1px solid #e7e3d9}
@media(max-width:650px){.restored-table{font-size:10px}.restored-row{grid-template-columns:minmax(40px,2fr) repeat(var(--numeric-cols),minmax(0,1fr))}.restored-cell{padding:3px 0}.fee-table{font-size:13px}.fee-table .restored-row{grid-template-columns:minmax(0,1fr) repeat(var(--numeric-cols),minmax(0,.22fr))}.mixed-table .restored-row{grid-template-columns:minmax(0,1fr) repeat(var(--numeric-cols),minmax(0,1fr))}.diet-table .restored-row{grid-template-columns:minmax(64px,1fr) minmax(0,2.4fr)}.statistical-table .restored-row{grid-template-columns:minmax(44px,2.2fr) repeat(8,minmax(0,1fr))}}
.restored-cell.count-cell{display:flex;align-items:baseline;gap:.3em;min-width:0}.count-label{min-width:0}.count-number{margin-left:auto;white-space:nowrap;text-align:right}
/* Prison digests: retain printed lines and align labels without hard-coded spaces. */
.prison-profile{display:block;margin:.5em 0 1em;font:clamp(13px,.95vw,16px)/1.42 Georgia,serif}.profile-row{display:grid;grid-template-columns:minmax(4.5em,6em) minmax(0,1fr);gap:0;align-items:start}.profile-fees{grid-template-columns:minmax(4.5em,6em) minmax(4em,5em) minmax(0,1fr)}.profile-label,.profile-category,.profile-value{min-width:0;white-space:normal;overflow-wrap:break-word}.profile-whole{display:block}.is-editing .prison-profile,.is-editing .profile-row,.is-editing .profile-label,.is-editing .profile-category,.is-editing .profile-value{display:inline}
.fee-subheading{display:block;text-align:center;font-style:italic;margin:.8em 0 .3em}.book-signatures{display:block;white-space:pre-wrap;font-size:.88em;line-height:1.45}.book-signature{display:block;text-align:right;font-variant:small-caps}.is-editing .fee-subheading,.is-editing .book-signatures,.is-editing .book-signature{display:inline}

.shared-brace{display:inline-flex;align-items:center;vertical-align:middle;max-width:100%;gap:.2em}.brace-labels{display:inline-flex;flex-direction:column;line-height:1.3}.brace-value{display:inline-flex;align-items:center;min-width:0}.brace-value::before{content:'}';font:2.5em/1 Georgia,serif;margin-right:.1em;color:#777}
/* Spread 84 has three small, headerless lists, not fee tables. Dates and
   descriptions need more space than the prisoner counts, even in the narrow
   side-by-side reading pane. Keep ordinary word wrapping rather than breaking
   dates and names into individual letters. */
.spread-84 [data-edit-id="s5"] .mixed-table{font:clamp(12px, .9vw, 14px)/1.45 Georgia,serif;margin:.6em 0 1em;max-width:100%}
.spread-84 [data-edit-id="s5"] .mixed-table .restored-row{grid-template-columns:minmax(0,1fr) minmax(0,1.2fr);border:0;column-gap:4px}
.spread-84 [data-edit-id="s5"] .mixed-table .restored-row[style="--numeric-cols:2"]{grid-template-columns:minmax(0,1.2fr) minmax(0,.8fr) minmax(0,1fr)}
.spread-84 [data-edit-id="s5"] .mixed-table .restored-cell{padding:1px 0;text-align:left;overflow-wrap:normal;word-break:normal}
/* Preserve the two date/count pairs in the printed Bridewell returns. */
.spread-95 [data-edit-id="s3"] .mixed-table{font:clamp(10px,.8vw,13px)/1.4 Georgia,serif;max-width:100%}
.spread-95 [data-edit-id="s3"] .mixed-table .restored-row{grid-template-columns:minmax(0,1.25fr) minmax(0,.9fr) minmax(0,1.25fr) minmax(0,.9fr);column-gap:3px;border:0}
.spread-95 [data-edit-id="s3"] .restored-cell{overflow-wrap:normal;word-break:normal;padding:2px 0}
.spread-95 [data-edit-id="s3"] .restored-cell:nth-child(even):not(.count-cell){text-align:right}
/* Give dates and headings enough room without forcing a horizontal scrollbar. */
.spread-97 [data-edit-id="s1"] .mixed-table{font:clamp(11px,.85vw,14px)/1.4 Georgia,serif;max-width:100%}
.spread-97 [data-edit-id="s1"] .restored-row{grid-template-columns:minmax(0,1.5fr) minmax(0,1fr) minmax(0,1fr);column-gap:3px}
.spread-97 [data-edit-id="s1"] .restored-cell{overflow-wrap:normal;word-break:normal}
.spread-97 [data-edit-id="s1"] .restored-cell:not(:first-child){text-align:right;overflow-wrap:anywhere}
.spread-101 .mixed-table .restored-row[style="--numeric-cols:1"]{grid-template-columns:minmax(0,1.25fr) minmax(0,1fr)}
/* OCR segmentation broke continuous paragraphs into separate editable nodes. */
.spread-107 [data-edit-id="s2"] .verified-paragraph:last-child,.spread-107 [data-edit-id="s3"] .verified-paragraph,.spread-107 [data-edit-id="s4"] .verified-paragraph,.spread-107 [data-edit-id="s5"] .verified-paragraph,.spread-107 [data-edit-id="s9"] .verified-paragraph,.spread-107 [data-edit-id="s10"] .verified-paragraph,.spread-107 [data-edit-id="s11"] .verified-paragraph,.spread-107 [data-edit-id="s12"] .verified-paragraph{display:inline;margin:0}
.spread-107 p[data-edit-id="s2"],.spread-107 p[data-edit-id="s3"],.spread-107 p[data-edit-id="s4"],.spread-107 p[data-edit-id="s5"],.spread-107 p[data-edit-id="s9"],.spread-107 p[data-edit-id="s10"],.spread-107 p[data-edit-id="s11"],.spread-107 p[data-edit-id="s12"]{display:inline;margin:0}
.spread-107 p[data-edit-id="s3"]::before,.spread-107 p[data-edit-id="s4"]::before,.spread-107 p[data-edit-id="s5"]::before,.spread-107 p[data-edit-id="s10"]::before,.spread-107 p[data-edit-id="s11"]::before,.spread-107 p[data-edit-id="s12"]::before{content:" "}
.spread-89 [data-edit-id="s4"] .mixed-table{font:clamp(12px,.9vw,14px)/1.45 Georgia,serif;margin:.6em 0 1em}
.spread-89 [data-edit-id="s4"] .mixed-table .restored-row{grid-template-columns:minmax(0,1.2fr) minmax(0,.8fr) minmax(0,1fr);border:0;gap:4px}
.spread-89 [data-edit-id="s4"] .mixed-table .restored-cell{padding:1px 0;overflow-wrap:normal;word-break:normal}
.spread-89 [data-edit-id="s7"]{white-space:pre-wrap}
.spread-89 [data-edit-id="s7"] .fleet-title{text-align:center;display:block;font:600 14px/1.4 Georgia,serif;letter-spacing:.06em}
.spread-89 .verified-footnote{font-size:.78em;line-height:1.5;white-space:pre-line}
/* Fleet Number table: two date/count groups side by side, as printed. */
.spread-89 [data-edit-id="s7"] .fee-table .restored-row[style="--numeric-cols:5"]{grid-template-columns:minmax(0,1.4fr) minmax(0,.7fr) minmax(0,.8fr) minmax(0,1.4fr) minmax(0,.7fr) minmax(0,.8fr)}
.spread-89 [data-edit-id="s7"] .fee-table .restored-row[style="--numeric-cols:5"] .restored-cell:nth-child(4){text-align:left}
/* Compact dated counts on the Hertfordshire and Horsham pages. */
.spread-101 .mixed-table,.spread-103 .mixed-table,.spread-106 .mixed-table{font:clamp(10px,.75vw,13px)/1.4 Georgia,serif;max-width:100%;margin:.7em 0}
.spread-106 .count-number,.spread-112 .count-number{white-space:normal}
.spread-112 .mixed-table .restored-row[style="--numeric-cols:5"]{grid-template-columns:minmax(0,1.4fr) minmax(0,.7fr) minmax(0,.8fr) minmax(0,1.4fr) minmax(0,.7fr) minmax(0,.8fr)}
.spread-128 .running-head,.spread-129:first-child .running-head,.spread-127:first-child .running-head{justify-content:center;position:relative;border:0;margin-top:3em;font:normal 20px/1.4 Georgia,serif;letter-spacing:.08em}.spread-128 .running-page,.spread-129:first-child .running-page,.spread-127:first-child .running-page{position:absolute;right:0;top:-3em;font:600 10px Arial,sans-serif}
.spread-131:nth-child(2) .running-title:empty::before,.spread-132:nth-child(2) .running-title:empty::before{content:"REMARKS ON CHARTER SCHOOLS"}
.spread-135:nth-child(2) .running-title:empty::before{content:"THE HULKS NEAR PORTSMOUTH"}.spread-136:nth-child(2) .running-title:empty::before{content:"REMARKS ON THE GAOL-FEVER"}
.spread-136 .mixed-table .restored-row{grid-template-columns:minmax(0,1.25fr) minmax(0,.75fr) minmax(0,1.2fr) minmax(0,.5fr);gap:3px;border:0}.spread-136 .mixed-table .restored-cell{overflow-wrap:normal;word-break:normal;padding:2px 0}.spread-136 .mixed-table .restored-cell:last-child{text-align:right}
.spread-116 .mixed-table{font:clamp(10px,.75vw,12px)/1.35 Georgia,serif}
.spread-116 .mixed-table .restored-row[style="--numeric-cols:4"]{grid-template-columns:minmax(0,1.2fr) minmax(0,1.4fr) minmax(0,1.4fr) minmax(0,.55fr) minmax(0,.6fr)}
.spread-116 .mixed-table .restored-row[style="--numeric-cols:3"]{grid-template-columns:minmax(0,1.2fr) minmax(0,1.4fr) minmax(0,1.4fr) minmax(0,.55fr)}
.spread-101 .mixed-table .restored-row[style="--numeric-cols:3"]{grid-template-columns:minmax(0,1.2fr) minmax(0,1fr) minmax(0,1.2fr) minmax(0,1fr)}
.spread-103 .mixed-table .restored-row[style="--numeric-cols:5"]{grid-template-columns:minmax(0,1.4fr) minmax(0,.7fr) minmax(0,.8fr) minmax(0,1.4fr) minmax(0,.7fr) minmax(0,.8fr)}
.spread-101 .mixed-table .restored-cell,.spread-103 .mixed-table .restored-cell{overflow-wrap:normal;padding:2px 1px}
/* The Cambridge entry includes “6 and one lunatic”; allow it to wrap in its column. */
.spread-106 .count-number{white-space:normal}

/* Translation reader: comfortable measure, real grid tables, visible history. */
.translation-panel>.translation-text{padding:26px clamp(20px,3vw,48px);max-width:1100px;margin:0 auto}
.translation-text .verified-paragraph{white-space:pre-line}
.translation-text .chapter-heading{margin:1.1em 0 .8em}
.translation-source-note{padding:0 clamp(20px,3vw,48px) 8px}
.translation-tools{display:flex;flex-wrap:wrap;gap:10px;align-items:start;padding:0 clamp(20px,3vw,48px) 16px}
.translation-tools .translation-edit{margin:0;flex:1 1 100%}
.translation-tools .translation-edit[open]{border:1px solid var(--line);border-radius:6px;padding:12px;background:#faf9f4}
.translation-tools .translation-edit form{display:grid;gap:10px;margin-top:12px}
.translation-tools .translation-edit .button{width:auto}
.translation-coverage{padding:0 clamp(20px,3vw,48px) 18px;margin:0}
.context-notes{margin:0 clamp(20px,3vw,48px) 16px;border:1px solid #ddd8c8;border-radius:6px;background:#faf7ec;padding:10px 14px;font:14px/1.55 Georgia,serif}
.context-notes summary{cursor:pointer;font:600 12px/1.5 Arial,sans-serif;letter-spacing:.04em;color:#5d6650}
.context-notes ul{margin:8px 0 0;padding-left:20px}.context-notes li{margin:0 0 .55em}.context-notes .small{font:12px/1.5 Arial,sans-serif;color:#77705e;margin:8px 0 0}
@media(max-width:650px){.context-notes{margin:0 16px 14px;padding:9px 12px}}
.translation-table{margin:.7em 0 1.2em}
.translation-table.statistical-table{font-size:12px;line-height:1.4}
.translation-table.statistical-table .restored-row{grid-template-columns:minmax(58px,2.4fr) repeat(var(--numeric-cols),minmax(0,1fr))}
.translation-table .table-group-header{background:#f3f1e8;font-weight:700}
.translation-table .group-start{border-left:1px solid #d8d4c8;padding-left:4px}
.translation-table .restored-cell{padding:4px 2px}
.footnote-continuation{border-top:1px solid #d8d4c8}
.footnote-continuation::before{content:"Сноска 1 · продолжение с левой страницы";display:block;font:600 10px/1.4 Arial,sans-serif;letter-spacing:.06em;text-transform:uppercase;color:var(--green);margin-bottom:.45em}
@media(max-width:650px){.translation-panel>.translation-text{padding:20px 16px}.translation-tools{padding:0 16px 14px}.translation-coverage{padding:0 16px 16px}.translation-table.statistical-table{font-size:10px}.translation-table.statistical-table .restored-row{grid-template-columns:minmax(44px,2.2fr) repeat(var(--numeric-cols),minmax(0,1fr))}.translation-table .restored-cell{padding:3px 1px}}

/* Spreads 145–155: clean book typography and adaptive grids for Tables I–VIII. */
.table-spread-page pre.table151-text,.table151-page pre.table151-text{font:16px/1.62 Georgia,serif;background:transparent;padding:0;margin:0;overflow-wrap:break-word}
.table-spread-page:not(.is-editing) pre.table151-text{white-space:normal}
.table151-page pre.table151-text,.is-editing.table-spread-page pre.table151-text,.is-editing .table-spread-page pre.table151-text{white-space:pre-wrap}
.table151-page .restored-table{margin:.2em 0 .35em}
.restored-table.statistical-table{font:clamp(11.5px,.85vw,13.5px)/1.44 Georgia,serif;margin:.55em 0 1.15em}
.table151-page .restored-table.statistical-table{margin:.2em 0 .45em}
.statistical-table .restored-row{grid-template-columns:minmax(105px,2.2fr) repeat(var(--numeric-cols),minmax(0,1fr));column-gap:6px;padding:2px 0;border-bottom:1px solid #efece2;align-items:baseline}
.statistical-table .restored-row[style="--numeric-cols:2"]{grid-template-columns:minmax(140px,2.2fr) repeat(2,minmax(56px,1fr))}
.statistical-table .restored-row[style="--numeric-cols:3"]{grid-template-columns:minmax(130px,2.2fr) repeat(3,minmax(54px,1fr))}
.statistical-table .restored-row[style="--numeric-cols:4"]{grid-template-columns:minmax(120px,1.9fr) repeat(4,minmax(56px,1fr))}
.statistical-table .restored-row[style="--numeric-cols:7"]{grid-template-columns:minmax(105px,1.75fr) repeat(7,minmax(0,1fr))}
.statistical-table .restored-row[style="--numeric-cols:8"]{grid-template-columns:minmax(110px,2.25fr) repeat(8,minmax(0,1fr))}
.statistical-table .restored-row[style="--numeric-cols:8"] .restored-cell:nth-child(6){border-left:1px solid #dcd8ca;padding-left:6px}
.statistical-table .restored-row[style="--numeric-cols:9"]{grid-template-columns:minmax(82px,1.35fr) repeat(9,minmax(0,1fr))}
.statistical-table.compact-summary-table{max-width:440px;margin:.75em auto 1.15em}
.statistical-table.has-header .restored-row:first-child{font-weight:700;border-bottom:1.5px solid #9d998b;align-items:end;padding:4px 0 5px;background:#faf8f0}
.statistical-table .restored-cell{overflow-wrap:break-word;word-break:normal;padding:2px 3px;font-variant-numeric:tabular-nums}
.fee-table .restored-cell{font-variant-numeric:tabular-nums}
.statistical-table .restored-row:not(:first-child):not(.total-row):hover{background:#f5f3e9}
.restored-row.total-row{border-top:1px solid #8c887a;border-bottom:1.5px solid #8c887a;font-weight:600;padding-top:4px;margin-top:1px;background:#faf8f1}
.restored-cell.and-cell{text-align:center;font-style:italic;font-weight:400}
.offences-table .restored-row[style="--numeric-cols:10"]{grid-template-columns:minmax(130px,2.5fr) repeat(10,minmax(0,1fr));column-gap:4px}
:not(.is-editing) .offences-table.has-header .restored-row:first-child .restored-cell:not(:first-child){writing-mode:vertical-rl;transform:rotate(180deg);text-align:left;justify-self:end;align-self:end;padding:4px 2px;line-height:1.2;max-height:170px;white-space:normal}
.table-spread-page .restored-heading{margin:1.1em 0 .45em}
.table-spread-page .circuit-heading{font-size:14px;letter-spacing:.09em;margin:1.15em 0 .35em}
.subtable-heading{font-size:15px;letter-spacing:.07em}
:not(.is-editing) .heading-indent{font-size:0}
.circuit-group-start{border-top:1px solid #dedad0;padding-top:6px}
.footnote-fee-table{font-size:12.5px;margin:.35em 0 .35em 1.2em;max-width:44em}
.transport-summary-table{max-width:38em;margin:.25em auto}
.footnote-citation{display:block;text-align:right;font-style:italic;margin-top:.25em}
.s153-page .s153-footnote{border-top:1px solid #dedad0;padding-top:.55em;margin-top:.8em}
.is-editing .restored-heading,.is-editing .footnote-citation{display:inline}
.parallel-stat-table{table-layout:auto;font-variant-numeric:tabular-nums}
.parallel-stat-table th,.parallel-stat-table td{padding:5px 7px;overflow-wrap:break-word;word-break:normal}
.parallel-stat-table th:last-child,.parallel-stat-table td:last-child{width:auto}
.parallel-stat-table .num-col{text-align:right;white-space:nowrap}
.parallel-stat-table thead th{border-bottom:1.5px solid #9d998b;background:#faf8f0;vertical-align:bottom}
.parallel-stat-table tr.total-row td{border-top:1px solid #8c887a;border-bottom:1.5px solid #8c887a;font-weight:600;background:#faf8f1}
@media(max-width:650px){.statistical-table .restored-row,.statistical-table .restored-row[style]{grid-template-columns:minmax(64px,1.9fr) repeat(var(--numeric-cols),minmax(0,1fr));column-gap:3px}.restored-table.statistical-table{font-size:10.5px}}

'''

def highlighted(text, query):
    """Escape original OCR text while safely highlighting literal matches."""
    text = corrected(text)
    probe = _replacement_probe.get()
    if probe is not None:
        probe.append(text)
    if not query:
        return escape(text)
    return ''.join('<mark>' + escape(part) + '</mark>' if i % 2 else escape(part)
                   for i, part in enumerate(re.split('(' + re.escape(query) + ')', text, flags=re.IGNORECASE)))

# Printed pagination, not sequential scan numbers. Front matter uses Roman
# numerals in the original, shown as Arabic here. Scans 050 and 051 jump
# from printed page 85 to 88; pages 86–87 are absent from this collection.
def page_labels(number):
    labels = {1: ['9'], 2: ['10', '11'], 3: ['12', '13'],
              4: ['14', '15'], 5: ['17'], 6: ['19'],
              7: ['20', '21'], 8: ['22', '1']}
    if number in labels:
        return labels[number]
    if 9 <= number <= 50:
        first = number * 2 - 16
        return [str(first), str(first + 1)]
    if number == 156:
        # Left half of the scan is blank; the index proper begins on 299.
        return ['299']
    if 51 <= number < 157:
        first = number * 2 - 14
        return [str(first), str(first + 1)]
    if number in (157, 158, 159):
        # Landscape scans of two printed pages: 300+301 … 304+305.
        first = 300 + (number - 157) * 2
        return [str(first), str(first + 1)]
    if number == 160:
        return ['306', None]
    return [None, None]

EVERYMAN_PAGE = ('<section class="book-page everyman-page" lang="en" aria-label="Everyman’s Library">'
                 '<div class="everyman-frame"><div class="everyman-name">EVERYMAN’S</div>'
                 '<div class="everyman-library">LIBRARY</div>'
                 '<div class="everyman-editor">EDITED BY ERNEST RHYS</div>'
                 '<div class="everyman-knot" aria-hidden="true">✳</div>'
                 '<div class="everyman-list">A CLASSIFIED LIST<br>OF THE FIRST 925 VOLUMES</div>'
                 '<div class="everyman-bindings">In Cloth Binding<br>In Special Library Binding<br>'
                 'Also Selected Volumes in Leather</div></div></section>')

INDEX_SPREADS = {156: (2,), 157: (2, 2), 158: (2, 2), 159: (2, 2), 160: (2,)}

INDEX_COLUMNS = {156: {0: (0,), 1: (1,)},
                 157: {0: (0,), 1: (1,), 2: (2,), 3: (3,)},
                 158: {0: (0,), 1: (1,), 2: (2,), 3: (3,)},
                 159: {0: (0,), 1: (1,), 2: (2,), 3: (3,)},
                 160: {0: (0,), 1: (1,)}}
# Printed columns per page block: scan 156 is one page with two columns, the
# landscape scans 157 and 158 hold two pages of two columns each.
INDEX_PAGE_COLUMNS = {156: ((0, 1),), 157: ((0, 1), (2, 3)), 158: ((0, 1), (2, 3)),
                      159: ((0, 1), (2, 3)), 160: ((0, 1),)}

def index_columns_html(number, block=0, query=''):
    """One editable block per printed column, one index entry per line."""
    parts = []
    for column in INDEX_PAGE_COLUMNS[number][block]:
        lines = '\n'.join(INDEX_LINES[number][column])
        parts.append('<pre class="index-column">' + highlighted(lines, query) + '</pre>')
    return ''.join(parts)

# The OCR retained the two scanned halves as separate blank-line blocks.
# Some scans are misaligned, so these boundaries remain approximate.
def page_blocks(body):
    return [block for block in re.split(r'\n\s*\n', body) if block.strip()]

TABLE_2_ROWS = [
    ('In Great Britain and Ireland, 1773–6', '10,318'),
    ('First Foreign Journey, 1775', '1,400'),
    ('Second Ditto, 1776', '1,700'),
    ('Third Ditto, 1778', '4,636'),
    ('In Great Britain and Ireland, 1779', '6,490'),
    ('Fourth Foreign Journey, 1781', '4,465'),
    ('In Great Britain and Ireland, 1782', '8,165'),
    ('Fifth Foreign Journey, 1783', '3,304'),
    ('To Ireland', '715'), ('To Worcester', '238'),
    ('To Hertford, Chelmsford, and Warrington', '602'),
    ('Total', '42,033'),
]

def render_table_2(query):
    rows = ''.join('<tr><td>' + highlighted(name, query) + '</td><td>' + highlighted(miles, query) + '</td></tr>' for name, miles in TABLE_2_ROWS)
    return ('<div class="table-wrap"><table class="book-table"><caption>An Account of the Number of Miles Travelled on the Reform of Prisons</caption>'
            '<thead><tr><th scope="col">Journeys</th><th scope="col">Miles</th></tr></thead><tbody>' + rows + '</tbody></table></div>')

# Recognise only headings clearly separated on their own OCR lines. Do not
# guess a heading from prose. OCR output remains available in the source TXT.
HEADING_REPAIRS = {
    "EDITOR'SINTRODUCTION": "EDITOR'S INTRODUCTION",
    "EDITOR'SNOTE": "EDITOR'S NOTE",
    "PROPOSEDIMPROVEMENTS": "PROPOSED IMPROVEMENTS",
    "VIEWOFDISTRESS INPRISONS": "VIEW OF DISTRESS IN PRISONS",
    "VIEWOF DISTRESS IN PRISONS": "VIEW OF DISTRESS IN PRISONS",
    "VIEW OF DISTRESSIN PRISONS": "VIEW OF DISTRESS IN PRISONS",
    "VIEW OF DISTRESS INPRISONS": "VIEW OF DISTRESS IN PRISONS",
    "BAD CUSTOMSINPRISONS": "BAD CUSTOMS IN PRISONS",
    "ANACCOUNTOFFOREIGNPRISONS": "AN ACCOUNT OF FOREIGN PRISONS",
    "ANACCOUNT OF FOREIGN PRISONS": "AN ACCOUNT OF FOREIGN PRISONS",
    "BADCUSTOMSINPRISONS": "BAD CUSTOMS IN PRISONS",
    "SECTION1I": "SECTION 2",
    "TABLEI": "TABLE 1",
}

def heading_line(line):
    text = line.strip()
    text = re.sub(r'^\d{1,3}\s*', '', text)
    text = re.sub(r'\s+\d{1,3}$', '', text)
    # A single roman numeral is a page number, never a heading.
    if re.fullmatch(r'[ivxlcdm]+', text, re.I):
        return None
    letters = [c for c in text if c.isalpha()]
    if not letters or len(text) > 70 or len(letters) < 4:
        return None
    if sum(c.isupper() for c in letters) / len(letters) < .9:
        return None
    if text.endswith(('.', ',', ':', ';')):
        return None
    section = re.fullmatch(r'SECTION\s*([IVX]+)', text, re.I)
    if section:
        roman = section.group(1).upper()
        values = {'I': 1, 'II': 2, 'III': 3, 'IV': 4, 'V': 5, 'VI': 6}
        if roman in values:
            return 'SECTION ' + str(values[roman])
    return HEADING_REPAIRS.get(text, text)

def extract_page_headings(block):
    lines = block.splitlines()
    headings = []
    # Only inspect the beginning of a page; do not strip numbers from prose.
    while lines and len(headings) < 3:
        line = lines[0].strip()
        if not line:
            lines.pop(0)
            continue
        if re.fullmatch(r'(?:[ivxlcdm]+|\d{1,3}|I[O0-9]{1,2})', line, re.I):
            lines.pop(0)
            continue
        heading = heading_line(line)
        if heading is None:
            break
        headings.append(heading)
        lines.pop(0)
    return headings, lines

def prose_html(lines, query):
    # OCR does not preserve indentation: only infer breaks at safe sentence
    # boundaries rather than presenting a whole page as one long paragraph.
    chunks, current = [], []
    for line in lines:
        line = line.strip()
        if not line:
            if current:
                chunks.append(' '.join(current)); current = []
            continue
        if current and re.search(r'[.!?][”"\']?$', current[-1]) and re.match(r'^[A-Z][a-z]', line):
            chunks.append(' '.join(current)); current = []
        current.append(line)
    if current:
        chunks.append(' '.join(current))
    return ''.join('<p>' + highlighted(chunk, query) + '</p>' for chunk in chunks)

BURKE_QUOTE = ("I cannot name this gentleman without remarking that his labours and writings have done much to open the eyes and hearts of all mankind. He has visited all Europe—not to survey the sumptuousness of palaces, or the stateliness of temples; not to make accurate measurements of the remains of ancient grandeur, nor to form a scale of the curiosity of modern art; not to collect medals or collate manuscripts—but to dive into the depths of dungeons and plunge into the infection of hospitals; to survey the mansions of sorrow and pain; to take the gauge and measure of misery, depression, and contempt; to remember the forgotten, to attend to the neglected, to visit the forsaken, and compare and collate the miseries of all men in all countries. His plan is original; and it is full of genius as it is of humanity.")

def render_block(lines, number, position, query):
    if number == 1 and lines and lines[-1].strip().lower() == 'ix':
        lines = lines[:-1]
    text = '\n'.join(lines)
    if number == 3 and position == 0:
        # The centred epitaph was transcribed against the original scan.
        start = text.find('JOHNHOWARD\nWHOEVER THOU ART,THOU STANDEST AT\nTHE TOMB OF THY FRIEND\n1790')
        if start != -1:
            end = start + len('JOHNHOWARD\nWHOEVER THOU ART,THOU STANDEST AT\nTHE TOMB OF THY FRIEND\n1790')
            epitaph = ('<div class="epitaph" aria-label="Epitaph on John Howard’s tomb">'
                       '<div class="epitaph-name">' + highlighted('JOHN HOWARD', query) + '</div>'
                       '<div class="epitaph-inscription">' + highlighted('WHOEVER THOU ART, THOU STANDEST AT', query) + '<br>' + highlighted('THE TOMB OF THY FRIEND', query) + '</div>'
                       '<div class="epitaph-year">1790</div></div>')
            return prose_html(text[:start].splitlines(), query) + epitaph + prose_html(text[end:].splitlines(), query)
    if number == 3 and position == 1:
        # The indented quotation from Burke is distinguished from the editor's prose.
        start = text.find('Icannotname thisgentlemanwithoutremarking')
        end = text.find('IfthesoleinterestofTheStateofthePrisons', start)
        if start != -1 and end != -1:

            return prose_html(text[:start].splitlines(), query) + '<blockquote class="book-quotation"><p>' + highlighted(BURKE_QUOTE, query) + '</p></blockquote>' + prose_html(text[end:].splitlines(), query)
    if number == 2 and position == 1:
        start = text.find('ANACCOUNT OF THENUMBEROFMILESTRAVELLEDONTHEREFORM')
        end = text.find('To God alonebe allpraisel', start)
        if start != -1 and end != -1:
            before, after = text[:start].strip(), text[end:].strip()
            return prose_html(before.splitlines(), query) + render_table_2(query) + prose_html(after.splitlines(), query)
    if number in INDEX_LINES and position < len(INDEX_PAGE_COLUMNS[number]):
        return index_columns_html(number, position, query)
    if 145 <= number <= 153:
        return ('<p class="table-warning">Табличная разметка OCR утрачена; строки приведены без восстановления ячеек. Сверяйте со сканом.</p>'
                '<pre class="ocr-table">' + highlighted(text, query) + '</pre>')
    return prose_html(lines, query)

def render_pages(number, body, query):
    blocks = page_blocks(body)
    if not blocks:
        return '<div class="book-spread"><div class="book-page"><p>На этом развороте текст не распознан.</p></div></div>'
    labels = page_labels(number)
    out = []
    # These scans have a blank left page and a printed page on the right.
    if number in (1, 5, 6, 156, 161) and len(blocks) == 1:
        # These titles are verified from the opening pages; do not invent
        # chapter titles for unnumbered publisher or end-matter pages.
        opening_titles = {1: "Editor's Introduction", 5: "Editor's Note", 6: "Introduction"}
        if number in opening_titles:
            title = escape(opening_titles[number])
            out.append('<section class="book-page chapter-cover" lang="en" aria-label="' + title + '"><div class="cover-kicker">The State of the Prisons</div><hr class="cover-rule"><h3 class="cover-title">' + title + '</h3><div class="cover-author">John Howard</div></section>')
        else:
            out.append('<div class="book-page blank" aria-hidden="true"></div>')
    for i, block in enumerate(blocks):
        if number == 160 and i == 1:
            # The right half of this scan is the Everyman's Library title page;
            # its OCR interleaved with the index, so the title is typeset instead.
            out.append(EVERYMAN_PAGE)
            continue
        label = labels[i] if i < len(labels) else None
        label_text = label if label else '—'
        headings, lines = extract_page_headings(block)
        running = headings[0] if headings else ''
        # Section openings are displayed as chapter titles, not running heads.
        titles = headings[1:] if not running.startswith('SECTION ') else headings
        if running.startswith('SECTION '):
            running = ''
        title_html = ''.join('<h3 class="chapter-heading">' + highlighted(title, query) + '</h3>' for title in titles)
        page_class = 'book-page'
        if number == 165:
            page_class += ' publisher-page' if i == 0 else ' publisher-blank'
        elif number == 161:
            page_class += ' epigraph-page'
        elif number == 163:
            page_class += ' biography-page' if i == 0 else ' title-page'
        out.append('<article class="' + page_class + '" lang="en"><header class="running-head"><span class="running-title">' + highlighted(running, query) + '</span><span class="running-page" aria-label="Страница ' + escape(label_text) + '">' + escape(label_text) + '</span></header>' + title_html + render_block(lines, number, i, query) + '</article>')
    return '<div class="book-spread">' + ''.join(out) + '</div>'

@lru_cache(maxsize=1)
def _active_git_branch():
    try:
        head = (ROOT / '.git' / 'HEAD').read_text(encoding='utf-8').strip()
        if head.startswith('ref: refs/heads/'):
            return head[len('ref: refs/heads/'):]
    except Exception:
        pass
    return 'main'


def shell(content, number=1, query='', active='reader'):
    branch_name = SYNC.branch if SYNC and getattr(SYNC, 'branch', '') else _active_git_branch()
    gh_base = f'https://github.com/zebestgsm/Govard_book/raw/{quote(branch_name, safe="/-")}'
    gh_epub_url = f'{gh_base}/John_Howard_The_State_of_the_Prisons_EN.epub'
    gh_docx_url = f'{gh_base}/John_Howard_The_State_of_the_Prisons_EN_A4.docx'
    options = ''.join(f'<option value="{i}"' + (' selected' if i == number else '') + f'>Разворот {i:03}' + (' — ' + escape(scan_dropdown_label(i)) if scan_dropdown_label(i) else '') + '</option>' for i in range(1, len(PAGES) + 1))
    return f'''<!doctype html><html lang="ru"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1"><title>The State of the Prisons — электронная книга</title><style>{STYLE}</style></head><body id="top">
<header class="header"><a href="/" class="logo"><i>✳</i> Howard Archive</a><span class="header-note">ЦИФРОВАЯ КОЛЛЕКЦИЯ &nbsp; / &nbsp; JOHN HOWARD</span><span id="sync-status" role="status" style="font:12px Arial,sans-serif;margin-left:auto">GitHub: проверка сохранения…</span></header>
<div class="layout"><aside class="sidebar"><span class="eyebrow">Электронная книга</span><h1>The State of<br>the Prisons</h1><div class="author">John Howard</div><hr class="divider"><div class="sidebar-links"><a class="{'current' if active == 'reader' else ''}" href="/spread/{number}">◧ &nbsp; Читать книгу</a><a class="{'current' if active == 'parallel' else ''}" href="/parallel/{number}">◫ &nbsp; Читалка 2.0</a><a class="{'current' if active == 'search' else ''}" href="/search">⌕ &nbsp; Поиск по книге</a><a class="{'current' if active == 'quality' else ''}" href="/quality">⚠ &nbsp; Проверка сканов</a><a class="{'current' if active == 'followup' else ''}" href="/followup">✎ &nbsp; Требуют доработки</a><a id="epub-download-link" href="/export/epub" target="_blank" rel="noopener">⬇ &nbsp; Скачать EPUB</a><a id="docx-download-link" href="/export/docx" target="_blank" rel="noopener">🖨 &nbsp; Скачать DOCX (A4)</a></div><hr class="divider"><form action="/search" method="get"><label class="label" for="query">Поиск по тексту</label><input class="input" id="query" name="q" type="search" placeholder="Слово в книге или переводе…" value="{escape(query, quote=True)}" maxlength="200"><button class="button primary" type="submit">Найти</button></form><hr class="divider"><form action="/go" method="get"><label class="label" for="spread">Перейти к развороту</label><select id="spread" name="spread">{options}</select><button class="button" type="submit">Открыть</button></form><p class="small">Каждый разворот соответствует одному исходному PDF-файлу.</p></aside><main class="content"><div id="epub-iframe-helper" hidden style="background:#eef4ec;border:1px solid #8fa389;border-radius:8px;padding:14px 16px;margin-bottom:18px;font:13px/1.55 Arial,sans-serif"><div style="display:flex;justify-content:space-between;align-items:center;gap:12px;margin-bottom:8px"><strong id="epub-helper-title">⬇ Прямая ссылка на скачивание</strong><button type="button" class="button" id="epub-helper-close" style="padding:4px 9px">✕</button></div><p style="margin:0 0 8px;color:#3b3b35">Если загрузка не началась автоматически, скопируйте прямую ссылку ниже и вставьте её в адресную строку новой вкладки браузера:</p><div style="display:flex;gap:8px;flex-wrap:wrap;align-items:center"><input id="epub-direct-url" class="input" type="text" readonly style="flex:1;min-width:240px;font-family:monospace;font-size:12px;padding:8px 10px" value="{escape(gh_epub_url, quote=True)}"><button type="button" class="button primary" id="epub-copy-url">Скопировать ссылку</button></div></div>{content}</main></div><script>
(function(){{const el=document.getElementById('sync-status'); async function update(){{try{{const r=await fetch('/api/sync-status',{{cache:'no-store'}});const d=await r.json();el.textContent=({{saved:'GitHub: сохранено',pending:'GitHub: ожидает сохранения',syncing:'GitHub: сохранение…',error:'GitHub: ошибка отправки, повторяем',disabled:'GitHub: автосохранение не включено'}})[d.state]||'GitHub: состояние неизвестно';el.style.color=d.state==='error'?'#a22':'';}}catch(e){{el.textContent='GitHub: нет связи с читалкой';el.style.color='#a22';}}}}update();setInterval(update,3000);
const dl=document.getElementById('epub-download-link'),dlDocx=document.getElementById('docx-download-link'),box=document.getElementById('epub-iframe-helper'),ttl=document.getElementById('epub-helper-title'),inp=document.getElementById('epub-direct-url'),cp=document.getElementById('epub-copy-url'),cl=document.getElementById('epub-helper-close');
const ghUrl={json.dumps(gh_epub_url)},ghDocxUrl={json.dumps(gh_docx_url)};
let inFrame=false;try{{inFrame=window.self!==window.top;}}catch(_e){{inFrame=true;}}
if(dl){{if(inFrame)dl.href=ghUrl;dl.addEventListener('click',function(){{if(inFrame&&box&&inp){{if(ttl)ttl.textContent='⬇ Прямая ссылка на скачивание EPUB';inp.value=ghUrl;box.hidden=false;}}}});}}
if(dlDocx){{if(inFrame)dlDocx.href=ghDocxUrl;dlDocx.addEventListener('click',function(){{if(inFrame&&box&&inp){{if(ttl)ttl.textContent='🖨 Прямая ссылка на скачивание DOCX (A4)';inp.value=ghDocxUrl;box.hidden=false;}}}});}}
if(cp&&inp)cp.addEventListener('click',async function(){{inp.focus();inp.select();let ok=false;try{{ok=document.execCommand('copy');}}catch(_e){{}}if(!ok&&navigator.clipboard){{try{{await navigator.clipboard.writeText(inp.value);ok=true;}}catch(_e){{}}}}cp.textContent=ok?'✓ Скопировано!':'Выделите и нажмите Ctrl+C';setTimeout(()=>{{cp.textContent='Скопировать ссылку';}},2500);}});
if(cl&&box)cl.addEventListener('click',function(){{box.hidden=true;}});}})();
</script></body></html>'''

def segment_state(number, edits=None, query='', rules=None):
    # Caller holds _CORRECTIONS_LOCK for a consistent snapshot.
    if rules is None:
        rules = load_corrections().get(str(number), [])
    saved = edits if edits is not None else inline_editor.load_edits()
    spread = saved['spreads'].get(str(number), {})
    token = _current_corrections.set(rules)
    try:
        base = render_pages(number, PAGES[number - 1][1], '')
        if 1 <= number <= 4 or 7 <= number <= 143 or number in (68, 79, 88, 90, 91, 95, 106, 107, 112, 119, 144):
            base = base.replace('<article class="book-page"', '<article class="book-page verified-prose-page spread-' + str(number) + '"')
        if number in INDEX_LINES:
            # The OCR ran the columns together; these pages were transcribed
            # line by line from the scans (see verified_index.py).
            base = base.replace('<article class="book-page"', '<article class="book-page verified-prose-page searchable-page spread-' + str(number) + '"')
            base = base.replace('<div class="book-spread">', '<div class="book-spread index-spread">', 1)
            if number == 156:
                # The left half of this scan is blank; the index starts on 299.
                base = base.replace('<div class="book-spread index-spread">',
                                    '<div class="book-spread index-spread single-page-spread">', 1)
        if number in (145, 146, 147, 148, 149, 150):
            base = base.replace('<div class="book-spread">', '<div class="book-spread wide-table-spread">', 1)
            base = base.replace('<article class="book-page"', '<article class="book-page table-spread-page verified-prose-page spread-' + str(number) + '"')
            # Both pages now have restored, scan-checked cells, not raw OCR.
            base = base.replace('<p class="table-warning">Табличная разметка OCR утрачена; строки приведены без восстановления ячеек. Сверяйте со сканом.</p>', '')
            base = base.replace('<pre class="ocr-table">', '<pre class="table151-text">')
        if number in (5, 6):
            base = base.replace('<article class="book-page"', '<article class="book-page chapter-start-page spread-' + str(number) + '"', 1)
            base = base.replace('</article></div>', '<div class="chapter-start-number">' + ('17' if number == 5 else '19') + '</div></article></div>', 1)
        if number == 162:
            base = base.replace('<article class="book-page"', '<article class="book-page s162-front"', 1)
            base = base.replace('<article class="book-page"', '<article class="book-page s162-title-page"', 1)
        if number == 164:
            base = base.replace('<article class="book-page"', '<article class="book-page s164-publisher"', 1)
            base = base.replace('<article class="book-page"', '<article class="book-page s164-contents"', 1)
            base = base.replace('</p></article></div>', '</p><div class="s164-page-number">7</div></article></div>', 1)
        if number in (154, 155):
            base = base.replace('<article class="book-page"', '<article class="book-page verified-prose-page spread-' + str(number) + '"')
            base = base.replace('<p class="table-warning">Табличная разметка OCR утрачена; строки приведены без восстановления ячеек. Сверяйте со сканом.</p>', '')
        if number in (151, 152):
            base = base.replace('<div class="book-spread">', '<div class="book-spread wide-table-spread">', 1)
            base = base.replace('<article class="book-page"', '<article class="book-page table151-page verified-prose-page spread-' + str(number) + '"')
            base = base.replace('<p class="table-warning">Табличная разметка OCR утрачена; строки приведены без восстановления ячеек. Сверяйте со сканом.</p>', '')
            base = base.replace('<pre class="ocr-table">', '<pre class="table151-text">')
        if number == 153:
            # The scan contains prose and notes, not a table. Keep the
            # original OCR blocks in place for stable editing segment IDs.
            base = base.replace('<article class="book-page"', '<article class="book-page s153-page"', 1)
            base = base.replace('<article class="book-page"', '<article class="book-page s153-page s153-notes-page"', 1)
            base = base.replace('<p class="table-warning">Табличная разметка OCR утрачена; строки приведены без восстановления ячеек. Сверяйте со сканом.</p>', '')
            base = base.replace('<pre class="ocr-table">', '<pre class="s153-text">')
            # Page number 293 is at the foot of the original notes page.
            base = base.replace('</pre></article></div>', '</pre><div class="s153-page-number" aria-label="Страница 293">293</div></article></div>')

    finally:
        _current_corrections.reset(token)
    rendered, segments = inline_editor.render_segments(base, spread.get('segments', {}), query, number)
    if number in (113, 114):
        # The left running head was merged into the OCR paragraph.
        title = 'OXFORDSHIRE' if number == 113 else 'WORCESTERSHIRE'
        rendered = rendered.replace('<span class="running-title"></span>', '<span class="running-title">' + inline_editor.highlight(title, query) + '</span>', 1)
    if number == 18:
        # The first running head is present in the scan but lost by OCR.
        rendered = rendered.replace('<span class="running-title"></span>', '<span class="running-title">' + inline_editor.highlight('PROPOSED IMPROVEMENTS', query) + '</span>', 1)
    if number in (72, 73, 75, 76):
        # The right-page running head was merged into OCR prose.
        rendered = rendered.replace('<span class="running-title"></span>', '<span class="running-title">' + inline_editor.highlight('FRANCE', query) + '</span>', 1)
    if number == 77:
        rendered = rendered.replace('<span class="running-title"></span>', '<span class="running-title">' + inline_editor.highlight('TURKEY', query) + '</span>', 1)
    if number == 14:
        # Both printed running heads were lost by OCR. Add them after segment
        # numbering so existing edits and history retain their stable IDs.
        rendered = rendered.replace('<span class="running-title"></span>', '<span class="running-title">' + inline_editor.highlight('BAD CUSTOMS IN PRISONS', query) + '</span>')
    return rendered, segments

def history_review_token(entry):
    return sha256(json.dumps(entry, sort_keys=True, ensure_ascii=False).encode('utf-8')).hexdigest()


def history_page(number, message=''):
    with _CORRECTIONS_LOCK:
        saved = inline_editor.load_edits()
        _, segments = segment_state(number, saved)
        entries = saved['spreads'].get(str(number), {}).get('history', [])
    blocks = []
    for i in reversed(range(len(entries))):
        entry = entries[i]
        seg, before, after = entry['id'], entry['before'], entry['after']
        current = segments.get(seg)
        if current == after:
            action = f'<form method="post" action="/restore/{number}"><input type="hidden" name="index" value="{i}"><button type="submit" class="button">Вернуть предыдущий текст</button></form>'
        else:
            action = '<span class="small">Для этого фрагмента есть более новые изменения.</span>'
        kind = {'restore': 'Восстановление', 'scan-verified': 'Сверено со сканом'}.get(entry.get('kind'), 'Изменение')
        decision = entry.get('review_decision', 'pending')
        labels = {'pending': 'Ожидает вашего решения', 'accepted': 'Вы приняли', 'rejected': 'Отклонено — требуется продолжить исправление'}
        decision_label = labels.get(decision, 'Неизвестная отметка')
        token = history_review_token(entry)
        choices = [('accepted', 'Принять'), ('rejected', 'Отклонить — доработать'), ('pending', 'Вернуть на рассмотрение')]
        buttons = ''.join(f'<button type="submit" class="button" name="decision" value="{value}"' + (' disabled aria-pressed="true"' if decision == value else '') + f'>{label}</button>' for value, label in choices)
        review = f'<div class="history-review"><p class="small" role="status">Решение: <strong>{decision_label}</strong></p><form method="post" action="/history-review/{number}"><input type="hidden" name="index" value="{i}"><input type="hidden" name="review_token" value="{token}">{buttons}</form></div>'
        blocks.append(f'<section class="editor-card history-item" id="history-{i}"><div class="heading-row"><div><span class="eyebrow">{kind}</span><p>{escape(entry["time"])} · {escape(seg)}</p></div>{action}</div><div class="history-values"><div class="history-text"><strong>Было</strong>{escape(before)}</div><div class="history-text"><strong>Стало</strong>{escape(after)}</div></div>{review}</section>')
    items = ''.join(blocks) or '<div class="empty">Пока нет изменений, сделанных прямо в тексте.</div>'
    notice = '<p class="editor-message">' + escape(message) + '</p>' if message else ''
    content = f'<div class="editor"><div class="heading-row"><div><span class="eyebrow">История правок</span><h2>Разворот {number:03}</h2><p>Здесь сохранены предыдущие и новые варианты каждого изменённого фрагмента. Время указано в UTC. Отклонённое исправление остаётся в списке для доработки, пока вы не измените отметку. Решение не меняет текст; для отмены используйте отдельную кнопку восстановления.</p></div><a class="button" href="/spread/{number}">← К чтению</a></div>{notice}{items}<p class="notice">Ранние замены слов хранятся отдельно. <a href="/edit/{number}"><u>Посмотреть прежние замены</u></a>.</p></div>'
    return shell(content, number)


def spread_review_panel(number):
    with _CORRECTIONS_LOCK:
        data = inline_editor.load_edits()
        review = data['spreads'].get(str(number), {}).get('spread_review', {})
    state = review.get('state', 'unreviewed')
    labels = {'unreviewed': 'Решение ещё не поставлено', 'working': 'Сверка в работе',
              'ready': 'Сверка завершена — ожидает вашего решения',
              'accepted': 'Вы приняли исправления', 'needs_work': 'Требует продолжения исправлений',
              'restored': 'Возвращён текст до последней сверки'}
    token = history_review_token(review)
    actions = [('accept', 'Принять', state == 'working'),
               ('needs_work', 'Доработать', state == 'working'),
               ('restore', 'Вернуть предыдущее', not (isinstance(review.get('before'), dict) and isinstance(review.get('after'), dict) and state in ('ready', 'accepted', 'needs_work')))]
    buttons = ''.join(f'<button class="button" type="submit" name="action" value="{action}"' + (' disabled' if disabled else '') + (' onclick="return confirm(&quot;Вернуть текст до последней сверки?&quot;)"' if action == 'restore' else '') + f'>{label}</button>' for action, label, disabled in actions)
    workflow_action = ('finish', 'Завершить сверку') if state == 'working' else ('start', 'Начать новую сверку')
    return (f'<section class="spread-review" id="spread-review"><strong>Решение по развороту</strong>'
            f'<span role="status">{escape(labels.get(state, "Неизвестный статус"))}</span>'
            f'<form method="post" action="/spread-review/{number}"><input type="hidden" name="token" value="{token}">{buttons}</form>'
            '<p class="small">«Доработать» добавляет разворот в список для продолжения работы. '
            '«Вернуть предыдущее» восстанавливает текст до последней сверки, если снимок был сохранён и исправленные фрагменты с тех пор не менялись. Решения не меняют перевод или скан.</p>'
            f'<details><summary>Управление сверкой</summary><form method="post" action="/spread-review/{number}">'
            f'<input type="hidden" name="token" value="{token}"><button class="button" type="submit" name="action" value="{workflow_action[0]}">{workflow_action[1]}</button></form>'
            '<p class="small">Перед работой сохраняется снимок текста; после завершения сверки появляется возможность вернуть его. Для прежних сверок снимок автоматически не создаётся.</p></details></section>')


def followup_page():
    with _CORRECTIONS_LOCK:
        saved = inline_editor.load_edits()
    items = []
    for number in range(1, len(PAGES) + 1):
        review = saved['spreads'].get(str(number), {}).get('spread_review', {})
        if review.get('state') == 'needs_work':
            items.append(f'<div class="result"><strong>Разворот {number:03} · требуется доработка</strong><p>Вы попросили продолжить сверку разворота.</p><a class="button" href="/spread/{number}#spread-review">Открыть разворот</a></div>')
        entries = saved['spreads'].get(str(number), {}).get('history', [])
        for index, entry in enumerate(entries):
            if entry.get('review_decision') != 'rejected':
                continue
            segment = escape(str(entry.get('id', '')))
            excerpt = escape(' '.join(entry.get('after', '').split())[:180])
            items.append(f'<div class="result"><strong>Разворот {number:03} · {segment}</strong><p>{excerpt}</p><div class="top-actions"><a class="button" href="/history/{number}#history-{index}">К решению</a><a class="button" href="/spread/{number}">Открыть разворот</a></div></div>')
    body = ''.join(items) or '<div class="empty">Пока нет исправлений, отмеченных для доработки.</div>'
    content = ('<div class="results"><span class="eyebrow">Ваши решения</span><h2>Требуют доработки</h2>'
               '<p class="notice">Здесь собраны правки, которые вы отклонили. Продолжите исправление на развороте, затем измените отметку у соответствующей записи в истории. Новая правка не снимает её автоматически.</p>' + body + '</div>')
    return shell(content, active='followup')


def _reader_page(number, query=''):
    filename, body = PAGES[number-1]
    paragraphs, _ = segment_state(number, query=query)
    suffix = '?q=' + quote(query) if query else ''
    prev = f'<a class="button" href="/spread/{number-1}{suffix}">← Назад</a>' if number > 1 else '<span class="button disabled">← Назад</span>'
    next_ = f'<a class="button" href="/spread/{number+1}{suffix}">Вперёд →</a>' if number < len(PAGES) else '<span class="button disabled">Вперёд →</span>'
    scan = '/' + filename
    image_url = scan_url(number)
    quality_note = quality_description(number) if quality_label(number) else None
    badge = '<div class="quality-badge">' + escape(quality_label(number)) + ': ' + escape(quality_note) + '</div>' if quality_note else ''
    replacement = replacement_path(number).exists()
    controls = []
    for kind, issues, name in (('scan', SCAN_ISSUES, 'скана'), ('ocr', OCR_ISSUES, 'OCR')):
        if number not in issues:
            continue
        is_dismissed = number in dismissed_issues()[kind]
        action = ('restore-scan-mark' if kind == 'scan' else 'restore-ocr') if is_dismissed else 'dismiss-' + kind
        text = ('Вернуть пометку ' if is_dismissed else 'Снять пометку ') + name
        status = ('Пометка снята вами.' if is_dismissed else
                  ('Исходный скан повёрнут; загруженная замена не оценена.' if kind == 'scan' and replacement else ''))
        controls.append(f'<form method="post" action="/scan-action/{number}"><input type="hidden" name="action" value="{action}"><button class="button" type="submit">{text}</button><span class="small"> {status}</span></form>')
    issue_control = ''.join(controls)
    page_notice = table_one_audit_html() if number == 147 else ''
    if number in (50, 51):
        page_notice += '<p class="notice" style="padding:0 20px">Между разворотами 50 и 51 в предоставленных сканах отсутствуют печатные страницы 86–87. Их текст не подменялся другим изданием.</p>'
    if number == 18:
        page_notice += '<p class="notice" style="padding:0 20px">Жирным отмечены слова, которые пересекает искажённая полоса скана на странице 20, для сравнения. Выделение не означает, что каждое слово было изменено или прочитано неуверенно.</p>'
    if number in (151, 152):
        page_notice += '<p class="scan-fallback">Таблицы и примечания этой страницы восстановлены по скану; примечания 1 и 2 к таблице V напечатаны мелким шрифтом.</p>' if number == 151 else ''
    if number in (154, 155):
        page_notice += '<p class="scan-fallback">Редакторские примечания сверены со сканом; названия примечаний и ссылки на страницы напечатаны по центру, как в книге. На скане 154 колонки перепутаны распознаванием — текст восстановлен в печатном порядке.</p>'
    if number in (156, 157, 158, 159, 160):
        page_notice += ('<p class="scan-fallback">Индекс сверен со сканом построчно; столбцы восстановлены в печатном порядке. '
                        'Дефис в конце строки оставлен как в книге: слово продолжается в следующем столбце. '
                        'Напечатано «Knoot» и «Leeuwarcen» — в основном тексте Говард пишет «knout» и «Leeuwarden».</p>')
    if number == 160:
        page_notice += ('<p class="scan-fallback">Правая половина скана — титул серии Everyman’s Library '
                        '(издательство); он набран заново, потому что распознавание перепутало его с индексом.</p>')
    if number == 147:
        page_notice += '<p class="scan-fallback">На странице 281 итоги таблицы за 1782 год напечатаны как 194, 12, 90 и 125, хотя сумма приведённых выше строк — 92, 8, 27 и 21. Сохранены числа оригинала.</p>'
    if number == 146:
        page_notice += '<p class="scan-fallback">На странице 278 в итоге столбца мелких правонарушителей за 1779 год напечатано 262, хотя сумма строк равна 282. Оставлено значение из книги.</p>'
    page_notice += ('<p class="scan-fallback">В таблице VIII за 1782–1783 в оригинале напечатано 49, хотя сумма чисел строки — 59; итог столбца 467 также не сходится с ним. Оставлено значение из книги.</p>' if number == 152 else '')
    text_status = ('ENGLISH · сверено' if number in VERIFIED_SPREADS else ('ENGLISH · пометка OCR снята' if number in dismissed_issues()['ocr'] else 'ENGLISH · ☑ OCR'))
    text_note = ('Базовый текст разворота вычитан по скану; отдельные ошибки всё ещё возможны. Ваши сохранённые правки имеют приоритет.' if number in VERIFIED_SPREADS else ('Пометка OCR снята вами; базовый текст получен автоматическим распознаванием.' if number in dismissed_issues()['ocr'] else 'Текст получен автоматическим распознаванием и не вычитан полностью: возможны слитные слова, ошибки и неточности в сносках.'))
    source_label = 'Загруженный вами скан' if replacement else 'Оригинальный скан для сверки'
    source_note = ('Показана замена. Исходный PDF и OCR не изменены; распознавание и его подсказки относятся к исходному скану.' if replacement else 'Загрузите целый разворот одним файлом; исходный PDF сохранится. OCR автоматически не пересчитывается.')
    restore_scan = f'<form method="post" action="/scan-action/{number}" onsubmit="return confirm(&quot;Вернуть исходный скан? Загруженная замена будет удалена.&quot;)"><input type="hidden" name="action" value="restore-scan"><button class="button" type="submit">Вернуть исходный скан</button></form>' if replacement else ''
    upload_confirm = ' onsubmit="return confirm(&quot;Заменить уже загруженный скан? Предыдущая замена будет удалена.&quot;)"' if replacement else ''
    scan_controls = f'<div class="scan-controls"><details><summary class="button">Заменить скан</summary><form action="/scan-upload/{number}" method="post" enctype="multipart/form-data"{upload_confirm}><label for="scan-file-{number}">Файл целого разворота: JPG, PNG или одностраничный PDF, до 20 МБ</label><input id="scan-file-{number}" name="scan" type="file" accept="image/jpeg,image/png,application/pdf,.jpg,.jpeg,.png,.pdf" required><button class="button primary" type="submit">Загрузить скан</button></form></details>{restore_scan}{issue_control}<p class="small">{source_note}</p></div>'
    pilot_link = f'<a class="button" href="/review/{number}">Проверка OCR</a>' if has_review(number) else ''
    omissions_link = f'<a class="button" href="/omissions/{number}">Возможные пропуски</a>'
    translation_panel = translation.panel(number, query, english_verified=number in VERIFIED_SPREADS)
    spread_decision = spread_review_panel(number)
    content = f'''<div class="heading-row"><div><span class="eyebrow">Режим чтения</span><h2>Книжный разворот</h2><p>Читайте разворот слева и сверяйте его со сканом справа.</p>{badge}</div><div class="top-actions edit-actions"><button type="button" id="edit-toggle" class="button primary">✎ Редактировать текст</button><button type="button" id="edit-save" class="button primary" hidden>Сохранить</button><button type="button" id="edit-cancel" class="button" hidden>Отмена</button><button type="button" id="edit-merge" class="button" hidden title="Соединить абзац с соседним (курсор в тексте)">⇔ Соединить абзац</button><button type="button" id="edit-split" class="button" hidden title="Разбить абзац в месте курсора">⇕ Разбить абзац</button><a class="button" href="/history/{number}">История правок</a>{pilot_link}{omissions_link}<a class="button" href="#translation">Русский перевод</a><a class="button" href="#original-scan">К скану</a><a class="button" href="{scan}" target="_blank" rel="noopener">Открыть PDF ↗</a></div></div>
<nav class="nav" aria-label="Перелистывание"><div class="nav-group">{prev}{next_}</div><span class="muted">Разворот {number:03} / {len(PAGES)}</span></nav>
{spread_decision}<p id="edit-status" class="edit-status" role="status" aria-live="polite" hidden></p><noscript><p class="notice">Для редактирования прямо в тексте включите JavaScript или используйте <a href="/edit/{number}"><u>замену слов</u></a>.</p></noscript><div class="reader"><section class="panel"><div class="panel-header"><span class="panel-title">Распознанный текст</span><span class="panel-subtitle">{text_status}</span></div><div class="text-size-tools" id="text-size-tools" role="group" aria-label="Размер распознанного текста" hidden><span>Размер текста</span><button class="button" type="button" id="text-size-down" aria-label="Уменьшить размер текста">А−</button><output id="text-size-value" aria-live="polite">100%</output><button class="button" type="button" id="text-size-up" aria-label="Увеличить размер текста">А+</button><button class="button" type="button" id="text-size-reset">Обычный</button></div>{page_notice}<div class="book-text" id="editable-book" data-spread="{number}" lang="en">{paragraphs}</div></section><section class="panel scan-panel" id="original-scan"><div class="panel-header"><span class="panel-title">{source_label}</span><span class="panel-subtitle">{escape(filename) if not replacement else "замена"}</span></div><div class="scan-zoom-toolbar" id="scan-zoom-toolbar" role="group" aria-label="Масштаб скана" hidden><button class="button" type="button" id="scan-zoom-out" aria-label="Уменьшить скан">−</button><output id="scan-zoom-level" aria-live="polite">100%</output><button class="button" type="button" id="scan-zoom-in" aria-label="Увеличить скан">+</button><button class="button" type="button" id="scan-zoom-reset">По ширине</button><span class="scan-zoom-hint">Прокручивайте увеличенный скан</span></div><div class="scan-wrap scan-zoom-viewport" id="scan-zoom-viewport" tabindex="0" aria-label="Скан: прокручиваемая область"><a id="scan-zoom-link" href="{image_url}&amp;detail=1" target="_blank" rel="noopener" title="Открыть скан на весь экран рабочей области"><img class="scan-frame scan-zoom-image" id="scan-zoom-image" src="{image_url}" data-detail-src="{image_url}&amp;detail=1" alt="Скан разворота {number}." loading="lazy"></a></div>{scan_controls}<p class="scan-fallback">Нажмите на скан, чтобы открыть его на всю рабочую область · <a href="{image_url}&amp;detail=1" target="_blank" rel="noopener"><u>Открыть скан отдельно ↗</u></a> · <a href="{scan}" target="_blank" rel="noopener"><u>Открыть оригинальный PDF ↗</u></a></p></section></div><section class="scan-fullscreen" id="scan-fullscreen" role="dialog" aria-modal="true" aria-labelledby="scan-fullscreen-title" hidden><div class="scan-fullscreen-bar"><span id="scan-fullscreen-title" class="scan-fullscreen-title">Скан · разворот {number:03}</span><button class="button" type="button" id="scan-fullscreen-out" aria-label="Уменьшить скан">−</button><output id="scan-fullscreen-level" aria-live="polite">100%</output><button class="button" type="button" id="scan-fullscreen-in" aria-label="Увеличить скан">+</button><button class="button" type="button" id="scan-fullscreen-fit">Вместить</button><span class="scan-fullscreen-help">Прокручивайте изображение · Esc — закрыть</span><button class="button" type="button" id="scan-fullscreen-close">Закрыть ✕</button></div><div class="scan-fullscreen-view" id="scan-fullscreen-view" tabindex="0" aria-label="Увеличенный скан, прокручиваемая область"><div class="scan-fullscreen-stage"><img id="scan-fullscreen-image" class="scan-fullscreen-image" alt="Скан разворота {number}" draggable="false"></div></div></section>{translation_panel}<nav class="nav bottom-nav" aria-label="Перелистывание в конце"><div class="nav-group">{prev}{next_}</div><a href="#top" class="muted">↑ В начало</a></nav><p class="notice book-note">{text_note} Скан показан рядом для сверки; на узких экранах — ниже. Номера страниц вводной части переведены из римских цифр в арабские; границы по OCR могут быть неточными.</p>'''
    return shell(content, number, query).replace('</body>', inline_editor.SCRIPT + TEXT_SIZE_SCRIPT + SCAN_ZOOM_SCRIPT + '</body>')

def _parallel_render_mixed_block(sub, query, seg_id=None):
    """Split mixed prose/tab lines into <p> and structured <table class="book-table">."""
    seg_attr = f' data-seg="{seg_id}"' if seg_id else ''
    pieces = []
    prose_buf = []
    tab_buf = []

    def flush_prose():
        if not prose_buf:
            return
        text_chunk = '\n'.join(prose_buf)
        prose_buf.clear()
        h = inline_editor.highlight(text_chunk, query) if query else escape(text_chunk)
        if '\n' in text_chunk:
            h = h.replace('\n', '<br>')
        pieces.append((f'<p{seg_attr}>{h}</p>', text_chunk))

    def flush_tabs():
        if not tab_buf:
            return
        lines = list(tab_buf)
        tab_buf.clear()
        col_count = max(len(ln.split('\t')) for ln in lines)
        first = lines[0]
        has_hdr = (len(lines) > 1
                   and not first.startswith(('From foregoing', 'С предыдущ', '“Paid by', '«Уплачено', 'Transported', 'Сослано'))
                   and (first.startswith(('Place\t', 'Место\t', 'Year\t', 'Год\t', 'Sessions\t', 'Сессии\t',
                                          'PEACE\t', 'МИР\t', 'Circuit / fee\t', 'Округ', 'London prisons', 'Лондонские'))
                        or first.startswith('\t1779\t') or first.startswith('\tMurder\t') or first.startswith('\tУбийство\t')
                        or first.startswith('\t£\t')))
        insert_and_gap = col_count == 8 and any('\tAnd\t' in ln for ln in lines)
        thead_html = ''
        body_rows = []
        for idx, ln in enumerate(lines):
            cells = ln.split('\t')
            if insert_and_gap and len(cells) == 7:
                cells = cells[:4] + [''] + cells[4:]
            if len(cells) < col_count:
                cells = cells + [''] * (col_count - len(cells))
            cell_htmls = []
            for c_idx, c in enumerate(cells):
                h = inline_editor.highlight(c, query) if query else escape(c)
                cls = ' class="num-col"' if c_idx > 0 and c != 'And' else ''
                tag = 'th' if idx == 0 and has_hdr else 'td'
                cell_htmls.append(f'<{tag}{cls}>{h}</{tag}>')
            if idx == 0 and has_hdr:
                thead_html = f'<thead><tr>{"".join(cell_htmls)}</tr></thead>'
            else:
                lbl = cells[0].strip().lower()
                is_tot = bool(lbl) and (lbl in ('total', 'great total', 'grand total', 'total transports', 'итого', 'всего', 'общий итог')
                                        or lbl.startswith(('total ', 'total (', 'итого ', 'всего ', 'общий итог'))
                                        or lbl.endswith((' total', ' итого')))
                tr_cls = ' class="total-row"' if is_tot else ''
                body_rows.append(f'<tr{tr_cls}>{"".join(cell_htmls)}</tr>')
        raw_chunk = '\n'.join(lines)
        tbl = f'<div class="table-wrap"{seg_attr}><table class="book-table parallel-stat-table">{thead_html}<tbody>{"".join(body_rows)}</tbody></table></div>'
        pieces.append((tbl, raw_chunk))

    for line in sub.split('\n'):
        if not line.strip():
            continue
        if '\t' in line:
            flush_prose()
            tab_buf.append(line)
        else:
            flush_tabs()
            prose_buf.append(line)
    flush_tabs()
    flush_prose()
    return pieces


def parallel_page(number, query=''):
    with _CORRECTIONS_LOCK:
        _, segments = segment_state(number)
        # Для интерлиньяжа пропускаем колонтитулы/заголовки — оставляем только содержательные абзацы
        # (обложка s0 и колонтитул EDITOR'S INTRODUCTION s1 не считаем абзацем, как на скане)
        en_blocks_raw = []
        for seg_id in sorted(segments, key=lambda s: int(s[1:])):
            txt = segments[seg_id]
            if not txt or not txt.strip():
                continue
            if seg_id == 's0' or (seg_id == 's1' and '\t' not in txt):
                continue
            if heading_line(txt.strip()):
                continue
            if '\t' in txt:
                # Смешанный сегмент (проза + маленькие таблицы как в 084): режем по абзацам,
                # проза → <p>, табличные блоки → настоящая <table>, иначе был один <pre> на весь s5
                for sub in txt.split('\n\n'):
                    if not sub.strip():
                        continue
                    for html_piece, raw_piece in _parallel_render_mixed_block(sub, query, seg_id):
                        en_blocks_raw.append((seg_id, html_piece, raw_piece))
            else:
                highlighted = inline_editor.highlight(txt, query) if query else escape(txt)
                if '\n' in txt:
                    highlighted = highlighted.replace('\n', '<br>')
                en_blocks_raw.append((seg_id, f'<p data-seg="{seg_id}">{highlighted}</p>', txt))
        # Сегменты берём как сохранено в принятых правках (text_edits.json) — без хаков.
        # Для 001 правка s5+s6 уже сохранена в данных (см. accepted_english), поэтому здесь просто список.
        en_blocks = [html for _, html, _ in en_blocks_raw]
        en_html = ''.join(en_blocks) or '<p class="empty">Нет английского текста</p>'
        ru_text, _, _ = translation.translation_state(number, translation.load_edits())
        if ru_text:
            ru_paras = ru_text.split('\n\n')
            ru_blocks = []
            for para in ru_paras:
                stripped = para.strip()
                if not stripped:
                    continue
                # Фильтруем короткие заголовки в переводе (как s0/s1 в оригинале) — чтобы не сбивать интерлиньяж
                # Пример: "Редакторское вступление" (23 символа, без точки, 2 слова) — это заголовок, не абзац
                if len(stripped) < 80 and '\t' not in stripped and '\n' not in stripped and stripped.count('.') == 0 and stripped.count('!') == 0 and stripped.count('?') == 0 and stripped.count('…') == 0 and len(stripped.split()) <= 8:
                    # похоже на заголовок, пропускаем
                    continue
                if '\t' in para:
                    for html_piece, _ in _parallel_render_mixed_block(para, query):
                        ru_blocks.append(html_piece)
                else:
                    h = inline_editor.highlight(para, query) if query else escape(para)
                    ru_blocks.append(f'<p>{h}</p>')
            ru_html = ''.join(ru_blocks) if ru_blocks else '<p class="empty">Перевод пока не подготовлен — абзацы не распознаны</p>'
        else:
            ru_html = '<p class="empty">Перевод пока не подготовлен — появится после прогона LLM</p>'
        en_cnt = len(re.findall(re.escape(query), ' '.join(segments.values()), re.IGNORECASE)) if query else 0
        ru_cnt = len(re.findall(re.escape(query), ru_text, re.IGNORECASE)) if query and ru_text else 0
        prev = f'<a class="button" href="/parallel/{number-1}?q={quote(query)}">← {number-1:03}</a>' if number > 1 else '<span class="button disabled">←</span>'
        nxt = f'<a class="button" href="/parallel/{number+1}?q={quote(query)}">{number+1:03} →</a>' if number < len(PAGES) else '<span class="button disabled">→</span>'
        search_val = escape(query, quote=True)
        # статус перевода разворота
        cur_status = get_translation_status(number)
        cur_label = STATUS_CHOICES.get(cur_status, 'не отмечено')
        cur_color = STATUS_COLORS.get(cur_status, '#f0eee8')
        cur_badge = f'<span style="background:{cur_color};padding:2px 8px;border-radius:6px;border:1px solid #c8c4b8;font-size:13px">{escape(cur_label)}</span>'
        q_hidden = f'<input type="hidden" name="q" value="{search_val}">' if query else ''
        clear_btn = '<button class="button" type="submit" name="status" value="">Сбросить</button>' if cur_status else ''
        primary_accepted = ' primary' if cur_status == 'accepted' else ''
        primary_needs = ' primary' if cur_status == 'needs_work' else ''
        primary_redo = ' primary' if cur_status == 'redo' else ''
        status_form = f'<form action="/translation-status/{number}" method="post" class="editor-card" style="display:flex;gap:8px;align-items:center;flex-wrap:wrap;margin:12px 0">{q_hidden}<span class="small">Статус перевода: {cur_badge}</span><button class="button{primary_accepted}" type="submit" name="status" value="accepted">✓ Принято</button><button class="button{primary_needs}" type="submit" name="status" value="needs_work">◐ Доработать</button><button class="button{primary_redo}" type="submit" name="status" value="redo">✗ Переделать</button>{clear_btn}</form>'
        # Интерлиньяж: под каждой строкой оригинала — её перевод
        max_blocks = max(len(en_blocks), len(ru_blocks) if ru_text else 0)
        pairs = []
        for i in range(max_blocks):
            en = en_blocks[i] if i < len(en_blocks) else '<p class="empty">—</p>'
            if ru_text:
                ru = ru_blocks[i] if i < len(ru_blocks) else '<p class="empty">— нет пары —</p>'
            else:
                ru = '<p class="empty">Перевод пока не подготовлен</p>' if i == 0 else ''
                if i > 0:
                    ru = ''
            # стиль: EN — обычный, RU — под ним с отступом и фоном + статус-бейдж для каждого абзаца (показывает общий статус разворота)
            pairs.append(f'<div class="parallel-pair" style="margin:0 0 1.1em;padding:0 0 0.9em;border-bottom:1px solid #e8e6df"><div class="en-line" lang="en" style="font-size:17px;line-height:1.6">{en}</div><div class="ru-line" lang="ru" style="font-size:17px;line-height:1.6;background:#f9f8f3;border-left:3px solid #52664f;padding:6px 10px;margin-top:6px">{ru}</div></div>')
        interleaved = ''.join(pairs) if pairs else '<p class="empty">Нет текста</p>'
        # форма редактирования перевода прямо в параллельной читалке (чтобы не ходить в старую)
        current_ru = ru_text or ''
        expected = translation.revision(number, translation.load_edits())
        safe_ru = escape(current_ru)
        # подсказка: покажем количество абзацев и что пустая строка — разделитель
        ru_edit_form = f'''<section class="editor-card" id="edit-parallel-translation" style="margin-top:18px"><h3>Редактировать перевод этого разворота</h3><p class="small">Правьте прямо здесь, в «Читалке 2.0». Абзацы отделяйте <b>пустой строкой</b> (двойной перенос). Сохраняется в тот же файл <code>translation_edits.json</code>, что и в старой читалке. История доступна по кнопке рядом.</p><form method="post" action="/translation/{number}"><input type="hidden" name="expected" value="{expected}"><input type="hidden" name="next" value="parallel"><input type="hidden" name="q" value="{search_val}"><label class="label" for="parallel-translation-{number}">Текст перевода</label><textarea id="parallel-translation-{number}" class="input translation-textarea" name="text" rows="12" style="min-height:220px;font:14px/1.6 Georgia,serif;white-space:pre-wrap">{safe_ru}</textarea><p class="small">Пустое поле вернёт подготовленный перевод; прежние варианты — в истории. В таблицах ячейки — через табуляцию.</p><div style="display:flex;gap:8px;flex-wrap:wrap;margin-top:8px"><button class="button primary" type="submit">Сохранить перевод</button><a class="button" href="/translation-history/{number}">История перевода</a><a class="button" href="/spread/{number}#translation">Старая панель перевода</a></div></form></section>'''
        content = f'''<div class="heading-row"><div><span class="eyebrow">Читалка 2.0 · Интерлиньяж</span><h2>Разворот {number:03} — построчно</h2><p>Под каждой строкой оригинала — её перевод. Поиск подсвечивает слово в обоих.</p></div><div class="top-actions"><a class="button" href="/spread/{number}">← К скану (старая)</a><a class="button" href="/parallel/{number+1}">Далее →</a></div></div>
<nav class="nav"><div class="nav-group">{prev}{nxt}</div><span class="muted">Разворот {number:03} / {len(PAGES)}</span><a href="/spread/{number}" class="button">К привычной читалке</a></nav>
<form action="/parallel/{number}" method="get" class="editor-card" style="display:flex;gap:8px;align-items:end;flex-wrap:wrap"><label style="flex:1">Подсветить слово в обоих текстах<input class="input" name="q" value="{search_val}" placeholder="напр. abuse или злоупотребление" maxlength="200"></label><button class="button primary" type="submit">Подсветить</button>{f'<span class="small">Найдено: EN {en_cnt} · RU {ru_cnt}</span>' if query else ''}</form>
{status_form}
<div class="reader" style="display:block">
<section class="panel"><div class="panel-header"><span class="panel-title">Интерлиньяж EN → RU</span><span class="panel-subtitle">под каждой строкой оригинала — перевод · {len(en_blocks)} EN · {len(ru_blocks) if ru_text else 0} RU · {cur_badge}</span></div><div class="book-text" style="font-size:16px;padding-top:18px">{interleaved}</div></section>
</div>
{ru_edit_form}
<nav class="nav bottom-nav"><div class="nav-group">{prev}{nxt}</div><a href="#top" class="muted">↑ В начало</a></nav>
<p class="notice">Подсказка: введите <code>abuse</code> — увидите все вхождения на этом развороте в оригинале и как переведено каждое в русском. После сохранения страница остаётся в «Читалке 2.0» с тем же поисковым запросом.</p>'''
        return shell(content, number, query, active='parallel')

def reader_page(number, query=''):
    # Keep replacement rules and per-segment edits in one consistent snapshot.
    with _CORRECTIONS_LOCK:
        return _reader_page(number, query)

def edit_page(number, message='', error=False):
    with _CORRECTIONS_LOCK:
        rules = load_corrections().get(str(number), [])
    token = _current_corrections.set(rules)
    try:
        preview = render_pages(number, PAGES[number-1][1], '')
    finally:
        _current_corrections.reset(token)
    alert = ('<p class="editor-message' + (' error' if error else '') + '" role="status">' + escape(message) + '</p>') if message else ''
    rows = []
    for index, rule in enumerate(rules):
        old, new = escape(rule['old']), escape(rule['new'])
        rows.append(f'<div class="correction-row"><div class="correction-words"><s>{old}</s><span>→</span>{new or "<em>(удалено)</em>"}</div><form action="/edit/{number}" method="post"><input type="hidden" name="action" value="delete"><input type="hidden" name="index" value="{index}"><button class="button" type="submit">Отменить замену</button></form></div>')
    list_html = ''.join(rows) or '<p class="editor-help">На этом развороте пока нет сохранённых исправлений.</p>'
    content = f'''<div class="editor"><div class="heading-row"><div><span class="eyebrow">Личные правки</span><h2>Исправить разворот {number:03}</h2><p>Редактирование текста без изменения оригинального скана.</p></div><a class="button" href="/spread/{number}">← Вернуться к чтению</a></div>{alert}
    <section class="editor-card"><h3>Новая замена</h3><p class="editor-help">Скопируйте слово или фразу из текста ниже. Замена применяется ко всем точным совпадениям на этом развороте, с учётом заглавных букв. Чтобы удалить текст, оставьте поле замены пустым.</p><form class="editor-form" action="/edit/{number}" method="post"><input type="hidden" name="action" value="replace"><label>Как написано сейчас<input class="input" name="old" maxlength="300" required></label><label>Как должно быть<input class="input" name="new" maxlength="300"></label><button class="button primary" type="submit">Сохранить исправление</button></form><p class="editor-help">Если нужно изменить только одно из нескольких одинаковых слов, укажите более длинную фразу. Правки применяются по порядку и сохраняются в отдельном файле <code>corrections.json</code>.</p></section>
    <section class="editor-card"><h3>Сохранённые исправления</h3>{list_html}</section><section class="editor-card"><h3>Текст для сверки</h3><p class="editor-help">Ниже показан текст с уже применёнными правками. Оригинал можно открыть <a href="/spread/{number}#original-scan"><u>на странице чтения</u></a>.</p><div class="editor-preview book-text">{preview}</div></section></div>'''
    return shell(content, number)

def review_page(number, notice=''):
    suggestions = review_suggestions(number)
    image_url = scan_url(number)
    with _CORRECTIONS_LOCK:
        data = inline_editor.load_edits()
        _, segments = segment_state(number, data)
        states = data['spreads'].get(str(number), {}).get('suggestions', {})
    counts = {'pending': 0, 'accepted': 0, 'rejected': 0, 'unavailable': 0}
    cards = []
    for entry in suggestions:
        key, old, new = entry['id'], entry['old'], entry['new']
        segment = segments.get(entry['segment'], '')
        status = states.get(key, {}).get('status', 'pending')
        if status == 'pending' and segment.count(old) != 1:
            status = 'unavailable'
        counts[status] += 1
        if segment.count(old) == 1:
            at = segment.index(old)
            before = segment[max(0,at-70):at]
            after = segment[at+len(old):at+len(old)+100]
            context = '<span>…' + escape(before) + '</span><mark>' + escape(old) + '</mark><span>' + escape(after) + '…</span>'
        else:
            context = 'Исходный фрагмент уже изменён или отсутствует; проверьте его в тексте разворота.'
        if status == 'pending':
            actions = f'<form action="/review/{number}" method="post"><input type="hidden" name="id" value="{escape(key, quote=True)}"><input type="hidden" name="action" value="accept"><button class="button primary" type="submit">Принять</button></form><form action="/review/{number}" method="post"><input type="hidden" name="id" value="{escape(key, quote=True)}"><input type="hidden" name="action" value="reject"><button class="button" type="submit">Отклонить</button></form>'
            status_text = 'Ожидает проверки'
        elif status == 'rejected':
            actions = f'<form action="/review/{number}" method="post"><input type="hidden" name="id" value="{escape(key, quote=True)}"><input type="hidden" name="action" value="reset"><button class="button" type="submit">Вернуть на проверку</button></form>'
            status_text = 'Отклонено'
        else:
            actions = ''
            status_text = 'Принято · можно отменить в истории правок' if status == 'accepted' else 'Нужна ручная проверка'
        cards.append(f'<article class="review-card" id="suggestion-{escape(key, quote=True)}"><div class="review-top"><span>ПРЕДЛОЖЕНИЕ {escape(key)}</span><span class="review-state">{status_text}</span></div><div class="review-comparison"><div class="review-word"><small>В книге сейчас</small>{escape(old)}</div><div class="review-word"><small>Предлагается</small>{escape(new)}</div></div><div class="review-context">{context}</div><div class="review-actions">{actions}</div></article>')
    next_page = f'<a class="button" href="/review/{number+1}">Следующий разворот →</a>' if number < 165 and has_review(number+1) else ''
    alert = '<p class="editor-message">' + escape(notice) + '</p>' if notice else ''
    summary = f'<span>Ожидают: {counts["pending"]}</span><span>Приняты: {counts["accepted"]}</span><span>Отклонены: {counts["rejected"]}</span><span>Изменены вручную: {counts["unavailable"]}</span>'
    flags = review_flags(number) or []
    note_count = sum(flag.get('kind') == 'possible_note' for flag in flags)
    quote_count = sum(flag.get('kind') == 'possible_quote' for flag in flags)
    flag_cards = []
    for flag in flags:
        label = 'Возможное примечание' if flag.get('kind') == 'possible_note' else 'Возможные кавычки'
        side = 'левая' if flag.get('side') == 0 else 'правая'
        # The OCR line is included to make ambiguous findings easy to locate in
        # the second OCR transcript; never treated as verified source text.
        flag_cards.append('<li><strong>' + label + ' · ' + side + ' сторона, OCR строка '
                          + escape(str(flag.get('line', ''))) + '</strong><p lang="en">'
                          + escape(flag.get('text', '')) + '</p></li>')
    flag_body = ''.join(flag_cards) or '<li>Автоматических признаков не найдено. Это не гарантия отсутствия примечаний или кавычек.</li>'
    flags_html = ('<details class="editor-card"><summary><strong>Кавычки и примечания: возможные места</strong> · '
                  + str(note_count) + ' примечаний, ' + str(quote_count) + ' цитат</summary>'
                  + '<p class="editor-help">Подсказки найдены автоматически во втором OCR и могут быть неточными или пропущенными; проверьте скан. '
                  + 'Их текст показан только для поиска и не заменяет книгу.</p><ul class="ocr-flags">'
                  + flag_body + '</ul></details>')
    content = f'''<div class="heading-row"><div><span class="eyebrow">Повторное распознавание</span><h2>Проверка OCR</h2><p>Разворот {number} из 165. Каждое предложение проверяйте по скану.</p></div><div class="top-actions"><a class="button" href="/spread/{number}">← К чтению</a>{next_page}</div></div>{alert}<p class="notice">Варианты получены сравнением двух автоматических распознаваний. Они могут быть ошибочными и не применяются без вашего согласия. Исправляется только показанное в контексте вхождение; принятые изменения записываются в историю.</p><div class="review-summary">{summary}</div><div class="review-layout"><div class="review-list">{flags_html}{''.join(cards) or '<div class="empty">Предложений нет.</div>'}</div><section class="panel review-scan"><div class="panel-header"><span class="panel-title">Скан для сверки</span><a class="panel-subtitle" href="{image_url}" target="_blank" rel="noopener">Увеличить ↗</a></div><div class="scan-wrap"><a href="{image_url}" target="_blank" rel="noopener"><img class="scan-frame" src="{image_url}" alt="Скан разворота {number}"></a></div><p class="scan-fallback">Нажмите на скан для увеличения. OCR выполнен по исходному PDF, не по загруженной замене. <a href="/ocr_review/{number}_0.txt">Повторное OCR: левая сторона</a> · <a href="/ocr_review/{number}_1.txt">правая сторона</a></p></section></div>'''
    # First scan has no text on its left side.
    if number == 1:
        content = content.replace('<a href="/ocr_review/1_0.txt">Повторное OCR: левая сторона</a> · ', 'Повторное OCR: ')
    return shell(content, number)


def omission_candidates(number):
    with _CORRECTIONS_LOCK:
        _, segments = segment_state(number)
    sides = []
    for side in (0, 1):
        path = ROOT / 'ocr_review' / f'{number}_{side}.txt'
        if path.exists():
            sides.append((side, path.read_text(encoding='utf-8')))
    return omission_detection.find_omissions(segments, sides)


def omissions_page(number):
    candidates = omission_candidates(number)
    # The index pages were retyped column by column, so the old line-by-line OCR
    # (which interleaved the columns) cannot meaningfully be compared with them.
    index_notice = ('<p class="notice">Индекс этого разворота вычитан построчно по скану, а прежнее распознавание '
                    'шло строками через все колонки. Сравнение с ним даёт только ложные пропуски, '
                    'поэтому здесь оно не показывается; сверяйте со сканом справа.</p>')
    cards = []
    for candidate in candidates:
        side = 'левая половина' if candidate['side'] == 0 else 'правая половина'
        before = candidate['before']
        after = candidate['after']
        excerpt = (escape(before) + ' <mark>' + escape(candidate['candidate']) + '</mark> ' + escape(after))
        # Search for a literal substring of the current editable segment.
        search = quote(before[-45:])
        cards.append(f'<div class="editor-card"><span class="eyebrow">{side} · фрагмент {escape(candidate["segment"])}</span><p class="small">Второе OCR предлагает возможный пропуск:</p><p lang="en">{excerpt}</p><a class="button" href="/spread/{number}?q={search}">Открыть текст для проверки</a></div>')
    with _CORRECTIONS_LOCK:
        _, visible_segments = segment_state(number)
    reference_groups = []
    for group in reference_sources.references(visible_segments):
        matches = ''.join('<blockquote class="reference-excerpt"><span class="eyebrow">Фрагмент '
                          + escape(match['segment']) + '</span><p lang="en">' + escape(match['excerpt']) + '</p></blockquote>'
                          for match in group['matches']) or '<p class="small">Уверенного совпадения не найдено.</p>'
        reference_groups.append('<details class="editor-card"><summary>' + escape(group['source']) + '</summary>' + matches + '</details>')
    reference_html = ('<section class="reference-results"><h3>Сравнение с загруженными изданиями</h3>'
                      '<p class="small">Это другие издания книги и их автоматическое распознавание; слова, порядок и таблицы могут отличаться от нашего скана. Совпадения приблизительные, использовать их можно только для ручной сверки.</p>'
                      + ''.join(reference_groups) + '</section>') if reference_groups else ''
    image_url = scan_url(number)
    content = f'''<div class="heading-row"><div><span class="eyebrow">Сравнение распознаваний</span><h2>Возможные пропуски</h2><p>Разворот {number:03}</p></div><a class="button" href="/spread/{number}">← К чтению</a></div>
<p class="notice">Подсказки получены сравнением текущего текста с повторным OCR: они могут быть ошибочными, а часть пропусков не обнаружится. В таблицах, сносках и на смещённых сканах возможны ложные совпадения. Сверьте со сканом; ничего не добавляется автоматически. При необходимости исправьте текст прямо в читалке.</p>
<div class="review-layout"><div>{(index_notice + (''.join(cards) or '<p class="empty">По этой эвристике совпадений не найдено. Это не означает, что пропусков нет.</p>')) if number in INDEX_LINES else (''.join(cards) or '<p class="empty">По этой эвристике совпадений не найдено. Это не означает, что пропусков нет.</p>')}{reference_html}</div><section class="panel review-scan"><div class="panel-header"><span class="panel-title">Скан для сверки</span></div><a href="{image_url}" target="_blank" rel="noopener"><img class="scan-frame" src="{image_url}" alt="Скан разворота {number}"></a></section></div>'''
    return shell(content, number)


def quality_page():
    items = []
    reviewed = []
    for number in sorted(set(SCAN_ISSUES) | set(OCR_ISSUES)):
        for kind, issues, default_label in (('scan', SCAN_ISSUES, '⚠ скан повёрнут'), ('ocr', OCR_ISSUES, '☑ OCR')):
            if number not in issues:
                continue
            dismissed = number in dismissed_issues()[kind]
            replaced = kind == 'scan' and replacement_path(number).exists()
            label = (default_label + ' — пометка снята') if dismissed else (default_label + ' — исходный скан заменён' if replaced else default_label)
            item = f'<a class="quality-item" href="/spread/{number}#original-scan"><strong>Разворот {number:03} · {escape(label)}</strong><span>{escape(issues[number])}</span><span aria-hidden="true">→</span></a>'
            (reviewed if dismissed or replaced else items).append(item)
    content = ('<div class="quality-list"><div class="heading-row"><div><span class="eyebrow">Проверка источника</span><h2>Развороты для проверки</h2>'
               '<p>Отдельно показываем замечания к скану и развороты, которые ещё требуют сверки текста.</p></div></div>'
               '<p class="quality-legend"><strong>⚠ скан повёрнут</strong> — замечание подтверждено визуально. '
               '<strong>☑ OCR</strong> — текст ещё не полностью сверен или сложно восстановить оформление; это не означает, что скан плохой. '
               'Уверенность OCR не является объективной оценкой качества изображения, а список не гарантирует выявление всех проблем.</p>'
               + (''.join(items) or '<p class="small">Все пометки сняты.</p>')
               + (('<h3>Снятые пометки и заменённые сканы</h3><p class="small">Управлять ими можно на странице разворота.</p>' + ''.join(reviewed)) if reviewed else '') + '</div>')
    return shell(content, active='quality')


def search_page(query):
    if not query:
        content = '<div class="results"><span class="eyebrow">Поиск</span><h2>Поиск по книге и переводу</h2><p class="empty">Введите слово или фразу на английском либо русском языке. Поиск охватывает оригинал и подготовленные переводы.</p></div>'
    else:
        results = []
        matched_spreads = set()
        with _CORRECTIONS_LOCK:
            all_rules = load_corrections()
            all_edits = inline_editor.load_edits()
            translation_edits = translation.load_edits()
        for i in range(1, len(PAGES) + 1):
            # Search what is actually displayed, including tables and user
            # edits. Never join neighbouring paragraphs or unrelated cells.
            _, visible_segments = segment_state(i, all_edits, rules=all_rules.get(str(i), []))
            ru_text, _, _ = translation.translation_state(i, translation_edits)
            sources = [('en', 'Оригинал', visible_segments.values(), ''),
                       ('ru', 'Русский перевод', [ru_text] if ru_text else [], '#translation')]
            for lang, label, texts, anchor in sources:
                for flat in texts:
                    match = re.search(re.escape(query), flat, re.IGNORECASE)
                    if not match:
                        continue
                    excerpt = ('…' if match.start() > 100 else '') + flat[max(0,match.start()-100):min(len(flat),match.end()+150)] + ('…' if match.end()+150 < len(flat) else '')
                    suffix = ('&q=' + quote(query)) if not anchor else ('?q=' + quote(query))
                    results.append(f'<a class="result" href="/spread/{i}{suffix}{anchor}"><strong>{label} · РАЗВОРОТ {i:03} &nbsp; →</strong><p lang="{lang}">{inline_editor.highlight(excerpt, query)}</p></a>')
                    matched_spreads.add(i)
                    break
        count = len(matched_spreads)
        results_html = ''.join(results) if results else '<p class="empty">Совпадений не найдено. Перевод подготовлен не для всех разворотов; в нераспознанном английском тексте возможны слитные слова и ошибки.</p>'
        content = f'<div class="results"><span class="eyebrow">Поиск по книге и переводу</span><h2>Результаты поиска</h2><p class="notice">Запрос: <strong>{escape(query)}</strong> · найдено разворотов: {count}</p>{results_html}</div>'
    return shell(content, 1, query, 'search')

def table_one_audit_html():
    """Show arithmetic discrepancies without silently correcting the book."""
    names = ('145L', '145R', '146L', '146R', '147L', '147R')
    tables = [getattr(restored_tables_145, 'T' + name) for name in names]
    page_totals = [[int(x) for x in table.splitlines()[-1].split('\t')[1:]] for table in tables]
    sums = [sum(row[j] for row in page_totals) for j in range(8)]
    printed = [int(x) for x in restored_tables_145.SUMMARY.splitlines()[-1].split('\t')[1:]]
    columns = ('1779: должники, муж.', '1779: должницы', '1779: фелоны и пр.', '1779: мелкие',
               '1782: должники, муж.', '1782: должницы', '1782: фелоны и пр.', '1782: мелкие')
    rows = ''.join(f'<tr><td>{label}</td><td>{value}</td><td>{total}</td><td>{total-value:+d}</td></tr>'
                   for label, value, total in zip(columns, sums, printed) if value != total)
    return ('<details class="scan-fallback table-audit"><summary>Арифметика оригинала: расхождения в итогах таблицы I</summary>'
            '<p>Все числа оставлены как в книге. В сводке на стр. 281 за 1779 год для мелких правонарушителей напечатано 282, '
            'а в итоге соответствующей страницы — 262; за 1782 год в сводке 284, а в итоге страницы — 283. '
            'Кроме того, напечатанные общие итоги не всегда равны сумме шести страничных итогов:</p>'
            '<table class="book-table"><thead><tr><th>Столбец</th><th>Сумма страниц</th><th>Напечатано</th><th>Разница</th></tr></thead>'
            f'<tbody>{rows}</tbody></table><p>Это расхождения самого издания, а не исправления читалки.</p></details>')


def translation_history_page(number, message=''):
    data = translation.load_edits()
    entry = data['spreads'].get(str(number), {})
    entries = entry.get('history', [])
    current = translation.current_text(number, data)
    expected = translation.revision(number, data)
    blocks = []
    kinds = {'edit': 'Изменение', 'reset': 'Возврат к подготовленному переводу', 'restore': 'Восстановление версии'}
    for i in reversed(range(len(entries))):
        event = entries[i]
        action = (f'<form method="post" action="/translation-history/{number}" '
                  f'onsubmit="return confirm(&quot;Восстановить вариант «Было»? Текущий текст сохранится в истории.&quot;)">'
                  f'<input type="hidden" name="index" value="{i}"><input type="hidden" name="expected" value="{expected}">'
                  f'<button type="submit" class="button">Вернуть вариант «Было»</button></form>')
        blocks.append(f'<section class="editor-card history-item"><div class="heading-row"><div><span class="eyebrow">{kinds.get(event.get("kind"), "Изменение")}</span><p>{escape(event.get("time", ""))}</p></div>{action}</div><div class="history-values"><div class="history-text"><strong>Было</strong>{escape(event.get("before", "")) or "<em>Пусто</em>"}</div><div class="history-text"><strong>Стало</strong>{escape(event.get("after", "")) or "<em>Пусто / подготовленный перевод</em>"}</div></div></section>')
    items = ''.join(blocks) or '<div class="empty">У перевода этого разворота пока нет сохранённых изменений.</div>'
    notice = '<p class="editor-message" role="status">' + escape(message) + '</p>' if message else ''
    content = (f'<div class="editor"><div class="heading-row"><div><span class="eyebrow">История перевода</span><h2>Разворот {number:03}</h2>'
               f'<p>Русский перевод. Время указано в UTC. Английский текст и его история хранятся отдельно.</p></div>'
               f'<a class="button" href="/spread/{number}#translation">← К переводу</a></div>{notice}'
               f'<details class="editor-card"><summary>Текущий текст перевода</summary><div class="history-text">{escape(current) or "<em>Перевод ещё не добавлен</em>"}</div></details>{items}</div>')
    return shell(content, number)


def translation_error_page(number, message, status=400, draft=None):
    data = translation.load_edits()
    expected = translation.revision(number, data)
    body = ''
    if draft is not None:
        body = (f'<form method="post" action="/translation/{number}" class="editor-card">'
                f'<p class="notice">Ниже сохранён ваш несохранённый текст. Перед повторным сохранением сравните его с текущей версией в истории: повторная отправка заменит текущий текст, но не удалит историю.</p>'
                f'<input type="hidden" name="expected" value="{expected}">'
                f'<label class="label" for="translation-draft">Ваш текст</label>'
                f'<textarea id="translation-draft" class="input translation-textarea" name="text" rows="14">{escape(draft)}</textarea>'
                f'<button class="button primary" type="submit">Сохранить мой текст поверх текущей версии</button></form>')
    content = (f'<div class="editor"><h2>Перевод не сохранён</h2><p class="editor-message error" role="alert">{escape(message)}</p>'
               f'<div class="top-actions"><a class="button" href="/spread/{number}#translation">К развороту</a>'
               f'<a class="button" href="/translation-history/{number}">История перевода</a></div>{body}</div>')
    return shell(content, number).encode('utf-8'), status


# The display preference is local to the browser, not a change to the book text.
TEXT_SIZE_SCRIPT = r'''<script>
(()=>{
 const tools=document.getElementById('text-size-tools');
 const book=document.getElementById('editable-book');
 const down=document.getElementById('text-size-down');
 const up=document.getElementById('text-size-up');
 const reset=document.getElementById('text-size-reset');
 const value=document.getElementById('text-size-value');
 if(!tools||!book||!down||!up||!reset||!value)return;
 const steps=[80,90,100,110,120,130,140,150,160];
 const key='govard-reader-text-size';
 let stored; try{stored=Number(localStorage.getItem(key));}catch(e){}
 let index=steps.indexOf(stored); if(index<0)index=steps.indexOf(100);
 function render(save){
   const size=steps[index];
   book.style.setProperty('--text-size-scale',String(size/100));
   value.textContent=size+'%';
   down.disabled=index===0; up.disabled=index===steps.length-1;
   if(save)try{localStorage.setItem(key,String(size));}catch(e){}
 }
 down.addEventListener('click',()=>{index=Math.max(0,index-1);render(true)});
 up.addEventListener('click',()=>{index=Math.min(steps.length-1,index+1);render(true)});
 reset.addEventListener('click',()=>{index=steps.indexOf(100);render(true)});
 tools.hidden=false; render(false);
})();
</script>'''


# Kept separate from the editor so scan controls never interfere with edits.
SCAN_ZOOM_SCRIPT = r'''<script>
(()=>{
 const toolbar=document.getElementById('scan-zoom-toolbar');
 const view=document.getElementById('scan-zoom-viewport');
 const link=document.getElementById('scan-zoom-link');
 const image=document.getElementById('scan-zoom-image');
 const out=document.getElementById('scan-zoom-level');
 const minus=document.getElementById('scan-zoom-out');
 const plus=document.getElementById('scan-zoom-in');
 const reset=document.getElementById('scan-zoom-reset');
 if(!toolbar||!view||!link||!image||!out||!minus||!plus||!reset)return;
 const steps=[100,125,150,200,250,300,400]; let index=0, requestedDetail=false;
 function render(next){
  const old=steps[index]/100;
  const x=(view.scrollLeft+view.clientWidth/2)/old;
  const y=(view.scrollTop+view.clientHeight/2)/old;
  index=Math.max(0,Math.min(steps.length-1,next));
  const scale=steps[index]/100;
  link.style.width=steps[index]+'%';
  view.classList.toggle('is-zoomed',index>0);
  out.textContent=steps[index]+'%';
  minus.disabled=index===0;plus.disabled=index===steps.length-1;
  if(index>0&&!requestedDetail){requestedDetail=true;image.src=image.dataset.detailSrc;}
  if(index===0){view.scrollLeft=0;view.scrollTop=0;}
  else {view.scrollLeft=x*scale-view.clientWidth/2;view.scrollTop=y*scale-view.clientHeight/2;}
 }
 minus.addEventListener('click',()=>render(index-1));
 plus.addEventListener('click',()=>render(index+1));
 reset.addEventListener('click',()=>render(0));
 view.addEventListener('keydown',e=>{
  if(e.key==='+'||e.key==='='){e.preventDefault();render(index+1);}
  else if(e.key==='-'){e.preventDefault();render(index-1);}
  else if(e.key==='0'){e.preventDefault();render(0);}
 });
 toolbar.hidden=false;render(0);

 const fullscreen=document.getElementById('scan-fullscreen');
 const large=document.getElementById('scan-fullscreen-image');
 const largeView=document.getElementById('scan-fullscreen-view');
 const largeOut=document.getElementById('scan-fullscreen-out');
 const largeIn=document.getElementById('scan-fullscreen-in');
 const largeFit=document.getElementById('scan-fullscreen-fit');
 const largeLevel=document.getElementById('scan-fullscreen-level');
 const close=document.getElementById('scan-fullscreen-close');
 if(!fullscreen||!large||!largeView||!largeOut||!largeIn||!largeFit||!largeLevel||!close)return;
 let fullIndex=0, previousFocus=null, previousOverflow='';
 function fullRender(next, preserve=true){
  const old=steps[fullIndex]/100;
  const oldWidth=parseFloat(large.style.width)||0;
  const x=(largeView.scrollLeft+largeView.clientWidth/2)/old;
  const y=(largeView.scrollTop+largeView.clientHeight/2)/old;
  fullIndex=Math.max(0,Math.min(steps.length-1,next));
  const ratio=(large.naturalWidth&&large.naturalHeight)?large.naturalWidth/large.naturalHeight:1;
  const width=Math.min(largeView.clientWidth,largeView.clientHeight*ratio);
  const scale=steps[fullIndex]/100;
  large.style.width=(width*scale)+'px';
  largeLevel.textContent=steps[fullIndex]+'%';
  largeOut.disabled=fullIndex===0;largeIn.disabled=fullIndex===steps.length-1;
  if(preserve&&oldWidth&&fullIndex>0){largeView.scrollLeft=x*scale-largeView.clientWidth/2;largeView.scrollTop=y*scale-largeView.clientHeight/2;}
  else {largeView.scrollLeft=0;largeView.scrollTop=0;}
 }
 function openFull(){
  previousFocus=document.activeElement; previousOverflow=document.body.style.overflow;
  fullscreen.hidden=false;document.body.style.overflow='hidden';
  fullIndex=0;large.src=image.src;fullRender(0,false);
  if(large.src!==new URL(image.dataset.detailSrc,document.baseURI).href)large.src=image.dataset.detailSrc;
  close.focus();
 }
 function closeFull(){
  fullscreen.hidden=true;document.body.style.overflow=previousOverflow;
  if(previousFocus&&typeof previousFocus.focus==='function')previousFocus.focus();
 }
 link.addEventListener('click',e=>{if(e.button!==0||e.metaKey||e.ctrlKey||e.shiftKey||e.altKey)return;e.preventDefault();openFull();});
 large.addEventListener('load',()=>{if(!fullscreen.hidden)fullRender(fullIndex,false);});
 large.addEventListener('error',()=>{if(large.src!==image.src)large.src=image.src;});
 largeOut.addEventListener('click',()=>fullRender(fullIndex-1));
 largeIn.addEventListener('click',()=>fullRender(fullIndex+1));
 largeFit.addEventListener('click',()=>fullRender(0,false));
 close.addEventListener('click',closeFull);
 window.addEventListener('resize',()=>{if(!fullscreen.hidden)fullRender(fullIndex,false);});
 fullscreen.addEventListener('keydown',e=>{
  if(e.key==='Escape'){e.preventDefault();closeFull();}
  else if(e.key==='+'||e.key==='='){e.preventDefault();fullRender(fullIndex+1);}
  else if(e.key==='-'){e.preventDefault();fullRender(fullIndex-1);}
  else if(e.key==='0'){e.preventDefault();fullRender(0,false);}
  else if(e.key==='Tab'){
   const targets=[largeOut,largeIn,largeFit,close,largeView].filter(el=>!el.disabled);
   const current=targets.indexOf(document.activeElement);
   if(e.shiftKey&&(current<=0)){e.preventDefault();targets[targets.length-1].focus();}
   else if(!e.shiftKey&&(current===targets.length-1||current<0)){e.preventDefault();targets[0].focus();}
  }
 });
})();
</script>'''


def scan_image(number, detail=False):
    replacement = replacement_path(number)
    with _SCAN_LOCK:
        if replacement.exists():
            return render_replacement(replacement.read_bytes(), detail=detail)
    return original_scan_image(number, detail=detail)

@lru_cache(maxsize=12)
def original_scan_image(number, detail=False):
    with pymupdf.open(ROOT / PAGES[number - 1][0]) as doc:
        scale = 3.5 if detail else 1.8
        width, height = doc[0].rect.width, doc[0].rect.height
        scale = min(scale, math.sqrt(20_000_000 / (width * height)))
        matrix = pymupdf.Matrix(scale, scale).prerotate(-90 if number == 14 else 0)
        return doc[0].get_pixmap(matrix=matrix, alpha=False).tobytes('jpg', jpg_quality=85)

class Handler(SimpleHTTPRequestHandler):
    def __init__(self, *args, **kwargs):
        super().__init__(*args, directory=str(ROOT), **kwargs)

    def handle_review_post(self, number):
        suggestions = review_suggestions(number) if 1 <= number <= len(PAGES) else []
        if not suggestions:
            self.send_error(404)
            return
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if self.headers.get_content_type() != 'application/x-www-form-urlencoded' or not 0 < length <= 4096:
                self.send_error(400)
                return
            params = parse_qs(self.rfile.read(length).decode('utf-8'), max_num_fields=4)
            key, action = params.get('id', [''])[0], params.get('action', [''])[0]
            entry = next((item for item in suggestions if item['id'] == key), None)
            if entry is None or action not in ('accept', 'reject', 'reset'):
                self.send_error(400)
                return
            with _CORRECTIONS_LOCK:
                data = inline_editor.load_edits()
                _, current = segment_state(number, data)
                spread = data['spreads'].setdefault(str(number), {'segments': {}, 'history': []})
                states = spread.setdefault('suggestions', {})
                status = states.get(key, {}).get('status', 'pending')
                if action in ('accept', 'reject') and status != 'pending' or action == 'reset' and status != 'rejected':
                    self.send_error(409, 'Suggestion already reviewed')
                    return
                if action == 'accept':
                    before = current.get(entry['segment'], '')
                    if before.count(entry['old']) != 1:
                        self.send_error(409, 'The text has changed; review it manually')
                        return
                    after = before.replace(entry['old'], entry['new'], 1)
                    spread['segments'][entry['segment']] = after
                    spread['history'].append({'id': entry['segment'], 'before': before, 'after': after, 'time': inline_editor.stamp(), 'kind': 'edit', 'suggestion': key})
                    states[key] = {'status': 'accepted', 'time': inline_editor.stamp()}
                elif action == 'reject':
                    states[key] = {'status': 'rejected', 'time': inline_editor.stamp()}
                else:
                    states.pop(key, None)
                inline_editor.save_edits(data)
            self.send_response(303)
            self.send_header('Location', f'/review/{number}#suggestion-{key}')
            self.end_headers()
        except (ValueError, UnicodeDecodeError, OSError, KeyError):
            self.send_error(500, 'Unable to save review')

    def handle_spread_review(self, number):
        if not 1 <= number <= len(PAGES):
            return self.send_error(404)
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if self.headers.get_content_type() != 'application/x-www-form-urlencoded' or not 0 < length <= 4096:
                return self.send_error(400)
            params = parse_qs(self.rfile.read(length).decode('utf-8'), max_num_fields=4)
            action = params.get('action', [''])[0]
            token = params.get('token', [''])[0]
            if action not in ('start', 'finish', 'accept', 'needs_work', 'restore'):
                return self.send_error(400)
            with _CORRECTIONS_LOCK:
                data = inline_editor.load_edits()
                spread = data['spreads'].setdefault(str(number), {'segments': {}, 'history': []})
                review = spread.get('spread_review', {})
                if token != history_review_token(review):
                    return self._html_response(shell('<p class="notice">Решение изменилось в другой вкладке. Обновите разворот и повторите.</p>' + f'<a class="button" href="/spread/{number}#spread-review">К развороту</a>', number).encode('utf-8'), 409)
                state = review.get('state', 'unreviewed')
                _, current = segment_state(number, data)
                stamp = inline_editor.stamp()
                if action == 'start':
                    if state == 'working':
                        return self.send_error(409)
                    archive = review.get('cycles', [])
                    previous = {k: v for k, v in review.items() if k != 'cycles'}
                    if previous:
                        archive = archive + [previous]
                    review = {'state': 'working', 'before': current, 'cycles': archive,
                              'events': [{'action': 'start', 'time': stamp}]}
                elif action == 'finish':
                    if state != 'working':
                        return self.send_error(409)
                    review['after'] = current
                    review['state'] = 'ready'
                    review.setdefault('events', []).append({'action': action, 'time': stamp})
                elif action in ('accept', 'needs_work'):
                    if state == 'working':
                        return self.send_error(409)
                    review['state'] = 'accepted' if action == 'accept' else 'needs_work'
                    review.setdefault('events', []).append({'action': action, 'time': stamp})
                else:
                    before, after = review.get('before'), review.get('after')
                    if state not in ('ready', 'accepted', 'needs_work') or not isinstance(before, dict) or not isinstance(after, dict) or set(before) != set(after):
                        return self.send_error(409, 'Нет снимка предыдущего текста')
                    changed = [key for key in before if before[key] != after[key]]
                    if any(current.get(key) != after[key] for key in changed):
                        return self._html_response(shell('<p class="notice">Текст после сверки уже изменился. Чтобы не потерять новые правки, автоматическое восстановление отменено; используйте историю правок.</p>' + f'<a class="button" href="/history/{number}">История правок</a>', number).encode('utf-8'), 409)
                    for key in changed:
                        spread['segments'][key] = before[key]
                        spread['history'].append({'id': key, 'before': current[key], 'after': before[key], 'time': stamp, 'kind': 'restore'})
                    review['state'] = 'restored'
                    review.setdefault('events', []).append({'action': action, 'time': stamp})
                spread['spread_review'] = review
                inline_editor.save_edits(data)
            self.send_response(303)
            self.send_header('Location', f'/spread/{number}#spread-review')
            self.end_headers()
        except (ValueError, TypeError, UnicodeError, OSError, KeyError):
            self.send_error(500, 'Не удалось сохранить решение по развороту')

    def handle_history_review(self, number):
        if not 1 <= number <= len(PAGES):
            return self.send_error(404)
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if self.headers.get_content_type() != 'application/x-www-form-urlencoded' or not 0 < length <= 4096:
                return self.send_error(400)
            params = parse_qs(self.rfile.read(length).decode('utf-8'), max_num_fields=4)
            index = params.get('index', [''])[0]
            decision = params.get('decision', [''])[0]
            expected = params.get('review_token', [''])[0]
            if not index.isdigit() or decision not in ('accepted', 'rejected', 'pending'):
                return self.send_error(400)
            with _CORRECTIONS_LOCK:
                data = inline_editor.load_edits()
                entries = data['spreads'].get(str(number), {}).get('history', [])
                if int(index) >= len(entries):
                    return self.send_error(404)
                entry = entries[int(index)]
                if expected != history_review_token(entry):
                    return self._html_response(history_page(number, 'Решение уже изменилось в другой вкладке. Обновите страницу и повторите.' ).encode('utf-8'), 409)
                previous = entry.get('review_decision', 'pending')
                if decision != previous:
                    entry['review_decision'] = decision
                    entry.setdefault('review_history', []).append({'before': previous, 'after': decision, 'time': inline_editor.stamp()})
                    inline_editor.save_edits(data)
            self.send_response(303)
            self.send_header('Location', f'/history/{number}#history-{index}')
            self.end_headers()
        except (ValueError, UnicodeError, OSError, KeyError):
            self.send_error(500, 'Не удалось сохранить решение')

    def handle_inline_post(self, match, restore):
        number = int(match.group(1))
        if not 1 <= number <= len(PAGES):
            self.send_error(404)
            return
        def respond(code, payload):
            data = json.dumps(payload, ensure_ascii=False).encode('utf-8')
            self.send_response(code)
            self.send_header('Content-Type', 'application/json; charset=utf-8')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if length <= 0 or length > 300000:
                return respond(413, {'error': 'Слишком большой запрос.'})
            expected_type = 'application/x-www-form-urlencoded' if restore else 'application/json'
            if self.headers.get_content_type() != expected_type:
                return respond(415, {'error': 'Неподдерживаемый формат запроса.'})
            raw = self.rfile.read(length).decode('utf-8')
            request = parse_qs(raw, keep_blank_values=True, max_num_fields=4) if restore else json.loads(raw)
            with _CORRECTIONS_LOCK:
                data = inline_editor.load_edits()
                _, current = segment_state(number, data)
                spread = data['spreads'].setdefault(str(number), {'segments': {}, 'history': []})
                if restore:
                    index = request.get('index', [''])[0]
                    if not index.isdigit() or int(index) >= len(spread['history']):
                        return respond(400, {'error': 'Запись истории не найдена.'})
                    event = spread['history'][int(index)]
                    # Compare the server-stored revision against the current
                    # segment below. Do not round-trip paragraph text through a
                    # hidden input: form submission normalises line breaks.
                    changes = [{'id': event['id'], 'old': event['after'], 'new': event['before']}]
                else:
                    changes = request.get('edits') if isinstance(request, dict) else None
                if not isinstance(changes, list) or not 1 <= len(changes) <= 200:
                    return respond(400, {'error': 'Нет изменений для сохранения.'})
                seen = set()
                for change in changes:
                    if not isinstance(change, dict):
                        return respond(400, {'error': 'Некорректные данные.'})
                    key, old, new = change.get('id'), change.get('old'), change.get('new')
                    if not isinstance(key, str) or key not in current or key in seen or not isinstance(old, str) or not isinstance(new, str) or len(new) > 30000 or '\x00' in new:
                        return respond(400, {'error': 'Некорректный или слишком длинный фрагмент.'})
                    if current[key] != old:
                        return respond(409, {'error': 'Этот текст уже изменился в другой вкладке. Скопируйте свои изменения и обновите страницу.'})
                    seen.add(key)
                for change in changes:
                    if change['old'] == change['new']:
                        continue
                    spread['segments'][change['id']] = change['new']
                    spread['history'].append({'id': change['id'], 'before': change['old'], 'after': change['new'], 'time': inline_editor.stamp(), 'kind': 'restore' if restore else 'edit'})
                if restore and event.get('suggestion'):
                    spread.get('suggestions', {}).pop(event['suggestion'], None)
                inline_editor.save_edits(data)
            if restore:
                self.send_response(303)
                self.send_header('Location', f'/history/{number}?restored=1')
                self.end_headers()
            else:
                respond(200, {'ok': True})
        except (ValueError, TypeError, KeyError, UnicodeDecodeError, json.JSONDecodeError):
            respond(400, {'error': 'Не удалось прочитать запрос или файл правок.'})
        except OSError:
            respond(500, {'error': 'Не удалось записать файл правок. Изменения не сохранены.'})

    def scan_error(self, number, message, status=400):
        page = shell(f'<div class="editor"><h2>Не удалось изменить скан</h2><p>{escape(message)}</p><a class="button" href="/spread/{number}#original-scan">← Вернуться к развороту</a></div>', number)
        data = page.encode('utf-8')
        self.send_response(status)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def scan_redirect(self, number):
        self.send_response(303)
        self.send_header('Location', f'/spread/{number}#original-scan')
        self.end_headers()

    def handle_scan_upload(self, number):
        if not 1 <= number <= len(PAGES):
            return self.send_error(404)
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if self.headers.get_content_type() != 'multipart/form-data' or not 0 < length <= MAX_SCAN_BYTES + 65536:
                return self.scan_error(number, 'Выберите JPG, PNG или PDF размером до 20 МБ.', 413)
            header = ('Content-Type: ' + self.headers['Content-Type'] + '\r\nMIME-Version: 1.0\r\n\r\n').encode('ascii')
            msg = BytesParser(policy=email_policy).parsebytes(header + self.rfile.read(length))
            if not msg.is_multipart() or msg.defects:
                raise ValueError('Не удалось прочитать загруженный файл.')
            parts = list(msg.iter_parts())
            files = [part for part in parts if part.get_param('name', header='content-disposition') == 'scan' and part.get_filename()]
            if len(files) != 1 or any(part.defects for part in parts):
                raise ValueError('Выберите один файл с целым разворотом.')
            payload = files[0].get_payload(decode=True)
            if not payload or len(payload) > MAX_SCAN_BYTES:
                raise ValueError('Файл пуст или превышает 20 МБ.')
            # Decode fully before replacing any existing scan. This also checks
            # the page count and limits rendering memory for hostile inputs.
            render_replacement(payload)
            with _SCAN_LOCK:
                atomic_write(replacement_path(number), payload)
            return self.scan_redirect(number)
        except (ValueError, TypeError, UnicodeError, RuntimeError) as exc:
            return self.scan_error(number, str(exc) or 'Файл повреждён или не поддерживается.')
        except Exception:
            return self.scan_error(number, 'Не удалось полностью обработать файл. Проверьте отображаемый скан.', 500)

    def handle_scan_action(self, number):
        if not 1 <= number <= len(PAGES):
            return self.send_error(404)
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if self.headers.get_content_type() != 'application/x-www-form-urlencoded' or not 0 < length <= 4096:
                raise ValueError('Некорректный запрос.')
            params = parse_qs(self.rfile.read(length).decode('utf-8'), max_num_fields=5)
            action = params.get('action', [''])[0]
            with _SCAN_LOCK:
                if action in ('dismiss-scan', 'restore-scan-mark', 'dismiss-ocr', 'restore-ocr'):
                    kind = 'scan' if action in ('dismiss-scan', 'restore-scan-mark') else 'ocr'
                    issues = SCAN_ISSUES if kind == 'scan' else OCR_ISSUES
                    if number not in issues:
                        raise ValueError('Пометка не найдена.')
                    set_issue_dismissed(number, action.startswith('dismiss-'), kind)
                elif action in ('dismiss', 'restore-mark'):
                    # Accept submissions from tabs opened before the upgrade.
                    available = [('scan', SCAN_ISSUES), ('ocr', OCR_ISSUES)]
                    relevant = [kind for kind, issues in available if number in issues]
                    if not relevant:
                        raise ValueError('Пометка не найдена.')
                    for kind in relevant:
                        set_issue_dismissed(number, action == 'dismiss', kind)
                elif action == 'restore-scan':
                    replacement_path(number).unlink(missing_ok=True)
                else:
                    raise ValueError('Неизвестное действие.')
            return self.scan_redirect(number)
        except (ValueError, UnicodeError):
            return self.scan_error(number, 'Некорректный запрос.')
        except OSError:
            return self.scan_error(number, 'Не удалось сохранить изменение.', 500)

    def _translation_request(self, number, fields=6):
        if self.headers.get_content_type() != 'application/x-www-form-urlencoded':
            return None, ('Поддерживается только отправка формы.', 415)
        try:
            length = int(self.headers.get('Content-Length', '0'))
        except ValueError:
            return None, ('Некорректная длина запроса.', 400)
        if not 0 < length <= 200000:
            return None, ('Запрос пуст или слишком велик.', 413)
        try:
            params = parse_qs(self.rfile.read(length).decode('utf-8'), keep_blank_values=True, max_num_fields=fields)
        except (UnicodeDecodeError, ValueError):
            return None, ('Не удалось прочитать форму.', 400)
        return params, None

    def _translation_redirect(self, number, history=False, next_dest=None, q=''):
        self.send_response(303)
        if history:
            loc = f'/translation-history/{number}?restored=1'
        elif next_dest == 'parallel':
            loc = f'/parallel/{number}'
            if q:
                loc += '?q=' + quote(q)
        else:
            loc = f'/spread/{number}#translation'
        self.send_header('Location', loc)
        self.send_header('Content-Length', '0')
        self.end_headers()

    def handle_translation_post(self, number):
        if not 1 <= number <= len(PAGES):
            return self.send_error(404)
        params, error = self._translation_request(number)
        if error:
            data, status = translation_error_page(number, error[0], error[1])
            return self._html_response(data, status)
        text = params.get('text', [''])[0].replace('\r\n', '\n').replace('\r', '\n').strip()
        expected = params.get('expected', [''])[0]
        next_dest = params.get('next', [''])[0]
        q = params.get('q', [''])[0]
        if len(text) > translation.MAX_TRANSLATION_CHARS or '\x00' in text:
            data, status = translation_error_page(number, 'Перевод пуст, содержит недопустимый символ или превышает 50 000 знаков.', 400, text)
            return self._html_response(data, status)
        with _CORRECTIONS_LOCK:
            data = translation.load_edits()
            if expected != translation.revision(number, data):
                page, status = translation_error_page(number, 'Перевод уже изменён в другой вкладке. Ваши изменения не отброшены и не записаны поверх новой версии.', 409, text)
                return self._html_response(page, status)
            before = translation.current_text(number, data)
            if text != before:
                translation.record_change(data, number, text, 'edit')
                try:
                    translation.save_edits(data)
                except OSError:
                    page, status = translation_error_page(number, 'Не удалось записать файл перевода. Изменения не сохранены.', 500, text)
                    return self._html_response(page, status)
        self._translation_redirect(number, next_dest=next_dest, q=q)

    def handle_translation_restore(self, number):
        if not 1 <= number <= len(PAGES):
            return self.send_error(404)
        params, error = self._translation_request(number, fields=4)
        if error:
            return self.send_error(error[1], error[0])
        index = params.get('index', [''])[0]
        expected = params.get('expected', [''])[0]
        with _CORRECTIONS_LOCK:
            data = translation.load_edits()
            entries = data['spreads'].get(str(number), {}).get('history', [])
            if not index.isdigit() or int(index) >= len(entries):
                return self.send_error(400, 'Запись истории не найдена.')
            if expected != translation.revision(number, data):
                page, status = translation_error_page(number, 'Перевод изменился после открытия истории. Обновите историю перед восстановлением.', 409)
                return self._html_response(page, status)
            before = entries[int(index)].get('before', '')
            translation.record_change(data, number, before, 'restore')
            try:
                translation.save_edits(data)
            except OSError:
                return self.send_error(500, 'Не удалось записать файл перевода.')
        self._translation_redirect(number, history=True)

    def handle_translation_status(self, number):
        if not 1 <= number <= len(PAGES):
            return self.send_error(404)
        try:
            length = int(self.headers.get('Content-Length', '0'))
            if self.headers.get_content_type() != 'application/x-www-form-urlencoded' or not 0 < length <= 4096:
                return self.send_error(400)
            params = parse_qs(self.rfile.read(length).decode('utf-8'), keep_blank_values=True, max_num_fields=5)
            status = params.get('status', [''])[0]
            # пустая строка — снять пометку
            if status and status not in STATUS_CHOICES:
                return self.send_error(400, 'Неизвестный статус')
            set_translation_status(number, status)
            # редирект обратно в параллельную читалку с сохранением поиска
            q = params.get('q', [''])[0]
            dest = f'/parallel/{number}'
            if q:
                dest += '?q=' + quote(q)
            self.send_response(303)
            self.send_header('Location', dest)
            self.end_headers()
        except (ValueError, UnicodeDecodeError, OSError):
            self.send_error(400)

    def do_POST(self):
        if SYNC:
            SYNC.changed()
        try:
            return self._do_post()
        finally:
            if SYNC:
                SYNC.changed()

    def _do_post(self):
        path = urlsplit(self.path).path
        upload = re.fullmatch(r'/scan-upload/(\d+)', path)
        action = re.fullmatch(r'/scan-action/(\d+)', path)
        if upload:
            return self.handle_scan_upload(int(upload.group(1)))
        if action:
            return self.handle_scan_action(int(action.group(1)))
        spread_review = re.fullmatch(r'/spread-review/(\d+)', path)
        if spread_review:
            return self.handle_spread_review(int(spread_review.group(1)))
        history_review = re.fullmatch(r'/history-review/(\d+)', path)
        if history_review:
            return self.handle_history_review(int(history_review.group(1)))
        review = re.fullmatch(r'/review/(\d+)', path)
        if review:
            return self.handle_review_post(int(review.group(1)))
        translation_post = re.fullmatch(r'/translation/(\d+)', path)
        if translation_post:
            return self.handle_translation_post(int(translation_post.group(1)))
        translation_restore = re.fullmatch(r'/translation-history/(\d+)', path)
        if translation_restore:
            return self.handle_translation_restore(int(translation_restore.group(1)))
        translation_status_route = re.fullmatch(r'/translation-status/(\d+)', path)
        if translation_status_route:
            return self.handle_translation_status(int(translation_status_route.group(1)))
        api = re.fullmatch(r'/api/edits/(\d+)', path)
        restore = re.fullmatch(r'/restore/(\d+)', path)
        if api or restore:
            return self.handle_inline_post(api or restore, bool(restore))
        match = re.fullmatch(r'/edit/(\d+)', path)
        if not match or not 1 <= int(match.group(1)) <= len(PAGES):
            self.send_error(404)
            return
        number = int(match.group(1))
        if self.headers.get_content_type() != 'application/x-www-form-urlencoded':
            self.send_error(415)
            return
        try:
            length = int(self.headers.get('Content-Length', '0'))
        except ValueError:
            self.send_error(400)
            return
        if not 0 < length <= 8192:
            self.send_error(413)
            return
        try:
            params = parse_qs(self.rfile.read(length).decode('utf-8'), keep_blank_values=True, max_num_fields=10)
        except (UnicodeDecodeError, ValueError):
            self.send_error(400)
            return
        action = params.get('action', [''])[0]
        message = ''
        status = ''
        with _CORRECTIONS_LOCK:
            all_rules = load_corrections()
            rules = all_rules.get(str(number), [])
            if action == 'replace':
                old, new = params.get('old', [''])[0], params.get('new', [''])[0]
                if not old or len(old) > 300 or len(new) > 300 or any(c in old + new for c in '\r\n'):
                    message = 'Введите непустой текст для поиска и однострочную замену длиной не более 300 символов.'
                elif old == new:
                    message = 'Текст замены совпадает с исходным.'
                else:
                    token = _current_corrections.set(rules)
                    probe = []
                    probe_token = _replacement_probe.set(probe)
                    try:
                        # Match only editable text segments, never layout labels or markup.
                        render_pages(number, PAGES[number-1][1], '')
                    finally:
                        _replacement_probe.reset(probe_token)
                        _current_corrections.reset(token)
                    if not any(old in segment for segment in probe):
                        message = 'Точное совпадение не найдено в тексте разворота. Скопируйте слово или фразу из области ниже.'
                    else:
                        rules.append({'old': old, 'new': new})
                        all_rules[str(number)] = rules
                        store_corrections(all_rules)
                        status = 'saved'
            elif action == 'delete':
                index = params.get('index', [''])[0]
                if not index.isdigit() or int(index) >= len(rules):
                    message = 'Исправление не найдено. Обновите страницу и попробуйте снова.'
                else:
                    rules.pop(int(index))
                    if rules:
                        all_rules[str(number)] = rules
                    else:
                        all_rules.pop(str(number), None)
                    store_corrections(all_rules)
                    status = 'deleted'
            else:
                self.send_error(400)
                return
        if status:
            self.send_response(303)
            self.send_header('Location', f'/edit/{number}?status={status}')
            self.end_headers()
            return
        data = edit_page(number, message, error=True).encode('utf-8')
        self.send_response(400)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _html_response(self, data, status=200, head_only=False):
        self.send_response(status)
        self.send_header('Content-Type', 'text/html; charset=utf-8')
        self.send_header('Content-Length', str(len(data)))
        self.send_header('Cache-Control', 'no-store')
        self.end_headers()
        if not head_only:
            self.wfile.write(data)

    def do_HEAD(self):
        return self._handle_get(head_only=True)

    def do_GET(self):
        return self._handle_get(head_only=False)

    def _handle_get(self, head_only=False):
        parsed = urlsplit(self.path)
        path = parsed.path
        if path == '/api/sync-status':
            data = json.dumps({'state': SYNC.status() if SYNC else 'disabled'}).encode('utf-8')
            self.send_response(200)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(data)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            if not head_only:
                self.wfile.write(data)
            return
        params = parse_qs(parsed.query)
        query = params.get('q', [''])[0].strip()[:200]
        scan_match = re.fullmatch(r'/scan/(\d+)\.jpg', path)
        if scan_match:
            number = int(scan_match.group(1))
            if not 1 <= number <= len(PAGES):
                self.send_error(404, 'Spread not found')
                return
            try:
                image = scan_image(number, detail=params.get('detail') == ['1'])
            except Exception:
                self.send_error(500, 'Could not render scan')
                return
            self.send_response(200)
            self.send_header('Content-Type', 'image/jpeg')
            self.send_header('Content-Length', str(len(image)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            if not head_only:
                self.wfile.write(image)
            return
        if path == '/export/epub':
            import export_epub
            with _CORRECTIONS_LOCK:
                edits_snapshot = inline_editor.load_edits()
                rules_snapshot = load_corrections()
                epub_bytes = export_epub.build_epub_bytes(edits=edits_snapshot, rules_all=rules_snapshot)
            self.send_response(200)
            self.send_header('Content-Type', 'application/epub+zip')
            self.send_header('Content-Disposition', 'attachment; filename="John_Howard_The_State_of_the_Prisons_EN.epub"')
            self.send_header('Content-Length', str(len(epub_bytes)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            if not head_only:
                self.wfile.write(epub_bytes)
            return
        if path == '/export/docx':
            import export_docx
            with _CORRECTIONS_LOCK:
                edits_snapshot = inline_editor.load_edits()
                rules_snapshot = load_corrections()
                docx_bytes = export_docx.build_docx_bytes(edits=edits_snapshot, rules_all=rules_snapshot)
            self.send_response(200)
            self.send_header('Content-Type', 'application/vnd.openxmlformats-officedocument.wordprocessingml.document')
            self.send_header('Content-Disposition', 'attachment; filename="John_Howard_The_State_of_the_Prisons_EN_A4.docx"')
            self.send_header('Content-Length', str(len(docx_bytes)))
            self.send_header('Cache-Control', 'no-store')
            self.end_headers()
            if not head_only:
                self.wfile.write(docx_bytes)
            return
        if path == '/followup':
            return self._html_response(followup_page().encode('utf-8'), head_only=head_only)
        if path == '/go':
            number = params.get('spread', ['1'])[0]
            dest = '/spread/' + number if number.isdigit() and 1 <= int(number) <= len(PAGES) else '/'
            self.send_response(303)
            self.send_header('Location', dest)
            self.end_headers()
            return
        omission_match = re.fullmatch(r'/omissions/(\d+)', path)
        if omission_match:
            number = int(omission_match.group(1))
            if not 1 <= number <= len(PAGES):
                self.send_error(404, 'Spread not found')
                return
            return self._html_response(omissions_page(number).encode('utf-8'), head_only=head_only)
        review_match = re.fullmatch(r'/review/(\d+)', path)
        history_match = re.fullmatch(r'/history/(\d+)', path)
        edit_match = re.fullmatch(r'/edit/(\d+)', path)
        translation_history_match = re.fullmatch(r'/translation-history/(\d+)', path)
        parallel_match = re.fullmatch(r'/parallel/(\d+)', path)
        if translation_history_match:
            number = int(translation_history_match.group(1))
            if not 1 <= number <= len(PAGES):
                self.send_error(404, 'Spread not found')
                return
            page = translation_history_page(number, 'Предыдущий вариант восстановлен; история сохранена.' if 'restored' in params else '')
        elif review_match:
            number = int(review_match.group(1))
            if not has_review(number):
                self.send_error(404, 'Suggestions not available')
                return
            page = review_page(number)
        elif history_match:
            number = int(history_match.group(1))
            if not 1 <= number <= len(PAGES):
                self.send_error(404, 'Spread not found')
                return
            page = history_page(number, 'Предыдущий текст восстановлен.' if 'restored' in params else '')
        elif edit_match:
            number = int(edit_match.group(1))
            if not 1 <= number <= len(PAGES):
                self.send_error(404, 'Spread not found')
                return
            messages = {'saved': 'Исправление сохранено.', 'deleted': 'Исправление отменено.'}
            page = edit_page(number, messages.get(params.get('status', [''])[0], ''))
        elif parallel_match:
            number = int(parallel_match.group(1))
            if not 1 <= number <= len(PAGES):
                self.send_error(404, 'Spread not found')
                return
            return self._html_response(parallel_page(number, query).encode('utf-8'), head_only=head_only)
        elif path == '/' or re.fullmatch(r'/spread/\d+', path):
            number = 1 if path == '/' else int(path.rsplit('/', 1)[1])
            if not 1 <= number <= len(PAGES):
                self.send_error(404, 'Spread not found')
                return
            page = reader_page(number, query)
        elif path == '/search':
            page = search_page(query)
        elif path == '/quality':
            page = quality_page()
        elif re.fullmatch(r'/govard\d{3}\.pdf', path) or re.fullmatch(r'/ocr_review/\d+_[01]\.txt', path):
            return super().do_HEAD() if head_only else super().do_GET()
        else:
            self.send_error(404)
            return
        return self._html_response(page.encode('utf-8'), head_only=head_only)

if __name__ == '__main__':
    SYNC = sync_reader.ReaderSync(ROOT, (_CORRECTIONS_LOCK, _SCAN_LOCK))
    SYNC.start()
    port = int(os.environ.get('PORT', '8080'))
    print(f'Book reader: http://0.0.0.0:{port}/ ({len(PAGES)} spreads)', flush=True)
    ThreadingHTTPServer(('0.0.0.0', port), Handler).serve_forever()
