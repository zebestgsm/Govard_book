"""Regression tests for the reader; tests never modify the user's edits."""
import json
import shutil
import subprocess
import tempfile
import threading
import unittest
import urllib.error
import urllib.parse
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
import sys
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import inline_editor
import reader
import translation


class ReaderHTTPTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = ThreadingHTTPServer(('127.0.0.1', 0), reader.Handler)
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()
        cls.log_patch = patch.object(reader.Handler, 'log_message', lambda *args, **kwargs: None)
        cls.log_patch.start()
        cls.base = f'http://127.0.0.1:{cls.server.server_port}'

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.thread.join()
        cls.log_patch.stop()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.patches = [patch.object(inline_editor, 'EDITS_FILE', root / 'text_edits.json'),
                        patch.object(reader, 'CORRECTIONS_FILE', root / 'corrections.json'),
                        patch.object(reader, 'QUALITY_FILE', root / 'scan_quality.json'),
                        patch.object(reader, 'SCAN_OVERRIDES', root / 'scan_overrides'),
                        patch.object(translation, 'EDITS_FILE', root / 'translation_edits.json')]
        for item in self.patches:
            item.start()
        reader.dismissed_issues.cache_clear()

    def tearDown(self):
        reader.dismissed_issues.cache_clear()
        for item in reversed(self.patches):
            item.stop()
        self.tmp.cleanup()

    def request(self, path, data=None, content_type=None, method=None):
        headers = {'Content-Type': content_type} if content_type else {}
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req) as response:
                return response.status, response.read().decode('utf-8', errors='replace')
        except urllib.error.HTTPError as error:
            return error.code, error.read().decode('utf-8', errors='replace')

    def save(self, number, changes):
        payload = json.dumps({'edits': changes}).encode('utf-8')
        return self.request(f'/api/edits/{number}', payload, 'application/json')

    def form(self, path, data):
        return self.request(path, urllib.parse.urlencode(data).encode(), 'application/x-www-form-urlencoded')

    def test_search_uses_visible_cells_and_never_joins_unrelated_segments(self):
        self.assertIn('РАЗВОРОТ 002', reader.search_page('First Foreign Journey, 1775'))
        _, segments = reader.segment_state(2)
        self.assertEqual(segments['s13'], 'Journeys')
        self.assertEqual(segments['s14'], 'Miles')
        self.assertNotIn('РАЗВОРОТ 002', reader.search_page('Journeys Miles'))

    def test_edit_conflict_search_and_scope(self):
        _, segments = reader.segment_state(1)
        key, old = next((k, v) for k, v in segments.items() if 'coined' in v)
        new = old.replace('coined', 'unique-corrected-phrase', 1)
        self.assertEqual(self.save(1, [{'id': key, 'old': old, 'new': new}])[0], 200)
        self.assertIn('unique-corrected-phrase', self.request('/spread/1')[1])
        self.assertNotIn('unique-corrected-phrase', self.request('/spread/2')[1])
        self.assertIn('РАЗВОРОТ 001', reader.search_page('unique-corrected-phrase'))
        self.assertEqual(self.save(1, [{'id': key, 'old': old, 'new': 'stale'}])[0], 409)
        self.assertIn('unique-corrected-phrase', self.request('/spread/1')[1])

    def test_multiline_history_restores_without_roundtrip_of_text(self):
        _, segments = reader.segment_state(1)
        key, old = next((k, v) for k, v in segments.items() if 'coined' in v)
        new = old.replace('coined', 'first line\nsecond line', 1)
        self.assertEqual(self.save(1, [{'id': key, 'old': old, 'new': new}])[0], 200)
        history = self.request('/history/1')[1]
        self.assertNotIn('name="expected"', history)
        self.assertEqual(self.form('/restore/1', {'index': 0})[0], 200)
        self.assertEqual(reader.segment_state(1)[1][key], old)
        self.assertEqual(len(inline_editor.load_edits()['spreads']['1']['history']), 2)

    def test_stale_restore_is_rejected(self):
        _, segments = reader.segment_state(1)
        key, original = next((k, v) for k, v in segments.items() if 'coined' in v)
        first = original.replace('coined', 'first', 1)
        second = first.replace('first', 'second', 1)
        self.assertEqual(self.save(1, [{'id': key, 'old': original, 'new': first}])[0], 200)
        self.assertEqual(self.save(1, [{'id': key, 'old': first, 'new': second}])[0], 200)
        self.assertEqual(self.form('/restore/1', {'index': 0})[0], 409)
        self.assertEqual(reader.segment_state(1)[1][key], second)

    def test_accept_and_restore_suggestion(self):
        # Every earlier spread is now transcribed by hand, so the automated
        # comparison no longer matches live text. Exercise the flow with a
        # suggestion built against the current segment instead.
        number = 160
        _, segments = reader.segment_state(number)
        segment_id, original = next((key, value) for key, value in segments.items()
                                    if 'the' in value and len(value) > 200)
        at = original.index('the ')
        suggestion = {'id': '160-1', 'segment': segment_id,
                      'old': original[at:at + 30], 'new': original[at:at + 30].replace('the ', 'the  ')}
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / 'suggestions.json'
            path.write_text(json.dumps({'160': [suggestion]}), encoding='utf-8')
            with patch.object(reader, 'OCR_REVIEW_FILE', path):
                self.assertEqual(self.form(f'/review/{number}', {'id': suggestion['id'], 'action': 'accept'})[0], 200)
                state = inline_editor.load_edits()['spreads'][str(number)]
                self.assertEqual(state['suggestions'][suggestion['id']]['status'], 'accepted')
                self.assertEqual(self.form(f'/restore/{number}', {'index': len(state['history']) - 1})[0], 200)
        self.assertNotIn(suggestion['id'], inline_editor.load_edits()['spreads'][str(number)]['suggestions'])

    def test_static_access_is_restricted(self):
        for method in ('GET', 'HEAD'):
            for path in ('/text_edits.json', '/corrections.json', '/reader.py', '/.git/HEAD', '/ocr_review/suggestions.json'):
                self.assertEqual(self.request(path, method=method)[0], 404, (method, path))
        self.assertEqual(self.request('/govard001.pdf')[0], 200)
        self.assertEqual(self.request('/ocr_review/1_1.txt')[0], 200)

    def upload_scan(self, number, payload, name='scan.pdf'):
        boundary = 'test-boundary-123'
        body = (f'--{boundary}\r\nContent-Disposition: form-data; name="scan"; filename="{name}"\r\n'
                'Content-Type: application/octet-stream\r\n\r\n').encode() + payload + f'\r\n--{boundary}--\r\n'.encode()
        return self.request(f'/scan-upload/{number}', body, f'multipart/form-data; boundary={boundary}')

    def test_front_spreads_spacing_and_footnote_with_saved_edits(self):
        # Previously saved partial OCR corrections take priority over the clean
        # transcription; corrections must be saved to the history as well.
        examples = {1: ('s2', 'express a modern idea, and', 'classes in his day was a more'),
                    2: ('s3', 'Courage, for instance, had', 'gaol-fever¹ was not only'),
                    3: ('s11', 'Minor poets forsook their birthday', 'while in 1780, when Howard')}
        for number, (segment, first, second) in examples.items():
            current = reader.segment_state(number)[1][segment]
            self.assertIn(first, current)
            self.assertIn(second, current)
            self.assertEqual(self.save(number, [{'id': segment, 'old': current, 'new': current + ' '}])[0], 200)
            self.assertEqual(reader.segment_state(number)[1][segment], current + ' ')
            self.assertEqual(inline_editor.load_edits()['spreads'][str(number)]['history'][-1]['before'], current)
        page = self.request('/spread/2')[1]
        self.assertIn('href="#footnote-2-s6-1"', page)
        self.assertIn('id="footnote-2-s6-1"', page)
        self.assertIn('might have thought his work well done', page)

    def test_history_review_decisions_persist_without_changing_text(self):
        original = reader.segment_state(1)[1]['s2']
        revised = original + ' corrected'
        self.assertEqual(self.save(1, [{'id': 's2', 'old': original, 'new': revised}])[0], 200)
        entry = inline_editor.load_edits()['spreads']['1']['history'][0]
        first_token = reader.history_review_token(entry)
        page = self.request('/history/1')[1]
        self.assertIn('Ожидает вашего решения', page)
        self.assertIn('name="review_token"', page)
        def decide(token, decision):
            return self.form('/history-review/1', {'index': '0', 'review_token': token, 'decision': decision})
        self.assertEqual(decide(first_token, 'accepted')[0], 200)
        self.assertEqual(reader.segment_state(1)[1]['s2'], revised)
        self.assertIn('Вы приняли', self.request('/history/1')[1])
        self.assertEqual(decide(first_token, 'rejected')[0], 409)
        entry = inline_editor.load_edits()['spreads']['1']['history'][0]
        self.assertEqual(decide(reader.history_review_token(entry), 'rejected')[0], 200)
        self.assertIn('требуется продолжить исправление', self.request('/history/1')[1])
        self.assertIn('/history/1#history-0', self.request('/followup')[1])
        # Further editing does not silently close the outstanding decision.
        self.assertEqual(self.save(1, [{'id': 's2', 'old': revised, 'new': revised + '!'}])[0], 200)
        self.assertIn('/history/1#history-0', self.request('/followup')[1])
        entry = inline_editor.load_edits()['spreads']['1']['history'][0]
        self.assertEqual(decide(reader.history_review_token(entry), 'pending')[0], 200)
        self.assertNotIn('/history/1#history-0', self.request('/followup')[1])
        self.assertEqual(self.form('/restore/1', {'index': '1'})[0], 200)
        entry = inline_editor.load_edits()['spreads']['1']['history'][0]
        self.assertEqual([e['after'] for e in entry['review_history']], ['accepted', 'rejected', 'pending'])
        self.assertEqual(reader.segment_state(1)[1]['s2'], revised)
        self.assertEqual(self.form('/restore/1', {'index': '0'})[0], 200)
        self.assertEqual(reader.segment_state(1)[1]['s2'], original)

    def test_spread_review_workflow_and_safe_restore(self):
        for n in (1, 2, 3, 107, 165):
            page = self.request(f'/spread/{n}')[1]
            for label in ('Решение по развороту', 'Принять', 'Доработать', 'Вернуть предыдущее'):
                self.assertIn(label, page)
        def state(n=1):
            return inline_editor.load_edits()['spreads'].get(str(n), {}).get('spread_review', {})
        def decision(action, token=None):
            return self.form('/spread-review/1', {'action': action, 'token': token or reader.history_review_token(state())})
        initial = reader.segment_state(1)[1]['s2']
        stale = reader.history_review_token(state())
        self.assertEqual(decision('start')[0], 200)
        self.assertEqual(decision('accept', stale)[0], 409)
        self.assertEqual(self.save(1, [{'id': 's2', 'old': initial, 'new': initial + ' changed'}])[0], 200)
        self.assertEqual(decision('finish')[0], 200)
        self.assertIn('ожидает вашего решения', self.request('/spread/1')[1])
        self.assertEqual(decision('needs_work')[0], 200)
        self.assertIn('/spread/1#spread-review', self.request('/followup')[1])
        self.assertEqual(decision('accept')[0], 200)
        self.assertNotIn('/spread/1#spread-review', self.request('/followup')[1])
        self.assertEqual(decision('restore')[0], 200)
        self.assertEqual(reader.segment_state(1)[1]['s2'], initial)
        self.assertEqual(inline_editor.load_edits()['spreads']['1']['history'][-1]['kind'], 'restore')
        self.assertEqual(state()['state'], 'restored')
        # A later change to a modified segment must not be overwritten.
        self.assertEqual(decision('start')[0], 200)
        self.assertEqual(self.save(1, [{'id': 's2', 'old': initial, 'new': initial + ' one'}])[0], 200)
        self.assertEqual(decision('finish')[0], 200)
        self.assertEqual(self.save(1, [{'id': 's2', 'old': initial + ' one', 'new': initial + ' two'}])[0], 200)
        self.assertEqual(decision('restore')[0], 409)
        self.assertEqual(reader.segment_state(1)[1]['s2'], initial + ' two')
        self.assertEqual(state()['state'], 'ready')
        self.assertEqual(len(state()['cycles']), 1)

    def test_spread_review_without_prior_snapshot(self):
        token = reader.history_review_token({})
        self.assertEqual(self.form('/spread-review/2', {'action': 'needs_work', 'token': token})[0], 200)
        page = self.request('/spread/2')[1]
        self.assertIn('Требует продолжения исправлений', page)
        self.assertIn('value="restore" disabled', page)
        self.assertIn('/spread/2#spread-review', self.request('/followup')[1])

    def test_spread_14_restored_running_heads_preserve_segment_ids(self):
        html, segments = reader.segment_state(14)
        self.assertEqual(html.count('<span class="running-title">BAD CUSTOMS IN PRISONS</span>'), 2)
        self.assertIn('Into the horrors of the gloomy jail?', segments['s1'])
        self.assertTrue(segments['s3'].startswith('prison, 20th March'))
        old = segments['s1']
        self.assertEqual(self.save(14, [{'id': 's1', 'old': old, 'new': old.replace('horrors', 'horrors corrected')}])[0], 200)
        self.assertIn('horrors corrected of the gloomy jail', reader.segment_state(14)[1]['s1'])

    def test_spread_17_tables_have_no_invented_or_bold_headers(self):
        page = self.request('/spread/17')[1]
        self.assertIn('.spread-17 .fee-table .restored-row:first-child{font-weight:normal;border-bottom:1px solid #e7e3d9}', page)
        self.assertNotIn('data-editorial-caption', page)
        self.assertNotIn('editorial-header', page)
        rendered, _ = reader.segment_state(17)
        self.assertEqual(rendered.count('role="table"'), 3)
        self.assertNotIn('role="columnheader"', rendered)

    def test_spread_18_restored_heading_and_running_head(self):
        _, segments = reader.segment_state(18)
        original = segments['s2']
        self.assertEqual(self.save(18, [{'id': 's2', 'old': original, 'new': 'SITUATION\n\n' + original.lstrip()}])[0], 200)
        rendered, segments = reader.segment_state(18)
        self.assertIn('<span class="restored-heading">SITUATION</span>', rendered)
        self.assertEqual(segments['s2'], 'SITUATION\n\n' + original.lstrip())
        self.assertEqual(rendered.count('PROPOSED IMPROVEMENTS'), 2)
        self.assertIn('href="#footnote-18-s3-1"', rendered)

    def test_spread_18_fold_words_are_highlighted_without_changing_text(self):
        from html.parser import HTMLParser
        class Text(HTMLParser):
            def __init__(self): super().__init__(); self.parts = []
            def handle_data(self, text): self.parts.append(text)
        _, segments = reader.segment_state(18)
        for key in ('s0', 's1', 's2', 's3'):
            html = inline_editor.render_verified_block(segments[key], 18, key, '')
            self.assertIn('class="scan-fold-word"', html)
            parser = Text(); parser.feed(html)
            self.assertEqual(''.join(parser.parts), segments[key])
        html = inline_editor.render_verified_block(segments['s0'], 18, 's0', 'lamented')
        self.assertIn('<strong class="scan-fold-word"><mark>lamented</mark></strong>', html)
        edited = segments['s0'].replace('being cherished,', 'being treasured,')
        self.assertNotIn('<strong class="scan-fold-word">treasured</strong>', inline_editor.render_verified_block(edited, 18, 's0', ''))
        self.assertIn('Жирным отмечены слова', self.request('/spread/18')[1])

    def test_spread_20_section_heading_remains_editable_text(self):
        _, segments = reader.segment_state(20)
        original = segments['s5']
        self.assertEqual(self.save(20, [{'id': 's5', 'old': original, 'new': 'REGULATIONS\n\n' + original.lstrip()}])[0], 200)
        rendered, segments = reader.segment_state(20)
        self.assertIn('<span class="restored-heading">REGULATIONS</span>', rendered)
        self.assertTrue(segments['s5'].startswith('REGULATIONS\n\n'))

    def test_spread_21_fourth_footnote_link_and_editing(self):
        html = inline_editor.render_verified_block('Glasgow⁴ said it.\n\n⁴ The note.', 21, 's8', '')
        self.assertIn('href="#footnote-21-s8-4"', html)
        self.assertIn('id="footnote-21-s8-4"', html)
        self.assertEqual(inline_editor.render_verified_block('ordinary ⁴ text', 22, 's8', ''), '<span class="verified-paragraph">ordinary ⁴ text</span>')

    def test_spreads_22_23_restored_and_notes_linked(self):
        for number, refs in ((22, (('s1', 's2', '1'), ('s1', 's2', '2'), ('s1', 's2', '3'), ('s11', 's11', '1'))),
                             (23, (('s1', 's1', '1'), ('s10', 's10', '1'), ('s10', 's10', '2'), ('s10', 's10', '3')))):
            rendered, segments = reader.segment_state(number)
            for source, target, note in refs:
                self.assertIn(f'href="#footnote-{number}-{target}-{note}"', rendered)
                self.assertIn(f'id="footnote-{number}-{target}-{note}"', rendered)
            self.assertTrue(segments['s1'].startswith('the sick.' if number == 22 else 'according to the act,'))
            self.assertNotIn('☑ OCR', reader.quality_label(number))
        self.assertIn('Visitants who are there', reader.segment_state(22)[1]['s11'])
        self.assertIn('taken care of by the same gentlemen', reader.segment_state(23)[1]['s1'])

    def test_spread_24_restores_text_and_page_local_notes(self):
        rendered, segments = reader.segment_state(24)
        self.assertIn('Sir John Pringle observes, p. 51', segments['s1'])
        self.assertIn('prayers. This would divert them', segments['s7'])
        for segment, number in (('s1', '1'), ('s1', '2'), ('s7', '1')):
            self.assertIn(f'href="#footnote-24-{segment}-{number}"', rendered)
            self.assertIn(f'id="footnote-24-{segment}-{number}"', rendered)

    def test_spread_25_footnote_continues_on_right_page(self):
        rendered, segments = reader.segment_state(25)
        self.assertIn('href="#footnote-25-s4-1"', rendered)
        self.assertIn('id="footnote-25-s4-1"', rendered)
        self.assertIn('id="footnote-25-s9-1"', rendered)
        self.assertIn('footnote-continuation', rendered)
        self.assertTrue(segments['s9'].startswith('of each of the two smaller fines'))
        self.assertIn('href="#footnote-25-s10-2"', rendered)
        self.assertIn('id="footnote-25-s10-2"', rendered)

    def test_spreads_26_28_heading_and_cross_page_footnotes(self):
        h26, s26 = reader.segment_state(26)
        self.assertIn('<span class="restored-heading">BRIDEWELLS</span>', h26)
        self.assertIn('id="footnote-26-s5-2"', h26)
        self.assertTrue(s26['s5'].startswith('orders . . . are hung up'))
        self.assertIn('href="#footnote-26-s6-1"', h26)
        h27, s27 = reader.segment_state(27)
        self.assertIn('href="#footnote-27-s9-5"', h27)
        self.assertIn('id="footnote-27-s9-5"', h27)
        self.assertTrue(s27['s9'].endswith('as of'))
        h28, s28 = reader.segment_state(28)
        self.assertIn('id="footnote-28-s5-5"', h28)
        self.assertTrue(s28['s5'].startswith('oak.'))
        self.assertIn('href="#footnote-28-s6-2"', h28)

    def test_spreads_29_31_section_and_footnotes(self):
        h29, s29 = reader.segment_state(29)
        self.assertIn('href="#footnote-29-s10-4"', h29)
        self.assertIn('id="footnote-29-s10-4"', h29)
        self.assertTrue(s29['s9'].endswith('charged;'))
        h30, s30 = reader.segment_state(30)
        self.assertTrue(s30['s1'].startswith('and was preparing'))
        self.assertIn('href="#footnote-30-s3-2"', h30)
        h31, s31 = reader.segment_state(31)
        for title in ('SECTION IV', 'AN ACCOUNT OF FOREIGN PRISONS', 'HOLLAND'):
            self.assertIn('<span class="restored-heading">' + title + '</span>', h31)
        self.assertIn('href="#footnote-31-s4-1"', h31)
        self.assertTrue(s31['s3'].startswith('cleaned.'))

    def test_spread_33_diet_note_and_beer_table_round_trip(self):
        from html.parser import HTMLParser
        class Text(HTMLParser):
            def __init__(self): super().__init__(); self.parts = []
            def handle_data(self, text): self.parts.append(text)
        _, segments = reader.segment_state(33)
        value = segments['s7']
        html = inline_editor.render_verified_block(value, 33, 's7', '')
        self.assertIn('href="#footnote-33-s7-1"', html)
        self.assertIn('id="footnote-33-s7-1"', html)
        self.assertIn('role="table" aria-label="Daily beer allowance in cans"', html)
        self.assertIn('role="columnheader"', html)
        self.assertIn('\t2½', value)
        parser = Text(); parser.feed(html)
        self.assertEqual(''.join(parser.parts), value)
        self.assertIn('href="#footnote-34-s11-2"', reader.segment_state(34)[0])

    def test_spreads_35_37_table_verse_and_diet_notes(self):
        from html.parser import HTMLParser
        class Text(HTMLParser):
            def __init__(self): super().__init__(); self.parts = []
            def handle_data(self, text): self.parts.append(text)
        h35, s35 = reader.segment_state(35)
        self.assertIn('aria-label="Executions at Amsterdam, 1693–1766"', h35)
        self.assertNotIn('role="columnheader"', h35)
        self.assertIn('<span class="book-verse">Virtutis est domare', h35)
        block = inline_editor.render_verified_block(s35['s1'], 35, 's1', '')
        parser = Text(); parser.feed(block)
        self.assertEqual(''.join(parser.parts), s35['s1'])
        self.assertIn('href="#footnote-36-s9-1"', reader.segment_state(36)[0])
        self.assertIn('href="#footnote-37-s1-1"', reader.segment_state(37)[0])
        self.assertIn('href="#footnote-37-s9-3"', reader.segment_state(37)[0])

    def test_spreads_38_40_germany_and_footnotes(self):
        h38, s38 = reader.segment_state(38)
        self.assertIn('<span class="restored-heading">GERMANY</span>', h38)
        self.assertTrue(s38['s1'].endswith('magistrates,'))
        self.assertTrue(s38['s11'].startswith('he may take in as boarders'))
        h39, s39 = reader.segment_state(39)
        self.assertIn('href="#footnote-39-s1-1"', h39)
        self.assertIn('six sous (3¼d.)', s39['s8'])
        self.assertIn('two marien grosche (or 2½d.)', s39['s8'])
        h40, s40 = reader.segment_state(40)
        self.assertIn('href="#footnote-40-s6-1"', h40)
        self.assertTrue(s40['s6'].endswith('Of Torture.'))

    def test_spreads_41_43_prose_and_note(self):
        _, s41 = reader.segment_state(41)
        self.assertTrue(s41['s1'].endswith('keys to the'))
        self.assertTrue(s41['s8'].startswith('turnkey.'))
        h42, s42 = reader.segment_state(42)
        self.assertIn('href="#footnote-42-s8-1"', h42)
        self.assertIn('peeled barley, oats or buck-wheat', s42['s1'])
        h43, s43 = reader.segment_state(43)
        self.assertIn('<span class="restored-heading">SWEDEN</span>', h43)
        self.assertIn('since 1771, whipping, and slavery for life', s43['s1'])
        self.assertTrue(s43['s13'].endswith('When'))

    def test_spreads_44_46_prose_and_footnotes(self):
        h44, s44 = reader.segment_state(44)
        self.assertIn('href="#footnote-44-s1-1"', h44)
        self.assertIn('href="#footnote-44-s7-1"', h44)
        self.assertIn('the cellar still open', s44['s1'])
        h45, s45 = reader.segment_state(45)
        for number in ('1', '2', '3'):
            self.assertIn('href="#footnote-45-s11-' + number + '"', h45)
        self.assertIn('salary of £50 per annum', s45['s1'])
        _, s46 = reader.segment_state(46)
        self.assertTrue(s46['s1'].endswith('deserters, and criminals'))
        self.assertTrue(s46['s10'].startswith('of various sorts'))

    def test_spreads_47_49_prose_and_footnotes(self):
        h47, s47 = reader.segment_state(47)
        self.assertIn('href="#footnote-47-s8-1"', h47)
        self.assertIn('For some months at first they are allowed meat', s47['s1'])
        h48, s48 = reader.segment_state(48)
        self.assertIn('href="#footnote-48-s1-1"', h48)
        self.assertIn('href="#footnote-48-s9-1"', h48)
        self.assertIn('the prisoners subsisting chiefly by charitable contributions', s48['s9'])
        h49, s49 = reader.segment_state(49)
        self.assertIn('href="#footnote-49-s6-1"', h49)
        self.assertIn('twenty copecks (6½d.)', s49['s1'])
        self.assertIn('two grosche (3¼d.)', s49['s6'])

    def test_spreads_50_52_and_missing_scan_notice(self):
        h50, s50 = reader.segment_state(50)
        for number in ('1', '2', '3'):
            self.assertIn('href="#footnote-50-s7-' + number + '"', h50)
        self.assertIn('<span class="restored-heading">GERMANY</span>', h50)
        h51, s51 = reader.segment_state(51)
        self.assertIn('href="#footnote-51-s1-1"', h51)
        self.assertIn('href="#footnote-51-s11-2"', h51)
        self.assertIn('страницы 86–87', reader.reader_page(50))
        self.assertIn('страницы 86–87', reader.reader_page(51))
        h52, s52 = reader.segment_state(52)
        self.assertIn('href="#footnote-52-s6-2"', h52)
        self.assertIn('book-verse inscription', h52)
        self.assertIn('JUSTITIÆ ET CLEMENTIÆ', s52['s6'])
        self.assertTrue(s52['s1'].endswith('other public buildings.'))

    def test_arabic_numbered_footnotes_are_styled_and_links_resolve(self):
        from html.parser import HTMLParser
        class Text(HTMLParser):
            def __init__(self):
                super().__init__()
                self.text = ''
            def handle_data(self, data):
                self.text += data
        for number, targets in {
            42: [('s8', '1')], 44: [('s1', '1'), ('s7', '1')],
            45: [('s11', '1'), ('s11', '2'), ('s11', '3')],
            47: [('s8', '1')], 48: [('s1', '1'), ('s9', '1')],
            49: [('s6', '1')], 50: [('s7', '1'), ('s7', '2'), ('s7', '3')],
            51: [('s1', '1'), ('s11', '1'), ('s11', '2')],
            52: [('s1', '1'), ('s6', '1'), ('s6', '2')],
        }.items():
            html, segments = reader.segment_state(number)
            for segment, note in targets:
                target = f'footnote-{number}-{segment}-{note}'
                self.assertIn(f'href="#{target}"', html)
                self.assertIn(f'class="book-footnote verified-footnote" id="{target}"', html)
                block = inline_editor.render_verified_block(segments[segment], number, segment, '')
                parser = Text()
                parser.feed(block)
                self.assertEqual(parser.text, segments[segment])
        ordinary = inline_editor.render_verified_block('1 This is numbered prose.', 42, 's1', '')
        self.assertIn('verified-paragraph', ordinary)
        self.assertNotIn('verified-footnote', ordinary)
        self.assertIn('font-size:.78em', reader.reader_page(42))

    def test_spreads_53_55_inscriptions_and_footnotes(self):
        h53, s53 = reader.segment_state(53)
        self.assertIn('href="#footnote-53-s7-1"', h53)
        self.assertIn('class="book-footnote verified-footnote" id="footnote-53-s7-1"', h53)
        self.assertIn('Domine, cum veneris judicare', s53['s7'])
        h54, s54 = reader.segment_state(54)
        self.assertEqual(h54.count('book-verse inscription'), 5)
        self.assertIn('INSTRUCTI REIPUBLICÆ SERVIANT.', s54['s1'])
        h55, s55 = reader.segment_state(55)
        for segment in ('s1', 's8'):
            for number in ('1', '2'):
                target = f'footnote-55-{segment}-{number}'
                self.assertIn(f'href="#{target}"', h55)
                self.assertIn(f'class="book-footnote verified-footnote" id="{target}"', h55)
        self.assertIn('From the heat of the climate', s55['s8'])
        self.assertIn('350,061', s55['s1'])

    def test_spreads_56_58_headings_and_footnotes(self):
        for number, destinations in {
            56: [('s1', '1'), ('s1', '2'), ('s1', '3')],
            57: [('s1', '1'), ('s6', '1'), ('s6', '2')],
            58: [('s1', '1'), ('s10', '1'), ('s10', '2')],
        }.items():
            html, segments = reader.segment_state(number)
            for segment, note in destinations:
                target = f'footnote-{number}-{segment}-{note}'
                self.assertIn(f'href="#{target}"', html)
                self.assertIn(f'class="book-footnote verified-footnote" id="{target}"', html)
        h57, s57 = reader.segment_state(57)
        self.assertIn('<span class="restored-heading">GENEVA</span>', h57)
        self.assertIn('<span class="restored-heading">SWITZERLAND</span>', h57)
        self.assertIn('two feet five inches by one foot five', s57['s1'])
        self.assertIn('a hundred to two hundred', reader.segment_state(54)[1]['s5'])

    def test_spreads_59_61_heading_inscription_and_footnotes(self):
        for number, destinations in {59: [('s1', '1'), ('s1', '2'), ('s9', '1')], 60: [('s1', '1')]}.items():
            html, segments = reader.segment_state(number)
            for segment, note in destinations:
                target = f'footnote-{number}-{segment}-{note}'
                self.assertIn(f'href="#{target}"', html)
                self.assertIn(f'class="book-footnote verified-footnote" id="{target}"', html)
        h59, s59 = reader.segment_state(59)
        self.assertIn('<span class="restored-heading">GERMANY</span>', h59)
        h60, s60 = reader.segment_state(60)
        self.assertIn('book-verse inscription', h60)
        self.assertIn('upon bread and water can work hard', s60['s13'])
        _, s61 = reader.segment_state(61)
        self.assertTrue(s61['s8'].startswith('we should not despair'))

    def test_spreads_62_64_notes_regulations_and_list(self):
        h62, s62 = reader.segment_state(62)
        for segment in ('s1', 's5'):
            target = f'footnote-62-{segment}-1'
            self.assertIn(f'href="#{target}"', h62)
            self.assertIn(f'class="book-footnote verified-footnote" id="{target}"', h62)
        self.assertIn('<span class="restored-heading">AUSTRIAN FLANDERS</span>', h62)
        self.assertIn('regulation-extract', h62)
        h63, s63 = reader.segment_state(63)
        self.assertIn('regulation-extract', h63)
        self.assertIn('no prisoners sleep underground', s63['s10'])
        h64, s64 = reader.segment_state(64)
        self.assertIn('class="book-footnote verified-footnote" id="footnote-64-s1-1"', h64)
        self.assertIn('class="book-list"', h64)
        self.assertIn('14. Punishment for the default.', s64['s7'])

    def test_spreads_65_67_headings_and_notes(self):
        for number, destinations in {66: [('s1', '1')], 67: [('s1', '1'), ('s1', '2'), ('s5', '1')]}.items():
            html, segments = reader.segment_state(number)
            for segment, note in destinations:
                target = f'footnote-{number}-{segment}-{note}'
                self.assertIn(f'href="#{target}"', html)
                self.assertIn(f'class="book-footnote verified-footnote" id="{target}"', html)
        h66, s66 = reader.segment_state(66)
        self.assertIn('<span class="restored-heading">PORTUGAL</span>', h66)
        h67, s67 = reader.segment_state(67)
        self.assertIn('<span class="restored-heading">SPAIN</span>', h67)
        self.assertIn('three hundred and nine men and five hundred and forty-seven women', s67['s5'])
        self.assertTrue(reader.segment_state(65)[1]['s5'].endswith('In consequence of this vile policy I'))

    def test_spreads_68_70_diet_and_text(self):
        html, segments = reader.segment_state(68)
        self.assertIn('href="#footnote-68-s2-1"', html)
        self.assertIn('id="footnote-68-s2-1"', html)
        self.assertIn('href="#footnote-68-s6-2"', html)
        self.assertIn('id="footnote-68-s6-2"', html)
        self.assertIn('verified-footnote diet-note', html)
        self.assertIn('²ollas', segments['s3'])
        h69, s69 = reader.segment_state(69)
        self.assertIn('<span class="restored-heading">FRENCH FLANDERS AND FRANCE</span>', h69)
        self.assertIn('AN ACCOUNT OF FOREIGN PRISONS', s69['s0'])
        _, s70 = reader.segment_state(70)
        self.assertIn('offensive smell which I had often perceived', s70['s10'])

    def test_spreads_71_73_prose_and_notes(self):
        h71, s71 = reader.segment_state(71)
        self.assertIn('a contagious disease', s71['s1'])
        self.assertIn('data-edit-id="s5"><span class="verified-paragraph">FRANCE', h71)
        h72, s72 = reader.segment_state(72)
        self.assertIn('the debtor pays no costs of arrests', s72['s1'])
        self.assertIn('<span class="running-title">FRANCE</span>', h72)
        h73, s73 = reader.segment_state(73)
        self.assertIn('href="#footnote-73-s7-1"', h73)
        self.assertIn('href="#footnote-73-s12-1"', h73)
        self.assertIn('id="footnote-73-s7-1"', h73)
        self.assertIn('id="footnote-73-s12-1"', h73)
        self.assertIn('role="table" aria-label="Prisoners in the Grand Châtelet"', h73)
        self.assertIn('Total\t305', s73['s7'])

    def test_spreads_74_76_cross_page_notes(self):
        h74, s74 = reader.segment_state(74)
        self.assertIn('href="#footnote-74-s7-1"', h74)
        self.assertIn('Sir William Blackstone', s74['s7'])
        h75, s75 = reader.segment_state(75)
        self.assertIn('footnote-continuation', h75)
        for note in ('1', '2'):
            self.assertIn('href="#footnote-75-s4-' + note + '"', h75)
            self.assertIn('id="footnote-75-s4-' + note + '"', h75)
            self.assertIn('href="#footnote-75-s5-' + note + '"', h75)
            self.assertIn('id="footnote-75-s5-' + note + '"', h75)
        self.assertIn('54,000 lettres de cachet', s75['s4'])
        h76, s76 = reader.segment_state(76)
        self.assertIn('href="#footnote-76-s6-1"', h76)
        self.assertIn('id="footnote-76-s6-1"', h76)
        self.assertIn('Protestants are not compelled', s76['s6'])

    def test_spreads_77_79_headings_notes_and_table(self):
        h77, s77 = reader.segment_state(77)
        self.assertIn('<span class="restored-heading">MALTA</span>', h77)
        self.assertIn('<span class="restored-heading">TURKEY</span>', h77)
        self.assertIn('href="#footnote-77-s1-1"', h77)
        self.assertIn('href="#footnote-77-s4-1"', h77)
        self.assertIn('nine sous (4½d.)', s77['s1'])
        h78, s78 = reader.segment_state(78)
        self.assertEqual('SECTION V', s78['s0'])
        self.assertIn('<span class="restored-heading">PRISONERS OF WAR IN ENGLAND, ETC.</span>', h78)
        self.assertIn('href="#footnote-78-s1-1"', h78)
        self.assertIn('href="#footnote-78-s6-1"', h78)
        h79, s79 = reader.segment_state(79)
        self.assertIn('href="#footnote-79-s7-1"', h79)
        self.assertIn('role="table" aria-label="Prisoners of war received at Forton, 1777–1782"', h79)
        self.assertIn('Total\t\t\t16,882\t419', s79['s3'])
        self.assertIn('<span class="restored-heading">AMERICAN PRISONERS</span>', h79)

    def test_spreads_80_82_scotland_and_ireland(self):
        h80, s80 = reader.segment_state(80)
        self.assertIn('<span class="restored-heading">SECTION VI</span>', h80)
        self.assertIn('<span class="restored-heading">SCOTCH AND IRISH PRISONS</span>', h80)
        self.assertIn('the Judges thereof shall continue', s80['s2'])
        h81, s81 = reader.segment_state(81)
        self.assertIn('role="table" aria-label="Prisoners in Scotland, September 1782"', h81)
        self.assertIn('Edinburgh Tolbooth\t13\t22', s81['s8'])
        self.assertIn('href="#footnote-81-s1-2"', h81)
        self.assertIn('id="footnote-81-s8-1"', h81)
        h82, s82 = reader.segment_state(82)
        self.assertIn('href="#footnote-82-s1-2"', h82)
        for number in '1234':
            self.assertIn('id="footnote-82-s1-' + number + '"', h82)
        self.assertIn('href="#footnote-82-s8-1"', h82)
        self.assertIn('prisoners thus confined', s82['s8'])

    def test_spreads_83_85_irish_prisons_and_new_section(self):
        h83, s83 = reader.segment_state(83)
        self.assertIn('Criminals are made turnkeys', s83['s5'])
        for note in ('1', '2'):
            self.assertIn('href="#footnote-83-s5-' + note + '"', h83)
            self.assertIn('id="footnote-83-s5-' + note + '"', h83)
        h84, s84 = reader.segment_state(84)
        self.assertEqual(3, h84.count('role="table" aria-label="Dublin prisoners by visit date"'))
        self.assertEqual(6, h84.count('class="restored-row" role="row"'))
        self.assertNotIn('role="columnheader"', h84)
        self.assertIn('1787, 29 May.\tDebtor 1.\tFelons, etc. 190.', s84['s5'])
        self.assertIn('1788, 24 March.\t„ „ 12.', s84['s5'])
        self.assertIn('.spread-84 [data-edit-id="s5"] .mixed-table', reader.STYLE)
        self.assertIn('3s. 9½d.', s84['s5'])
        self.assertIn('href="#footnote-84-s2-1"', h84)
        self.assertIn('href="#footnote-84-s5-2"', h84)
        h85, s85 = reader.segment_state(85)
        self.assertIn('href="#footnote-85-s1-1"', h85)
        self.assertIn('<span class="restored-heading">SECTION VII</span>', h85)
        self.assertIn('<span class="restored-heading">A PARTICULAR ACCOUNT OF ENGLISH PRISONS</span>', h85)
        self.assertIn('his salary, nor the fees', s85['s1'])

    def test_spreads_86_88_newgate_tables_and_notes(self):
        h86, s86 = reader.segment_state(86)
        self.assertIn('<span class="restored-heading">THE TOWER</span>', h86)
        self.assertIn('id="footnote-86-s1-2"', h86)
        self.assertIn('the Office of Ordnance', s86['s10'])
        h87, s87 = reader.segment_state(87)
        self.assertIn('href="#footnote-87-s20-1"', h87)
        self.assertIn('href="#footnote-87-s20-2"', h87)
        self.assertIn('role="table" aria-label="Newgate prisoners by visit date"', h87)
        self.assertIn('8½ oz. August 1783, 9½ oz.', s87['s2'])
        self.assertIn('1783. 22 Aug.\t113\t224', s87['s2'])
        h88, s88 = reader.segment_state(88)
        self.assertIn('href="#footnote-88-s1-1"', h88)
        self.assertIn('href="#footnote-88-s12-1"', h88)
        self.assertIn('footnote-continuation', h88)
        self.assertIn('For every felon’s discharge\t0\t18\t10', s88['s12'])

    def test_spreads_89_91_fleet_and_rules(self):
        h89, s89 = reader.segment_state(89)
        self.assertIn('role="table" aria-label="Newgate fees continued"', h89)
        self.assertIn('For every bailable warrant\t3\t6\t8', s89['s1'])
        for number in ('1', '2'):
            self.assertIn('href="#footnote-89-s7-' + number + '"', h89)
            self.assertIn('id="footnote-89-s7-' + number + '"', h89)
        self.assertIn('1782. 8 Jan.\t62\t6', s89['s7'])
        h90, s90 = reader.segment_state(90)
        self.assertIn('href="#footnote-90-s1-1"', h90)
        self.assertIn('Honourable XX of the Court', s90['s10'])
        self.assertIn('role="table" aria-label="Fleet Prison — Clerk of the Papers fees, 1727"', h90)
        h91, s91 = reader.segment_state(91)
        self.assertIn('<span class="restored-heading">HILARY 3d GEORGE II. 1729</span>', h91)
        self.assertIn('book-list', h91)
        self.assertIn('they were to raise contributions', s91['s7'].lower())

    def test_spreads_92_94_tables_and_continued_notes(self):
        h92, s92 = reader.segment_state(92)
        self.assertIn('role="table" aria-label="Fleet warden’s fees, 1729"', h92)
        self.assertIn('role="table" aria-label="Fleet warden’s fees, continued"', h92)
        self.assertIn('warden per week\t0\t0\t7½', s92['s7'])
        self.assertIn('href="#footnote-92-s7-1"', h92)
        self.assertIn('<span class="restored-heading">POULTRY COMPTER</span>', h92)
        h93, s93 = reader.segment_state(93)
        self.assertIn('href="#footnote-93-s1-1"', h93)
        self.assertIn('id="footnote-93-s17-1"', h93)
        self.assertIn('footnote-continuation', h93)
        self.assertIn('Dr. Smith’s attention', s93['s17'])
        self.assertIn('<span class="restored-heading">WOOD STREET COMPTER</span>', h93)
        h94, s94 = reader.segment_state(94)
        self.assertIn('<span class="restored-heading">BRIDEWELL</span>', h94)
        for number in ('1', '2'):
            self.assertIn('href="#footnote-94-s3-' + number + '"', h94)
            self.assertIn('id="footnote-94-s3-' + number + '"', h94)
        self.assertIn('eight and a half ounces', s94['s9'])

    def test_spreads_95_97_prisons_and_tables(self):
        h95, s95 = reader.segment_state(95)
        self.assertIn('faulty apprentices and Bridewell boys', s95['s1'])
        self.assertIn('1772\t1709\t1778\t1027', s95['s3'])
        self.assertIn('<span class="restored-heading">WHITECHAPEL PRISON FOR DEBTORS</span>', h95)
        self.assertIn('<span class="restored-heading">THE SAVOY</span>', h95)
        self.assertIn('2s. 10½d.', s95['s6'])
        h96, s96 = reader.segment_state(96)
        self.assertIn('<span class="restored-heading">TOTHILL-FIELDS BRIDEWELL</span>', h96)
        self.assertIn('Dec. 1782, 8½ oz. Oct. 1783, 9½ oz.', s96['s8'])
        self.assertIn('role="table" aria-label="Tothill-fields prisoners by visit date"', h96)
        h97, s97 = reader.segment_state(97)
        self.assertIn('<span class="restored-heading">THE KING’S BENCH PRISON, FOR DEBTORS</span>', h97)
        self.assertIn('1783. 23 Aug.\t532\t50', s97['s1'])
        self.assertIn('role="table" aria-label="King’s Bench prisoners by visit date"', h97)
        self.assertIn('a hundred and eight new rooms', s97['s8'])

    def test_text_size_controls_and_browser_preference(self):
        page = self.request('/spread/107')[1]
        for marker in ('text-size-tools', 'text-size-down', 'text-size-up', 'text-size-reset', '--text-size-scale'):
            self.assertIn(marker, page)
        if not shutil.which('node'):
            self.skipTest('node is needed to exercise browser controls')
        script = reader.TEXT_SIZE_SCRIPT.removeprefix('<script>').removesuffix('</script>')
        harness = r'''
const assert = require('assert');
let stored = '130', throws = false;
const localStorage = {getItem(){if(throws)throw Error(); return stored}, setItem(k,v){if(throws)throw Error(); stored=v}};
let elements;
function load(){
 elements={};
 for(const id of ['text-size-tools','editable-book','text-size-down','text-size-up','text-size-reset','text-size-value'])
   elements[id]={hidden:true, disabled:false, textContent:'', style:{setProperty(k,v){this[k]=v}}, addEventListener(k,f){this[k]=f}};
 const document={getElementById(id){return elements[id]}};
 new Function('document','localStorage', SCRIPT)(document,localStorage);
}
load();
assert.equal(elements['text-size-value'].textContent,'130%');
elements['text-size-up'].click(); assert.equal(stored,'140');
load(); assert.equal(elements['editable-book'].style['--text-size-scale'],'1.4');
for(let i=0;i<20;i++) elements['text-size-up'].click();
assert.equal(elements['text-size-value'].textContent,'160%'); assert(elements['text-size-up'].disabled);
elements['text-size-reset'].click(); assert.equal(stored,'100');
for(let i=0;i<20;i++) elements['text-size-down'].click();
assert.equal(elements['text-size-value'].textContent,'80%'); assert(elements['text-size-down'].disabled);
throws=true; load(); assert.equal(elements['text-size-value'].textContent,'100%'); elements['text-size-up'].click();
assert.equal(elements['text-size-value'].textContent,'110%');
'''
        subprocess.run(['node', '-e', 'const SCRIPT=' + json.dumps(script) + ';' + harness], check=True)

    def test_scan_zoom_controls_and_detail_image(self):
        page = self.request('/spread/107')[1]
        for marker in ('scan-zoom-toolbar', 'scan-zoom-in', 'scan-zoom-out', 'scan-zoom-reset', 'data-detail-src', 'detail=1', 'scan-fullscreen', 'scan-fullscreen-close', 'scan-fullscreen-view', 'aria-modal="true"'):
            self.assertIn(marker, page)
        normal = reader.pymupdf.Pixmap(reader.scan_image(107))
        detail = reader.pymupdf.Pixmap(reader.scan_image(107, detail=True))
        self.assertGreater(detail.width, normal.width)
        self.assertGreater(detail.height, normal.height)
        self.assertEqual(self.request('/scan/107.jpg?detail=1')[0], 200)
        original = reader.pymupdf.Pixmap(reader.scan_image(14))
        rotated_detail = reader.pymupdf.Pixmap(reader.scan_image(14, detail=True))
        self.assertGreater(rotated_detail.width, rotated_detail.height)
        self.assertGreater(rotated_detail.width, original.width)
        pdf = reader.pymupdf.open(); pdf.new_page(width=100, height=50)
        payload = pdf.tobytes(); pdf.close()
        self.assertEqual(self.upload_scan(107, payload)[0], 200)
        replaced = reader.pymupdf.Pixmap(reader.scan_image(107, detail=True))
        self.assertEqual((replaced.width, replaced.height), (350, 175))
        self.assertIn('Загруженный вами скан', self.request('/spread/107')[1])

    def test_reviewed_tables_147_to_149(self):
        html147, segments147 = reader.segment_state(147)
        html149, segments149 = reader.segment_state(149)
        self.assertIn('Though I have visited all the county gaols', segments147['s3'])
        self.assertIn('in the hulks,¹', segments147['s3'])
        self.assertIn('id="footnote-147-s3-1"', html147)
        self.assertIn('Ludlow\t0\t0\t1', segments149['s1'])
        self.assertNotIn('Ludlow\t6\t0\t1', segments149['s1'])
        self.assertIn('194', html147)
        for number in (147, 148, 149):
            self.assertNotIn('☑ OCR', reader.quality_label(number))

    def test_reviewed_notes_154_and_155(self):
        html154, segments154 = reader.segment_state(154)
        self.assertIn('three main periods can be distinguished', segments154['s1'])
        self.assertIn('Blackstone, Eden, Romilly, Nield, Paul, Buxton, Elizabeth Fry', segments154['s2'])
        self.assertIn('Prison fees were abolished by law in 1815', segments154['s3'])
        self.assertIn('applied only to the county gaols', segments154['s3'])
        self.assertIn('It’s Never Too Late to Mend', segments154['s7'])
        self.assertIn('Borstal Institutions', segments154['s10'])
        html155, segments155 = reader.segment_state(155)
        self.assertIn('NOTE C.—CONVICTS', segments155['s2'])
        self.assertIn('NOTE D.—TRANSPORTATION AND THE HULKS', segments155['s2'])
        self.assertIn('NOTE E.—PENITENTIARY HOUSES', segments155['s6'])
        self.assertIn('NOTE F.—EXECUTIONS IN ENGLAND', segments155['s6'])
        self.assertIn('the last being closed in 1857', segments155['s3'])
        self.assertIn('The last consignment sailed in 1867', segments155['s4'])
        self.assertEqual(html155.count('s153-subtitle'), 4)
        self.assertEqual(html154.count('s153-title'), 2)
        for number in (154, 155):
            self.assertIn('Редакторские примечания', self.request('/spread/' + str(number))[1])
            self.assertNotIn('☑ OCR', reader.quality_label(number))

    def test_reviewed_tables_150_to_152(self):
        html150, segments150 = reader.segment_state(150)
        self.assertEqual(segments150['s1'], 'TABLE IV')
        self.assertEqual(html150.count('TABLE IV'), 1)
        self.assertNotIn('table-warning', html150)
        self.assertIn('Great Total\t4571\t1493\t6064\t960', segments150['s5'])
        html151, segments151 = reader.segment_state(151)
        self.assertIn('id="footnote-151-s2-1"', html151)
        self.assertIn('id="footnote-151-s2-2"', html151)
        self.assertIn('href="#footnote-151-s2-1"', html151)
        self.assertIn('Clerks of Assize¹', segments151['s2'])
        self.assertIn('Recording every ignoramus in felony\t0\t6\t4²', segments151['s2'])
        self.assertIn('Grand total\t\t\t\t\t\t\t1179', segments151['s5'])
        html152, segments152 = reader.segment_state(152)
        self.assertIn('THE RESPECTIVE OFFENCES', html152)
        self.assertIn('TOTAL (1749–1771)\t1121\t678\t443', segments152['s1'])
        self.assertIn('Sentenced to Death\t81\t208\t362\t90\t95\t11\t31\t3\t240\t1121', segments152['s1'])
        for number in (150, 151, 152):
            self.assertNotIn('☑ OCR', reader.quality_label(number))
            self.assertIn('verified-prose-page', reader.segment_state(number)[0])

    def test_tables_145_to_155_formatting_and_roundtrip(self):
        from html.parser import HTMLParser

        class TextCapture(HTMLParser):
            def __init__(self):
                super().__init__(); self.key = None; self.depth = 0; self.data = {}
            def handle_starttag(self, tag, attrs):
                if self.key is not None:
                    self.depth += 1
                elif 'data-edit-id' in dict(attrs):
                    self.key = dict(attrs)['data-edit-id']; self.data[self.key] = ''; self.depth = 0
            def handle_data(self, value):
                if self.key is not None:
                    self.data[self.key] += value
            def handle_endtag(self, tag):
                if self.key is not None:
                    if self.depth:
                        self.depth -= 1
                    else:
                        self.key = None

        self.assertIn('.translation-table.statistical-table .restored-row{grid-template-columns:minmax(58px,2.4fr) repeat(var(--numeric-cols),minmax(0,1fr))}', reader.STYLE)
        self.assertIn('--numeric-cols:10', translation.render_translation(translation.BASE_TRANSLATIONS[152]))
        for number in range(145, 156):
            html, segs = reader.segment_state(number)
            self.assertNotIn('<pre class="ocr-table"', html)
            cap = TextCapture(); cap.feed(html)
            self.assertEqual(cap.data, segs)
            parallel_html = self.request('/parallel/' + str(number))[1]
            self.assertNotIn('<pre class="ocr-table"', parallel_html)

        html147, _ = reader.segment_state(147)
        self.assertIn('compact-summary-table has-header', html147)
        self.assertIn('<span class="restored-table statistical-table" role="table"', html147)
        self.assertIn('total-row', html147)

        html148, _ = reader.segment_state(148)
        self.assertNotIn('fee-table', html148)
        self.assertIn('<span class="restored-heading">TABLE II</span>', html148)
        self.assertIn('<span class="restored-heading">TABLE III</span>', html148)

        html149, _ = reader.segment_state(149)
        self.assertNotIn('fee-table', html149)
        self.assertIn('and-cell', html149)
        self.assertIn('<span class="restored-cell empty-cell" role="cell" aria-label="Пусто"></span><span class="restored-cell" role="cell">\t208</span>', html149)

        html150, _ = reader.segment_state(150)
        self.assertNotIn('fee-table', html150)
        self.assertEqual(html150.count('circuit-heading'), 8)
        self.assertIn('book-list', html150)

        html151, _ = reader.segment_state(151)
        self.assertIn('restored-table fee-table has-header', html151)
        self.assertIn('footnote-fee-table', html151)
        self.assertIn('footnote-citation', html151)
        self.assertIn('restored-table statistical-table has-header', html151)

        html152, _ = reader.segment_state(152)
        self.assertIn('offences-table has-header', html152)
        self.assertIn('transport-summary-table', html152)
        self.assertIn('writing-mode:vertical-rl', reader.STYLE)

        html153, _ = reader.segment_state(153)
        self.assertIn('s153-source', html153)
        self.assertIn('s153-footnote', html153)
        self.assertIn('href="#footnote-153-s1-1"', html153)

    def test_scan_replacement_and_quality_decision(self):
        self.assertIn('скан повёрнут', self.request('/spread/14')[1])
        self.assertEqual(self.form('/scan-action/14', {'action':'dismiss-scan'})[0], 200)
        self.assertFalse(reader.scan_dropdown_label(14))
        self.assertNotIn('OCR', reader.quality_label(14))
        self.assertIn('Пометка снята вами', self.request('/spread/14')[1])
        self.assertIn('пометка снята', self.request('/quality')[1])
        reader.dismissed_issues.cache_clear()
        self.assertFalse(reader.scan_dropdown_label(14))  # persisted
        self.assertEqual(self.form('/scan-action/14', {'action':'restore-scan-mark'})[0], 200)
        self.assertTrue(reader.scan_dropdown_label(14))
        # Automated collation does not replace manual proofreading.
        reader.OCR_ISSUES[156] = 'проверка'
        self.assertIn('☑ OCR', reader.quality_label(156))
        self.assertEqual(self.form('/scan-action/156', {'action':'dismiss-ocr'})[0], 200)
        self.assertNotIn('OCR', reader.quality_label(156))
        self.assertIn('скан повёрнут', reader.quality_label(14))
        # The spread is transcribed against the scan, so the status shows that
        # instead of the dismissed-OCR note.
        self.assertIn('сверено', self.request('/spread/156')[1])

        pdf = reader.pymupdf.open()
        pdf.new_page(width=100, height=50)
        payload = pdf.tobytes()
        pdf.close()
        self.assertEqual(self.upload_scan(14, payload)[0], 200)
        self.assertFalse(reader.scan_dropdown_label(14))  # replacement not inspected
        self.assertNotIn('OCR', reader.quality_label(14))  # decision is preserved
        self.assertEqual(reader.replacement_path(14).read_bytes(), payload)
        self.assertIn('Загруженный вами скан', self.request('/spread/14')[1])
        self.assertIn('не по загруженной замене', self.request('/review/14')[1])
        image = reader.pymupdf.Pixmap(reader.scan_image(14))
        self.assertEqual((image.width, image.height), (180, 90))
        self.assertEqual(self.upload_scan(14, b'not a pdf')[0], 400)
        self.assertEqual(reader.replacement_path(14).read_bytes(), payload)
        self.assertEqual(self.request('/scan_overrides/014.bin')[0], 404)
        self.assertEqual(self.form('/scan-action/14', {'action':'restore-scan'})[0], 200)
        self.assertFalse(reader.replacement_path(14).exists())
        self.assertTrue(reader.scan_dropdown_label(14))
        self.assertNotIn('OCR', reader.quality_label(14))
        self.assertEqual(self.form('/scan-action/156', {'action':'restore-ocr'})[0], 200)
        self.assertIn('☑ OCR', reader.quality_label(156))
        reader.OCR_ISSUES.pop(156, None)

    def test_legacy_quality_decisions_are_preserved_when_migrated(self):
        reader.QUALITY_FILE.write_text(json.dumps({'dismissed': [2, 14, 153], 'other': 'keep'}))
        reader.dismissed_issues.cache_clear()
        self.assertFalse(reader.quality_label(14))
        self.assertFalse(reader.quality_label(2))
        self.assertEqual(self.form('/scan-action/14', {'action':'restore-scan-mark'})[0], 200)
        self.assertIn('скан повёрнут', reader.quality_label(14))
        self.assertNotIn('OCR', reader.quality_label(14))
        self.assertFalse(reader.quality_label(2))
        data = json.loads(reader.QUALITY_FILE.read_text())
        self.assertEqual(data['other'], 'keep')
        self.assertEqual(data['dismissed'], [2, 14, 153])
        self.assertIn(14, data['dismissed_ocr'])
        self.assertNotIn(14, data['dismissed_scan'])

    def test_reject_multipage_pdf_and_accept_png(self):
        pdf = reader.pymupdf.open()
        pdf.new_page(width=100, height=50)
        png = pdf[0].get_pixmap().tobytes('png')
        pdf.new_page(width=100, height=50)
        bad = pdf.tobytes()
        pdf.close()
        self.assertEqual(self.upload_scan(1, bad)[0], 400)
        self.assertFalse(reader.replacement_path(1).exists())
        self.assertEqual(self.upload_scan(1, png, 'scan.png')[0], 200)
        self.assertEqual(reader.replacement_path(1).read_bytes(), png)

    def test_omission_detection_and_verified_repairs(self):
        import omission_detection
        missing = 'I have often seen these prisoners eating their "We are locked up and almost starved to death."'
        reference = 'I have often seen these prisoners eating their water-soup (bread boiled in mere water) and heard them say, “We are locked up and almost starved to death.”'
        result = omission_detection.find_omissions({'s4': missing}, [(0, reference)])
        self.assertTrue(result)
        self.assertIn('water-soup', result[0]['candidate'])
        self.assertEqual(omission_detection.find_omissions({'s4': reference}, [(0, reference)]), [])
        self.assertIn('water-soup (bread boiled in mere water)', reader.segment_state(9)[1]['s4'])
        self.assertIn('and so sane that they are likely to remain', reader.segment_state(4)[1]['s1'])
        self.assertIn('the curiosity of some to inquire', reader.segment_state(7)[1]['s5'])
        self.assertIn('one may now look into many a prison', reader.segment_state(7)[1]['s15'])
        self.assertEqual(self.request('/omissions/0')[0], 404)
        page = self.request('/omissions/9')[1]
        self.assertIn('ничего не добавляется автоматически', page)
        self.assertIn('другие издания книги', page)
        for source in ('DOCX · William Eyres', 'EPUB · William Eyres', 'PDF · Internet Archive'):
            self.assertIn(source, page)
        self.assertIn('Возможные пропуски', self.request('/spread/9')[1])

    def test_large_tables_fit_the_available_width(self):
        page, segments = reader.segment_state(152)
        self.assertIn('wide-table-spread', page)
        self.assertIn('--numeric-cols:9', page)
        self.assertIn('grid-template-columns:minmax(55px,2.5fr)', reader.STYLE)
        self.assertNotIn('min-width:max-content', reader.STYLE)
        self.assertIn('1782–1783', segments['s3'])

    def test_restored_tables_preserve_text_edits_search_and_discrepancy(self):
        from html.parser import HTMLParser
        class TextCapture(HTMLParser):
            def __init__(self):
                super().__init__(); self.key = None; self.depth = 0; self.data = {}
            def handle_starttag(self, tag, attrs):
                if self.key is not None:
                    self.depth += 1
                elif 'data-edit-id' in dict(attrs):
                    self.key = dict(attrs)['data-edit-id']; self.data[self.key] = ''; self.depth = 0
            def handle_data(self, value):
                if self.key is not None:
                    self.data[self.key] += value
            def handle_endtag(self, tag):
                if self.key is not None:
                    if self.depth:
                        self.depth -= 1
                    else:
                        self.key = None
        for number in (151, 152):
            html, segments = reader.segment_state(number)
            self.assertIn('role="table"', html)
            self.assertIn('role="row"', html)
            self.assertNotIn('table-warning', html)
            capture = TextCapture(); capture.feed(html)
            self.assertEqual(capture.data, segments)
        _, segments = reader.segment_state(151)
        self.assertIn('1774 February\t16\t33\t7\t3\t1\t—\t60', segments['s5'])
        self.assertIn('РАЗВОРОТ 151', reader.search_page('Felons delivered from Newgate'))
        before = segments['s5']
        after = before.replace('Felons delivered', 'Edited felons delivered')
        self.assertEqual(self.save(151, [{'id':'s5', 'old':before, 'new':after}])[0], 200)
        self.assertEqual(reader.segment_state(151)[1]['s5'], after)
        self.assertEqual(self.form('/restore/151', {'index':0})[0], 200)
        self.assertEqual(reader.segment_state(151)[1]['s5'], before)
        _, s152 = reader.segment_state(152)
        self.assertIn('1782–1783\t—\t—\t6\t—\t52\t1\t—\t—\t49', s152['s3'])
        self.assertIn('сумма чисел строки — 59', self.request('/spread/152')[1])

    def test_index_spreads_render_printed_lines_not_joined_prose(self):
        from verified_index import INDEX_LINES
        for number in (156, 157, 158, 159, 160):
            html, segments = reader.segment_state(number)
            self.assertIn('index-column', html)
            self.assertIn('verified-prose-page', html)
            columns = [value for value in segments.values() if len(value) > 100]
            expected = ['\n'.join(INDEX_LINES[number][column]) for column in sorted(INDEX_LINES[number])]
            self.assertEqual(columns, expected, number)
        self.assertIn('Knoot', reader.segment_state(158)[1]['s4'])
        self.assertIn('Prisoners, acquitted, discharged in', reader.segment_state(159)[1]['s2'])
        self.assertEqual(reader.page_labels(159), ['304', '305'])
        self.assertEqual(reader.page_labels(160), ['306', None])
        self.assertIn('class="book-page everyman-page"', reader.reader_page(160))
        self.assertNotIn('class="book-page everyman-page"', reader.reader_page(159))

    def test_verified_spreads_and_pending_ocr_labels(self):
        for number in (5, 6, 150, 151, 152, 153, 154, 155, 156, 157, 158, 159, 160,
                       161, 162, 163, 164, 165):
            self.assertNotIn('OCR', reader.quality_label(number))
        self.assertNotIn('☑ OCR', reader.quality_label(107))
        self.assertIn('скан повёрнут', reader.quality_label(14))
        _, s5 = reader.segment_state(5)
        self.assertIn('descriptions of individual prisons have been omitted', s5['s3'])
        self.assertNotIn('xvii', s5['s6'])
        _, s6 = reader.segment_state(6)
        self.assertIn('“they were lately brought from the bridewells.”', s6['s4'])
        html, s162 = reader.segment_state(162)
        self.assertIn('s162-middle', html)
        self.assertIn('EDITION', reader.segment_state(164)[1]['s1'].upper())
        html, s164 = reader.segment_state(164)
        self.assertIn('s164-row', html)
        self.assertIn('HULKS ON THE THAMES\t252', s164['s5'])
        self.assertEqual(list(s164), ['s0', 's1', 's2', 's3', 's4', 's5'])
        before = s164['s5']
        updated = before.replace('HULKS ON THE THAMES', 'HULKS ON THE THAMES EDITED')
        self.assertEqual(self.save(164, [{'id':'s5', 'old':before, 'new':updated}])[0], 200)
        self.assertEqual(reader.segment_state(164)[1]['s5'], updated)
        self.assertEqual(self.form('/restore/164', {'index':0})[0], 200)
        self.assertEqual(reader.segment_state(164)[1]['s5'], before)

    def test_spread_153_verified_layout_search_and_edits(self):
        page, segments = reader.segment_state(153)
        self.assertEqual(list(segments), ['s0', 's1', 's2'])
        self.assertEqual(segments['s0'], 'TABLES')
        self.assertIn('keeper of Tothill-fields bridewell,¹ should be exposed', segments['s1'])
        self.assertIn('1 Mr. George Smith, who died in 1786', segments['s1'])
        self.assertTrue(segments['s2'].startswith('NOTES\n\nNOTE A.—BRIDEWELLS'))
        self.assertIn('NOTE B.—PROPOSED IMPROVEMENTS', segments['s2'])
        self.assertIn('s153-footnote', page)
        self.assertIn('s153-notes-page', page)
        self.assertIn('s153-page-number', page)
        self.assertNotIn('table-warning', page)
        self.assertIn('РАЗВОРОТ 153', reader.search_page('national penitentiary'))
        before = segments['s2']
        edited = before.replace('Bridewells, on the other hand', 'Bridewells, edited')
        self.assertEqual(self.save(153, [{'id':'s2', 'old':before, 'new':edited}])[0], 200)
        self.assertEqual(reader.segment_state(153)[1]['s2'], edited)
        self.assertEqual(self.form('/restore/153', {'index':0})[0], 200)
        self.assertEqual(reader.segment_state(153)[1]['s2'], before)

    def test_publisher_layout_remains_editable_and_preserves_user_overrides(self):
        _, segments = reader.segment_state(165)
        self.assertEqual(segments['s0'], inline_editor.PUBLISHER_IMPRINT)
        self.assertEqual(segments['s1'], '')
        page = self.request('/spread/165')[1]
        self.assertIn('publisher-page', page)
        self.assertIn('publishers-main', page)
        old = segments['s0']
        new = old.replace('PUBLISHERS:', 'PUBLISHERS (edited):')
        self.assertEqual(self.save(165, [{'id':'s0', 'old':old, 'new':new}])[0], 200)
        self.assertEqual(reader.segment_state(165)[1]['s0'], new)
        self.assertEqual(self.form('/restore/165', {'index':0})[0], 200)
        self.assertEqual(reader.segment_state(165)[1]['s0'], old)

    def test_navigation_dropdown_only_marks_confirmed_scan_problems(self):
        from html.parser import HTMLParser
        class Options(HTMLParser):
            def __init__(self):
                super().__init__(); self.active = None; self.options = {}; self.in_spread = False
            def handle_starttag(self, tag, attrs):
                if tag == 'select':
                    self.in_spread = dict(attrs).get('id') == 'spread'
                elif tag == 'option' and self.in_spread:
                    self.active = dict(attrs).get('value')
                    self.options[self.active] = ''
            def handle_data(self, data):
                if self.active is not None:
                    self.options[self.active] += data
            def handle_endtag(self, tag):
                if tag == 'option':
                    self.active = None
                elif tag == 'select':
                    self.in_spread = False
        parser = Options(); parser.feed(self.request('/spread/14')[1])
        self.assertEqual(len(parser.options), 165)
        self.assertIn('скан повёрнут', parser.options['14'])
        self.assertEqual(parser.options['145'], 'Разворот 145')
        self.assertTrue(all('OCR' not in text for text in parser.options.values()))
        self.assertEqual(self.form('/scan-action/14', {'action':'dismiss-scan'})[0], 200)
        parser = Options(); parser.feed(self.request('/spread/14')[1])
        self.assertEqual(parser.options['14'], 'Разворот 014')

    def test_quality_labels_and_rotated_preview(self):
        selection = self.request('/spread/14')[1]
        self.assertIn('скан повёрнут', selection)
        self.assertIn('/scan/14.jpg?v=original-v2', selection)
        self.assertNotIn('☑ OCR', selection)
        quality = self.request('/quality')[1]
        self.assertIn('не означает, что скан плохой', quality)
        self.assertIn('Разворот 014', quality)
        # Original 014 is portrait but its visible scan was sideways.
        # The corrected preview must be landscape.
        image = reader.pymupdf.Pixmap(reader.scan_image(14))
        self.assertGreater(image.width, image.height)

    def test_head_matches_get_without_a_body_and_stays_restricted(self):
        paths = ['/', '/spread/10', '/spread/145', '/spread/14', '/search?q=prison',
                 '/quality', '/history/1', '/edit/1', '/review/1', '/omissions/9',
                 '/translation-history/10', '/scan/14.jpg', '/govard001.pdf', '/ocr_review/1_1.txt']
        for path in paths:
            with urllib.request.urlopen(urllib.request.Request(self.base + path, method='HEAD')) as head:
                self.assertEqual(head.status, 200, path)
                self.assertEqual(head.read(), b'', path)
                length = head.headers['Content-Length']
                ctype = head.headers['Content-Type']
            with urllib.request.urlopen(self.base + path) as get:
                self.assertEqual(get.headers['Content-Length'], length, path)
                self.assertEqual(get.headers['Content-Type'], ctype, path)
                self.assertGreater(len(get.read()), 0, path)
        for path in ['/spread/0', '/spread/166', '/translation-history/0', '/translation-history/166',
                     '/text_edits.json', '/translation_edits.json', '/reader.py', '/.git/HEAD']:
            self.assertEqual(self.request(path, method='HEAD')[0], 404, path)

    def test_translation_http_history_conflict_and_english_isolation(self):
        _, english_before = reader.segment_state(10)
        page = self.request('/spread/10')[1]
        import re
        token = re.search(r'name="expected" value="([a-f0-9]+)"', page).group(1)
        self.assertEqual(self.form('/translation/10', {'text': 'Мой проверенный перевод', 'expected': token})[0], 200)
        self.assertEqual(translation.current_text(10), 'Мой проверенный перевод')
        self.assertEqual(reader.segment_state(10)[1], english_before)
        self.assertFalse(inline_editor.EDITS_FILE.exists())
        data = translation.load_edits()
        self.assertEqual(len(data['spreads']['10']['history']), 1)
        current = translation.revision(10, data)
        # An unchanged submission is a no-op, not a new history entry.
        self.assertEqual(self.form('/translation/10', {'text': 'Мой проверенный перевод', 'expected': current})[0], 200)
        self.assertEqual(len(translation.load_edits()['spreads']['10']['history']), 1)
        # A second tab must not silently overwrite the first tab's save.
        status, body = self.form('/translation/10', {'text': 'Устаревшая вкладка', 'expected': token})
        self.assertEqual(status, 409)
        self.assertIn('Устаревшая вкладка', body)
        self.assertEqual(translation.current_text(10), 'Мой проверенный перевод')
        history = self.request('/translation-history/10')[1]
        self.assertIn('Мой проверенный перевод', history)
        # Clearing the override restores the v2 text, not English.
        # Разворот 10 в новом слое отсутствует, поэтому берём разворот 2.
        self.assertEqual(self.form('/translation/2', {'text': 'Мой перевод', 'expected': translation.revision(2)})[0], 200)
        self.assertEqual(self.form('/translation/2', {'text': '', 'expected': translation.revision(2)})[0], 200)
        self.assertIn('обойщика', translation.current_text(2))
        self.assertNotIn('text', translation.load_edits()['spreads']['2'])
        # Возврат прежнего варианта из истории — на развороте 2.
        reset_token = translation.revision(2)
        self.assertEqual(self.form('/translation-history/2', {'index': '1', 'expected': reset_token})[0], 200)
        self.assertEqual(translation.current_text(2), 'Мой перевод')
        self.assertEqual(len(translation.load_edits()['spreads']['2']['history']), 3)
        self.assertEqual(reader.segment_state(10)[1], english_before)
        self.assertEqual(self.request('/translation/0', data=b'text=x', content_type='application/x-www-form-urlencoded')[0], 404)
        self.assertEqual(self.request('/translation/10', data=b'{}', content_type='application/json')[0], 415)

    def test_bilingual_search_links_to_the_translation_anchor(self):
        page = reader.search_page('ГУМАНИТАРНЫЙ')
        self.assertIn('/spread/1?q=', page)
        self.assertIn('#translation', page)
        self.assertIn('Русский перевод', page)
        self.assertIn('РАЗВОРОТ 010', reader.search_page('salutiferous'))

    def test_all_spreads_have_editable_text_and_review(self):
        for n in range(1, 166):
            _, segments = reader.segment_state(n)
            self.assertTrue(segments, n)
            self.assertTrue(reader.has_review(n), n)

    def test_paragraph_merge_and_split_controls_and_roundtrip(self):
        import html as html_mod
        page = self.request('/spread/1')[1]
        self.assertIn('id="edit-merge"', page)
        self.assertIn('id="edit-split"', page)
        self.assertIn('⇔ Соединить абзац', page)
        self.assertIn('⇕ Разбить абзац', page)
        self.assertIn('function applyPara(', page)

        # Splitting a paragraph inserts \n\n and renders two verified-paragraph spans.
        s2 = reader.segment_state(1)[1]['s2']
        marker = 'Life for the privileged'
        at = s2.index(marker)
        split_s2 = s2[:at].rstrip(' ') + '\n\n' + s2[at:]
        self.assertEqual(self.save(1, [{'id': 's2', 'old': s2, 'new': split_s2}])[0], 200)
        rendered = self.request('/spread/1')[1]
        first_part, second_part = split_s2.split('\n\n')
        self.assertIn('<span class="verified-paragraph">' + html_mod.escape(first_part) + '</span>', rendered)
        self.assertIn('<span class="verified-paragraph">' + html_mod.escape(second_part) + '</span>', rendered)

        # Merging two sibling <p data-edit-id> segments joins text into s2 and empties s3.
        s3 = reader.segment_state(1)[1]['s3']
        merged_s2 = s2.rstrip(' \u2003') + ' ' + s3.lstrip(' \u2003')
        self.assertEqual(
            self.save(1, [
                {'id': 's2', 'old': split_s2, 'new': merged_s2},
                {'id': 's3', 'old': s3, 'new': ''},
            ])[0],
            200,
        )
        state = reader.segment_state(1)[1]
        self.assertEqual(state['s2'], merged_s2)
        self.assertEqual(state['s3'], '')
        rendered_after_merge = self.request('/spread/1')[1]
        self.assertIn('<p data-edit-id="s3"></p>', rendered_after_merge)


class SequentialProofreadTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = patch.object(inline_editor, 'EDITS_FILE', Path(self.tmp.name) / 'text_edits.json')
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def test_spreads_98_to_100_rules_and_marshalsea(self):
        h98, s98 = reader.segment_state(98)
        self.assertIn('25. All money brought in', s98['s7'])
        self.assertIn('href="#footnote-98-s1-1"', h98)
        self.assertIn('class="book-list"', h98)
        h99, s99 = reader.segment_state(99)
        self.assertIn('not superseded shall be forthwith discharged', s99['s3'])
        self.assertIn('class="restored-heading"', h99)
        h100, s100 = reader.segment_state(100)
        self.assertIn('MARSHALSEA PRISON', s100['s1'])
        self.assertIn('href="#footnote-100-s1-1"', h100)
        self.assertIn('id="footnote-100-s1-2"', h100)
        self.assertIn('class="scan-fold-word"', h100)

    def test_tables_keep_columns_and_editable_text(self):
        from html.parser import HTMLParser
        class Text(HTMLParser):
            def __init__(self):
                super().__init__()
                self.parts = []
            def handle_data(self, data):
                self.parts.append(data)
        for spread, segment, value in (
            (84, 's5', '1787, 29 May.\tDebtor 1.\tFelons, etc. 190.\n1788, 20 March.\t„ 0.\t„ 220.'),
            (95, 's3', '1772\t1709\t1778\t1027\n1777\t544'),
            (89, 's4', '1787, 18 March,\tDebtors 140.\tFelons, etc. 350.\n1788, 26 Aug.,\t„ 114.\t„ 499, viz.'),
            (101, 's7', '1776. 14 Feb.\tprisoners 2\t1782. 9 April\tprisoners 1\n1779. 21 Oct.\t„ 0\t1782. 2 Dec.\t„ 3'),
            (103, 's7', 'Fees: Debtors, Felons, £1 4s. 10d.'),
            (87, 's2', 'Allowance: Debtors, Felons, a penny loaf a day'),
        ):
            html = inline_editor.render_verified_block(value, spread, segment, '')
            parser = Text()
            parser.feed(html)
            self.assertEqual(value, ''.join(parser.parts))
            if spread in (84, 89, 101):
                self.assertIn('class="count-number"', html)
            if spread in (87, 103):
                self.assertIn('class="shared-brace"', html)
            if spread == 95:
                self.assertEqual(2, html.count('style="--numeric-cols:3"'))
                self.assertEqual(2, html.count('class="restored-cell empty-cell"'))

    def test_spreads_101_to_103_county_gaols(self):
        h101, s101 = reader.segment_state(101)
        self.assertIn('gaol-fever prevailed', s101['s3'])
        self.assertIn('href="#footnote-101-s3-1"', h101)
        self.assertEqual(3, h101.count('role="table" aria-label="Hertfordshire bridewells, prisoners by visit date"'))
        h102, s102 = reader.segment_state(102)
        self.assertIn('£4 2s. 6d. a quarter', s102['s4'])
        self.assertIn('footnote-continuation', h102)
        self.assertIn('href="#footnote-102-s1-1"', h102)
        h103, s103 = reader.segment_state(103)
        self.assertIn('1774. 29 Sept.\t5\t13', s103['s7'])
        self.assertIn('href="#footnote-103-s1-1"', h103)
        self.assertIn('Horsham prisoners by visit date', h103)

    def test_spreads_104_to_106_prose_notes_and_cambridge_table(self):
        h104, s104 = reader.segment_state(104)
        self.assertIn('The keeper told me (in September 1774)', s104['s8'])
        self.assertIn('<span class="restored-heading">COUNTY BRIDEWELL</span>', h104)
        h105, s105 = reader.segment_state(105)
        self.assertIn('href="#footnote-105-s1-1"', h105)
        self.assertIn('href="#footnote-105-s1-2"', h105)
        self.assertIn('href="#footnote-105-s8-1"', h105)
        h106, s106 = reader.segment_state(106)
        self.assertIn('1779. 23 Sept.\tprisoners 6 and one lunatic', s106['s6'])
        self.assertIn('Cambridge bridewell prisoners', h106)
        self.assertIn('<span class="restored-heading">HUNTINGDONSHIRE</span>', h106)

    def test_spreads_107_to_109_notes_and_headings(self):
        h107, s107 = reader.segment_state(107)
        self.assertIn('3s. 5½d.', s107['s7'])
        self.assertIn('href="#footnote-107-s7-2"', h107)
        h108, s108 = reader.segment_state(108)
        self.assertIn('£15 14s. 8d.', s108['s2'])
        self.assertIn('href="#footnote-108-s3-1"', h108)
        self.assertIn('<span class="restored-heading">MIDLAND CIRCUIT</span>', h108)
        h109, s109 = reader.segment_state(109)
        self.assertIn('£6 1s. 9d.', s109['s5'])
        self.assertIn('href="#footnote-109-s1-1"', h109)
        self.assertIn('href="#footnote-109-s5-1"', h109)

    def test_spreads_110_to_112_tables_verse_and_continued_note(self):
        h110, s110 = reader.segment_state(110)
        self.assertIn('£18 12s. 0d.', s110['s3'])
        self.assertIn('href="#footnote-110-s3-1"', h110)
        self.assertIn('Stamford town gaol fees', h110)
        h111, s111 = reader.segment_state(111)
        self.assertIn('Behold the seat of pain and want and woe:', s111['s3'])
        self.assertIn('class="book-verse"', h111)
        self.assertIn('href="#footnote-111-s7-1"', h111)
        h112, s112 = reader.segment_state(112)
        self.assertIn('habit of idleness or inability to labour', s112['s0'])
        self.assertIn('footnote-continuation', h112)
        self.assertIn('Oxford Castle prisoners', h112)
        self.assertIn('1782. 25 Dec.\t25\t31', s112['s4'])
        # Moving the continued footnote into s2 via user edits keeps small footnote styling.
        moved = {'spreads': {'112': {'segments': {'s0': s112['s0'].split('\n\nhabit of idleness')[0],
                                                  's2': 'habit of idleness' + s112['s0'].split('\n\nhabit of idleness')[1].replace('\n\n', '\n\u2003')},
                                     'history': []}}}
        h112_moved, _ = reader.segment_state(112, moved)
        self.assertIn('<p data-edit-id="s2"><span class="book-footnote verified-footnote footnote-continuation">habit of idleness', h112_moved)

    def test_spreads_113_to_115_headings_and_notes(self):
        h113, s113 = reader.segment_state(113)
        self.assertIn('£24 a year', s113['s0'])
        self.assertIn('href="#footnote-113-s0-1"', h113)
        self.assertIn('footnote-continuation', h113)
        self.assertIn('<span class="running-title">OXFORDSHIRE</span>', h113)
        h114, s114 = reader.segment_state(114)
        self.assertIn('all night chained together', s114['s9'])
        for number in ('1', '2', '3'):
            self.assertIn('href="#footnote-114-s1-' + number + '"', h114)
        h115, s115 = reader.segment_state(115)
        self.assertIn('thirteen were transports', s115['s6'])
        self.assertIn('href="#footnote-115-s6-1"', h115)
        self.assertIn('href="#footnote-115-s6-2"', h115)

    def test_spreads_116_to_118_lists_and_notes(self):
        h116, s116 = reader.segment_state(116)
        self.assertIn('1771.\tNothing expended,\tnothing earned\t21', s116['s2'])
        self.assertIn('1781.\t„\t„\t12\t8', s116['s2'])
        self.assertEqual(3, h116.count('aria-label="Berkeley bridewell returns and prisoners"'))
        self.assertIn('href="#footnote-116-s2-1"', h116)
        h117, s117 = reader.segment_state(117)
        self.assertIn('Sherborn, Dorset.', s117['s4'])
        self.assertIn('class="regulation-extract"', h117)
        h118, s118 = reader.segment_state(118)
        self.assertIn('£1 1s. 4d.', s118['s1'])
        self.assertIn('href="#footnote-118-s1-1"', h118)
        self.assertIn('COUNTY GAOL AT BODMIN', s118['s5'])

    def test_spreads_119_to_121_scan_transcription(self):
        h119, s119 = reader.segment_state(119)
        self.assertIn('Clauses against spirituous liquors', s119['s1'])
        self.assertIn('towards the expense of their maintenance', s119['s10'])
        self.assertNotIn('Fee\t£', s119['s3'])
        self.assertIn('\t£\ts.\td.', s119['s3'])
        self.assertIn('For every person discharged from bridewell\t0\t13\t4', s119['s8'])
        h120, s120 = reader.segment_state(120)
        self.assertIn('PENZANCE', s120['s1'])
        self.assertIn('BRISTOL NEWGATE', s120['s5'])
        self.assertIn('class="restored-heading">PENZANCE', h120)
        h121, s121 = reader.segment_state(121)
        self.assertIn('A sewer in one of the passages often makes these parts', s121['s2'])
        self.assertIn('class="restored-heading">NORTHERN CIRCUIT', h121)

    def test_spreads_122_to_124_notes_and_headings(self):
        h122, s122 = reader.segment_state(122)
        self.assertIn('1782, 20 Nov.', s122['s2'])
        self.assertIn('href="#footnote-122-s2-1"', h122)
        self.assertIn('footnote-continuation', h122)
        h123, s123 = reader.segment_state(123)
        self.assertIn('£40 12s. 8d.', s123['s5'])
        self.assertIn('class="restored-heading">COUNTY GAOL AT MORPETH', h123)
        h124, s124 = reader.segment_state(124)
        self.assertIn('£7000 in mortgages', s124['s1'])
        self.assertIn('href="#footnote-124-s7-2"', h124)
        self.assertIn('footnote-continuation', h124)

    def test_spreads_125_to_127_prose_and_notes(self):
        h125, s125 = reader.segment_state(125)
        self.assertIn('£40', reader.segment_state(123)[1]['s5'])
        self.assertIn('COUNTY BRIDEWELL', s125['s1'])
        self.assertIn('class="restored-heading">LIVERPOOL BOROUGH GAOL', h125)
        h126, s126 = reader.segment_state(126)
        self.assertIn('a thorough ducking', s126['s1'])
        self.assertIn('href="#footnote-126-s4-1"', h126)
        self.assertIn('href="#footnote-126-s4-2"', h126)
        h127, s127 = reader.segment_state(127)
        self.assertIn('Black Hole at Calcutta', s127['s3'])
        self.assertIn('href="#footnote-127-s8-1"', h127)

    def test_spreads_128_to_130_tables_and_notes(self):
        h128, s128 = reader.segment_state(128)
        self.assertIn('1782. 21 June\t7\t0', s128['s3'])
        self.assertIn('aria-label="Carnarvon prisoners by visit date"', h128)
        self.assertIn('href="#footnote-128-s20-1"', h128)
        h129, s129 = reader.segment_state(129)
        self.assertIn('a pilot-boat to her proper moorings', s129['s1'])
        self.assertIn('href="#footnote-129-s5-1"', h129)
        h130, s130 = reader.segment_state(130)
        self.assertIn('Tunisian privateer', s130['s1'])
        self.assertIn('href="#footnote-130-s5-2"', h130)
        self.assertIn('class="restored-heading">REMARKS ON CHARTER SCHOOLS', h130)

    def test_spreads_131_to_133_schools_and_hulks(self):
        h131, s131 = reader.segment_state(131)
        self.assertIn('3s. 3d. Irish per quarter', s131['s6'])
        self.assertIn('Bluecoat Hospital', s131['s6'])
        h132, s132 = reader.segment_state(132)
        self.assertIn('books is 1s. 3½d. and in coals 4½d.', s132['s1'])
        self.assertIn('class="restored-heading">INSTRUCTIONS TO SCHOOL-MASTERS', h132)
        self.assertIn('class="book-list"', h132)
        h133, s133 = reader.segment_state(133)
        self.assertIn('six hundred and thirty-two prisoners', s133['s1'])
        self.assertIn('one hundred and seventy-six had died', s133['s6'])
        self.assertIn('class="restored-heading">HULKS ON THE THAMES', h133)

    def test_prison_profiles_and_reviewed_tables_preserve_editable_text(self):
        from html.parser import HTMLParser
        class Text(HTMLParser):
            def __init__(self):
                super().__init__()
                self.value = ''
            def handle_data(self, data):
                self.value += data
        for number, key in ((87, 's2'), (96, 's8'), (103, 's7'), (112, 's4'), (128, 's3')):
            _, segments = reader.segment_state(number)
            html = inline_editor.render_verified_block(segments[key], number, key, '')
            parsed = Text(); parsed.feed(html)
            self.assertEqual(parsed.value, segments[key], (number, key))
            self.assertIn('class="prison-profile"', html)
            self.assertIn('class="profile-row"', html)
        h128, _ = reader.segment_state(128)
        self.assertIn('class="profile-label">Fees: ', h128)
        self.assertIn('class="profile-category">Debtors, ', h128)
        self.assertIn('class="profile-value">£0 3s. 6d. entrance.', h128)
        self.assertEqual(3, h128.count('class="profile-row profile-fees"'))
        h87, _ = reader.segment_state(87)
        self.assertIn('class="shared-brace"', h87)
        h103, _ = reader.segment_state(103)
        self.assertIn('class="shared-brace"', h103)
        h119, _ = reader.segment_state(119)
        self.assertIn('class="restored-heading">A TABLE of FEES AND RATES', h119)
        self.assertIn('class="fee-subheading">From Debtors, First Class', h119)
        self.assertIn('class="fee-subheading">Second Class', h119)
        self.assertIn('class="restored-heading">ARTICLES, REGULATIONS, and ALLOWANCES', h119)
        self.assertIn('class="book-list">I. No garnish', h119)
        self.assertIn('class="book-list">VIII. The head gaoler', h119)
        h116, _ = reader.segment_state(116)
        self.assertIn('class="book-signature">FRANCIS NORMAN.', h116)

    def test_followup_tables_and_ely_paragraphs(self):
        from html.parser import HTMLParser
        class Capture(HTMLParser):
            def __init__(self):
                super().__init__(); self.text = ''; self.rows = []; self.table = False
            def handle_starttag(self, tag, attrs):
                a = dict(attrs)
                if a.get('role') == 'table': self.table = True
                if a.get('role') == 'row': self.rows.append([])
                if a.get('role') in ('cell', 'columnheader') and self.rows:
                    self.rows[-1].append(a['role'])
            def handle_data(self, value): self.text += value
        for n, key in ((84, 's5'), (95, 's3'), (95, 's6'), (97, 's1'), (101, 's7'), (107, 's7')):
            _, segments = reader.segment_state(n)
            markup = inline_editor.render_verified_block(segments[key], n, key, '')
            c = Capture(); c.feed(markup)
            self.assertEqual(c.text, segments[key], (n, key))
            if n in (84, 95, 101) and key != 's6':
                self.assertTrue(c.rows)
                self.assertTrue(all(role == 'cell' for row in c.rows for role in row), (n, key))
        h95, _ = reader.segment_state(95)
        self.assertIn('class="book-signature">GEORGE GARRED', h95)
        h97, _ = reader.segment_state(97)
        self.assertIn('role="columnheader">\tIn House', h97)
        h107, _ = reader.segment_state(107)
        self.assertIn('href="#footnote-107-s7-1"', h107)
        self.assertIn('href="#footnote-107-s7-2"', h107)
        self.assertIn('.spread-107 p[data-edit-id="s3"]::before', reader.reader_page(107))

    def test_spreads_134_to_136_hulks_and_footnotes(self):
        h134, s134 = reader.segment_state(134)
        self.assertIn('short term: among them were boys of only ten years of age', s134['s3'])
        self.assertIn('class="restored-heading">THE HULK AT GOSPORT', h134)
        h135, s135 = reader.segment_state(135)
        self.assertIn('particularly the Ceres', s135['s1'])
        self.assertIn('href="#footnote-135-s1-1"', h135)
        self.assertIn('href="#footnote-135-s1-2"', h135)
        h136, s136 = reader.segment_state(136)
        self.assertIn('\t\tTotal\t1937”', s136['s1'])
        self.assertIn('aria-label="Convicts in the hulks in 1788"', h136)
        self.assertIn('href="#footnote-136-s2-1"', h136)
        self.assertIn('href="#footnote-136-s5-3"', h136)

    def test_spreads_144_146_diet_and_statistical_tables(self):
        from html.parser import HTMLParser
        class Text(HTMLParser):
            def __init__(self):
                super().__init__(); self.value = []
            def handle_data(self, data):
                self.value.append(data)
        h144, s144 = reader.segment_state(144)
        self.assertIn('Good wheaten bread', s144['s1'])
        self.assertIn('BREAKFAST.\tEvery day', s144['s1'])
        self.assertTrue(s144['s3'].startswith('DINNER.\tSunday'))
        self.assertNotIn('Meal\tAllowance', s144['s3'])
        self.assertNotIn('Good wheaten bread', s144['s3'])
        for number, keys in ((144, ('s1', 's3')), (145, ('s2', 's4')), (146, ('s1', 's3'))):
            html, segments = reader.segment_state(number)
            self.assertNotIn('table-warning', html)
            self.assertNotIn('OCR', reader.quality_label(number))
            for key in keys:
                parser = Text(); parser.feed(inline_editor.render_verified_block(segments[key], number, key, ''))
                self.assertEqual(''.join(parser.value), segments[key])
        _, s145 = reader.segment_state(145)
        self.assertIn('Boston\t0\t0\t2\t0\t0\t0\t0\t0', s145['s4'])
        self.assertIn('Berkhamstead\t0\t0\t0\t1\t0\t0\t0\t0', s145['s2'])
        _, s146 = reader.segment_state(146)
        self.assertIn('London—continued', s146['s3'])
        self.assertIn('Total\t973\t52\t239\t262', s146['s1'])

    def test_spreads_141_143_conclusion_and_bill(self):
        html141, s141 = reader.segment_state(141)
        self.assertIn('class="restored-heading">TO THE ACCOUNT OF LAZARETTOS', html141)
        self.assertIn('prohibit the introduction of any kind of liquor except milk', s141['s3'])
        self.assertIn('href="#footnote-141-s3-2"', html141)
        self.assertIn('id="footnote-141-s3-2"', html141)
        html142, s142 = reader.segment_state(142)
        self.assertIn('previous-spread-note', html142)
        self.assertIn('class="restored-heading">DRAUGHT OF A BILL', html142)
        self.assertIn('the twenty-ninth', s142['s1'])
        self.assertIn('day of September one thousand seven hundred and ——', s142['s4'])
        html143, s143 = reader.segment_state(143)
        self.assertIn('Monday, Wednesday and Friday', s143['s3'])
        self.assertIn('the straw thereof to be changed once in every month', s143['s1'])
        self.assertTrue(s143['s3'].endswith('nor any'))
        for number in (141, 142, 143):
            self.assertNotIn('OCR', reader.quality_label(number))

    def test_spreads_138_140_penitentiary_and_conclusion(self):
        html138, s138 = reader.segment_state(138)
        self.assertIn('their overseers to them, they may perhaps be a little reformed', s138['s1'])
        self.assertIn('GENERAL HEADS OF REGULATIONS.', s138['s5'])
        self.assertIn('class="restored-heading">GENERAL HEADS', html138)
        html139, s139 = reader.segment_state(139)
        self.assertIn('grace at meals; no gaming or drinking', s139['s1'])
        self.assertIn('Pontanus’s Latin and Wagenaar’s Dutch', s139['s6'])
        self.assertIn('href="#footnote-139-s6-1"', html139)
        self.assertIn('id="footnote-139-s6-1"', html139)
        html140, s140 = reader.segment_state(140)
        self.assertIn('in my power in some instances to suggest remedies', s140['s3'])
        self.assertIn('class="restored-heading">CONCLUSION', html140)
        self.assertIn('class="restored-heading">TO THE STATE OF THE PRISONS', html140)
        self.assertTrue(s140['s3'].endswith('of introducing a'))
        for n in (138, 139, 140):
            self.assertNotIn('OCR', reader.quality_label(n))

    def test_spread_137_continuing_and_new_notes(self):
        from html.parser import HTMLParser
        html, segments = reader.segment_state(137)
        self.assertIn('href="#footnote-137-s3-1"', html)
        self.assertIn('href="#footnote-137-s3-2"', html)
        self.assertIn('previous-page-note', html)
        self.assertIn('aria-label="Contractors’ receipt"', html)
        self.assertIn('I was fully persuaded that many of those unhappy wretches', segments['s6'])
        class Text(HTMLParser):
            def __init__(self):
                super().__init__(); self.value = []
            def handle_data(self, data):
                self.value.append(data)
        parsed = Text()
        parsed.feed(inline_editor.render_verified_block(segments['s3'], 137, 's3', ''))
        self.assertEqual(''.join(parsed.value), segments['s3'])

    def test_every_guarded_transcription_applies_without_changing_segment_ids(self):
        from verified_prose import VERIFIED_PROSE
        for number, replacements in VERIFIED_PROSE.items():
            html, segments = reader.segment_state(number)
            for key, (prefix, expected) in replacements.items():
                self.assertEqual(segments[key], expected, (number, key))
            self.assertIn('verified-prose-page', html)

    def test_spreads_7_to_9_restored_words_and_footnotes(self):
        page7, seg7 = reader.segment_state(7)
        self.assertIn('Newgate and Ludgate', seg7['s2'])
        self.assertIn('myself from infection in the prisons and hospitals', seg7['s17'])
        self.assertIn('href="#footnote-7-s17-1"', page7)
        self.assertIn('id="footnote-7-s17-1"', page7)
        _, seg8 = reader.segment_state(8)
        self.assertIn('sallow meagre countenances', seg8['s5'])
        self.assertIn('in loathsome cells', seg8['s7'])
        page9, seg9 = reader.segment_state(9)
        self.assertIn('In 1782, the weight of a twopenny white loaf', seg9['s16'])
        for target in ('footnote-9-s8-1', 'footnote-9-s9-2', 'footnote-9-s16-1', 'footnote-9-s16-2'):
            self.assertIn('href="#' + target + '"', page9)
            self.assertIn('id="' + target + '"', page9)
        self.assertIn('My own text', reader.segment_state(7, {'spreads': {'7': {'segments': {'s1': 'My own text'}}}})[1]['s1'])

    def test_spread_107_transcription_notes_and_overrides(self):
        page, segments = reader.segment_state(107)
        self.assertIn('3s. 5½d.', segments['s7'])
        self.assertIn('¹ This was by chaining', segments['s7'])
        self.assertIn('² An unhappy debtor', segments['s7'])
        self.assertIn('footnote-107-s7-1', page)
        self.assertIn('footnote-107-s7-2', page)
        self.assertIn('restored-heading', page)
        self.assertEqual(segments['s13'], '')
        self.assertNotIn('☑ OCR', reader.quality_label(107))
        overrides = {'spreads': {'107': {'segments': {'s2': 'My correction'}}}}
        self.assertEqual(reader.segment_state(107, edits=overrides)[1]['s2'], 'My correction')

    def test_restored_omissions_follow_the_scan_not_the_other_editions(self):
        cases = {
            (10, 's9'): 'of bedding or straw for prisoners to sleep on; and if by any means',
            (11, 's8'): 'for which they suffered. I will give an abridgment of it in a table',
            (12, 's1'): 'than by all other diseases or means of death put together.',
            (12, 's2'): 'as they have been very properly called) of idleness and every vice.',
            (12, 's13'): 'when a Lisbon packet (the “Hanover”) in which I went passenger',
            (13, 's9'): '(as it is called in some London gaols) chummage. “Pay or strip,”',
            (13, 's12'): 'John Berrisford of two half-guineas',
            (14, 's3'): 'The number of turnkeys should be increased in proportion',
            (15, 's7'): 'the judge ordering the clerk of assize to explain to him in London',
        }
        for (number, key), phrase in cases.items():
            self.assertIn(phrase, reader.segment_state(number)[1][key])
        # This edition retains Dinnan, unlike the other editions' Dinan.
        self.assertIn('prisoner of war in Dinnan', reader.segment_state(12)[1]['s13'])
        self.assertIn('1773, 1774, and 1775', reader.segment_state(11)[1]['s5'])

    def test_notes_poetry_and_fee_table_round_trip_and_remain_editable(self):
        from html.parser import HTMLParser
        class Capture(HTMLParser):
            def __init__(self):
                super().__init__(); self.key = None; self.depth = 0; self.data = {}; self.ids = []; self.hrefs = []
            def handle_starttag(self, tag, attrs):
                attrs = dict(attrs)
                if 'id' in attrs: self.ids.append(attrs['id'])
                if tag == 'a' and attrs.get('href', '').startswith('#'): self.hrefs.append(attrs['href'][1:])
                if self.key is not None: self.depth += 1
                elif 'data-edit-id' in attrs:
                    self.key = attrs['data-edit-id']; self.data[self.key] = ''; self.depth = 0
            def handle_data(self, data):
                if self.key is not None: self.data[self.key] += data
            def handle_endtag(self, tag):
                if self.key is not None:
                    if self.depth: self.depth -= 1
                    else: self.key = None
        for number in range(10, 21):
            html, segments = reader.segment_state(number, query='prisoners')
            capture = Capture(); capture.feed(html)
            self.assertEqual(capture.data, segments)
            self.assertTrue(set(capture.hrefs) <= set(capture.ids))
            self.assertEqual(len(capture.ids), len(set(capture.ids)))
        html, segments = reader.segment_state(15)
        self.assertIn('role="table"', html)
        self.assertIn('role="columnheader"', html)
        self.assertIn('For larceny and acquitted\t1\t7\t0', segments['s5'])
        self.assertIn('Bastardy\t0\t17\t4', segments['s5'])
        self.assertIn('book-verse', reader.segment_state(14)[0])
        self.assertIn('РАЗВОРОТ 012', reader.search_page('Lisbon packet'))
        before = segments['s5']
        saved = inline_editor.load_edits()
        saved['spreads']['15'] = {'segments': {'s5': 'User-owned table text'}, 'history': []}
        self.assertEqual(reader.segment_state(15, edits=saved)[1]['s5'], 'User-owned table text')

    def test_rotated_scan_is_upright_not_upside_down(self):
        with reader.pymupdf.open(reader.ROOT / 'govard014.pdf') as doc:
            expected = doc[0].get_pixmap(matrix=reader.pymupdf.Matrix(1.8, 1.8).prerotate(-90), alpha=False)
            actual = reader.pymupdf.Pixmap(reader.original_scan_image(14))
            decoded_expected = reader.pymupdf.Pixmap(expected.tobytes('jpg', jpg_quality=85))
            self.assertEqual((actual.width, actual.height), (decoded_expected.width, decoded_expected.height))
            self.assertEqual(actual.samples, decoded_expected.samples)
        self.assertIn('original-v2', reader.scan_url(14))

class TranslationTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.patch = patch.object(translation, 'EDITS_FILE', Path(self.tmp.name) / 'translation_edits.json')
        self.patch.start()

    def tearDown(self):
        self.patch.stop()
        self.tmp.cleanup()

    def test_translation_panel_below_original_and_editable(self):
        html = reader.reader_page(1)
        self.assertIn('id="translation"', html)
        self.assertIn('Русский перевод', html)
        self.assertIn('ГУМАНИТАРНЫЙ', html)
        self.assertLess(html.index('id="editable-book"'), html.index('id="translation"'))
        working = reader.reader_page(2)
        self.assertIn('Русский перевод', working)
        self.assertIn('Русский перевод', working)

    def test_translation_override_and_restore(self):
        saved = translation.load_edits()
        saved['spreads']['2'] = {'text': 'Мой перевод', 'history': []}
        translation.save_edits(saved)
        text, status, user = translation.translation_state(2)
        self.assertEqual(text, 'Мой перевод')
        self.assertTrue(user)
        saved['spreads']['2']['text'] = ''
        translation.save_edits(saved)
        text, status, user = translation.translation_state(2)
        self.assertIn('обойщика', text)
        self.assertFalse(user)

    def test_translation_tables_have_nine_columns_and_matching_numbers(self):
        from html.parser import HTMLParser
        import re
        class Rows(HTMLParser):
            def __init__(self):
                super().__init__(); self.tables=[]
            def handle_starttag(self, tag, attrs):
                a=dict(attrs)
                if a.get('role')=='table': self.tables.append({'statistical':'statistical-table' in a.get('class',''),'rows':[]})
                elif a.get('role')=='row' and self.tables: self.tables[-1]['rows'].append(0)
                elif a.get('role') in ('cell','columnheader') and self.tables and self.tables[-1]['rows']: self.tables[-1]['rows'][-1]+=1
        # Старые табличные слои забракованы; структуру проверяем на таблице
        # миль из нового слоя (разворот 2, две колонки).
        for number in (2,):
            html=translation.render_translation(translation.BASE_TRANSLATIONS[number])
            parser=Rows(); parser.feed(html)
            self.assertTrue(parser.tables)
            for table in parser.tables:
                widths=set(table['rows'])
                self.assertEqual(len(widths),1,(number,table['rows']))
                self.assertIn(widths,({2},{3},{5},{9}))
                self.assertNotIn(17,widths)
        def numeric_cells(text):
            values=[]
            for chunk in re.split(r'\n\n',text):
                if '\t' not in chunk: continue
                for line in chunk.splitlines():
                    for cell in line.split('\t'):
                        cell=cell.strip().replace(' ','').replace(',','')
                        if re.fullmatch(r'[0-9]+',cell) and cell not in ('1779','1782','1783'): values.append(cell)
            return values
        for number, ru in ((n,translation.BASE_TRANSLATIONS[n]) for n in translation.MANUAL_SPREADS):
            en='\n\n'.join(reader.segment_state(number)[1].values())
            if number==2:
                en='\n'.join(name+'\t'+miles for name,miles in reader.TABLE_2_ROWS)
            self.assertEqual(numeric_cells(en),numeric_cells(ru),number)

    def test_translation_coverage_footnotes_and_source_status_are_explicit(self):
        # В читалке только новый слой: старые переводы не показываются вовсе.
        self.assertEqual(len(translation.BASE_TRANSLATIONS), len(translation.V2))
        self.assertTrue(set(translation.BASE_TRANSLATIONS) <= set(range(1, 166)))
        panel=translation.panel(1,english_verified=False)
        self.assertIn('всех 165 разворотов',panel)
        self.assertIn('Прежний перевод из репозитория не используется',panel)
        self.assertNotIn('перевод готовится',panel)
        self.assertEqual(set(translation.BASE_TRANSLATIONS), set(range(1, 166)))
        self.assertTrue(translation.current_text(165).strip())
        # Missing translations must still be reported honestly if the layer is incomplete.
        with patch.dict(translation.BASE_TRANSLATIONS, {1: 'тест'}, clear=True):
            self.assertIn('перевод готовится', translation.panel(165, english_verified=True))
        # Сноска в новом слое (разворот 2) на месте.
        self.assertIn('тюремной горячки в Ньюгейте', translation.BASE_TRANSLATIONS[2])

    def test_context_notes_are_separate_from_editable_translation(self):
        panel = translation.panel(1, english_verified=True)
        self.assertIn('context-notes', panel)
        self.assertIn('Кеннет Рак', panel)
        self.assertIn('не часть текста Говарда', panel)
        self.assertNotIn('Редакционные пояснения', translation.current_text(1))
        saved = translation.load_edits()
        saved['spreads']['1'] = {'text': 'Мой перевод', 'history': []}
        translation.save_edits(saved)
        panel = translation.panel(1, english_verified=True)
        self.assertIn('Мой перевод', panel)
        self.assertIn('context-notes', panel)
        self.assertNotIn('Редакционные пояснения', translation.current_text(1))

    def test_semantic_terminology_and_script_regressions(self):
        import re
        text = '\n'.join(translation.BASE_TRANSLATIONS.values()).lower()
        for bad in ('фелон', 'гарнир', 'коттер', 'окружные тюрьмы', 'тюремь', 'чумаж',
                    'гаол', 'кран', 'бридвелл'):
            self.assertNotIn(bad, text)
        self.assertFalse(re.search(r'[\u3400-\u9fff]', text))
        for good in ('тюремная горячка', 'тюремщики', 'должник'):
            self.assertIn(good, text)
        # Итог миль в таблице сохраняется как в скане, с запятой разрядов.
        self.assertIn('42,033', translation.BASE_TRANSLATIONS[2])

    def test_table_labels_are_translated_but_numbers_stay_verbatim(self):
        # Старые статистические таблицы (145 и далее) не используются;
        # проверяем таблицу миль из нового слоя.
        table = translation.BASE_TRANSLATIONS[2]
        self.assertIn('Путешествия\tМили', table)
        self.assertIn('Всего\t42,033', table)
        self.assertIn('В Великобритании и Ирландии, 1773–6\t10,318', table)

    def test_every_spread_renders_with_translation_below_english(self):
        for number in range(1,166):
            html=reader.reader_page(number)
            self.assertIn('id="editable-book"',html)
            self.assertIn('id="translation"',html)
            self.assertLess(html.index('id="editable-book"'),html.index('id="translation"'))
            self.assertIn(f'/translation-history/{number}',html)


class EpubExportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import export_epub
        cls.export_epub = export_epub
        cls.epub_bytes = export_epub.build_epub_bytes()

    def test_ocf_structure_and_strict_xml_validity(self):
        import io
        import zipfile
        import xml.etree.ElementTree as ET
        with zipfile.ZipFile(io.BytesIO(self.epub_bytes)) as zf:
            names = zf.namelist()
            self.assertEqual(names[0], 'mimetype')
            self.assertEqual(zf.getinfo('mimetype').compress_type, zipfile.ZIP_STORED)
            self.assertEqual(zf.read('mimetype'), b'application/epub+zip')
            self.assertIn('META-INF/container.xml', names)
            self.assertIn('OEBPS/content.opf', names)
            self.assertIn('OEBPS/nav.xhtml', names)
            self.assertIn('OEBPS/toc.ncx', names)
            xhtml_chapters = [n for n in names if n.startswith('OEBPS/') and n.endswith('.xhtml') and n != 'OEBPS/nav.xhtml']
            self.assertEqual(len(xhtml_chapters), 20)
            for nm in names:
                if nm.endswith(('.xhtml', '.opf', '.ncx', '.xml')):
                    ET.fromstring(zf.read(nm))

    def test_no_broken_links_duplicate_ids_tabs_or_running_heads(self):
        import io
        import re
        import zipfile
        from collections import Counter
        with zipfile.ZipFile(io.BytesIO(self.epub_bytes)) as zf:
            file_ids = {}
            file_texts = {}
            for nm in zf.namelist():
                if nm.startswith('OEBPS/') and nm.endswith('.xhtml'):
                    short = nm[len('OEBPS/'):]
                    raw = zf.read(nm).decode('utf-8')
                    file_texts[short] = raw
                    ids = re.findall(r'\bid="([^"]+)"', raw)
                    dups = [k for k, v in Counter(ids).items() if v > 1]
                    self.assertEqual(dups, [], f'Duplicate XML IDs in {short}: {dups}')
                    file_ids[short] = set(ids)
                    self.assertNotIn('\t', raw, f'Tab leaked into {short}')
                    self.assertNotIn('running-head', raw, f'Running head leaked into {short}')
                    self.assertNotIn('scan-fold-word', raw, f'Scan fold class leaked into {short}')
            for short, raw in file_texts.items():
                for href in re.findall(r'\bhref="([^"]+)"', raw):
                    if href.startswith(('http://', 'https://', 'styles.css')):
                        continue
                    if '#' in href:
                        target_file, frag = href.split('#', 1)
                        target_file = target_file or short
                        self.assertIn(target_file, file_ids, f'Missing target file {href} in {short}')
                        self.assertIn(frag, file_ids[target_file], f'Missing anchor {href} in {short}')
                    else:
                        self.assertIn(href, file_ids, f'Missing target file {href} in {short}')

    def test_sentences_stitched_across_pages_and_footnotes_merged(self):
        import io
        import re
        import zipfile
        with zipfile.ZipFile(io.BytesIO(self.epub_bytes)) as zf:
            ed_intro = re.sub(r'<[^>]+>', '', zf.read('OEBPS/02-editors-introduction.xhtml').decode('utf-8'))
            self.assertIn('succeeding to the estate of his father', ed_intro)
            self.assertIn('work well done when he had once inspected', ed_intro)

            tables_ch = zf.read('OEBPS/18-tables.xhtml').decode('utf-8')
            self.assertIn('<table class="epub-table">', tables_ch)
            tables_plain = re.sub(r'<[^>]+>', '', tables_ch)
            self.assertIn('George Smith, late keeper of Tothill-fields', tables_plain)

            notes_ch = zf.read('OEBPS/19-notes.xhtml').decode('utf-8')
            self.assertIn('href="07-section-3.xhtml#page-37"', notes_ch)
            self.assertIn('href="18-tables.xhtml#page-289"', notes_ch)
            notes_plain = re.sub(r'<[^>]+>', '', notes_ch)
            self.assertIn('At the same time reasonable standards', notes_plain)

            venice_ch = zf.read('OEBPS/12-quarantine-venice.xhtml').decode('utf-8')
            self.assertIn('Tunisian privateer', venice_ch)

            penitentiary_ch = zf.read('OEBPS/16-penitentiary-houses.xhtml').decode('utf-8')
            self.assertIn('Blackstone and Eden.', penitentiary_ch)
            self.assertIn('As I have formerly published, in a table', penitentiary_ch)

            conclusion_ch = re.sub(r'<[^>]+>', '', zf.read('OEBPS/17-conclusion.xhtml').decode('utf-8'))
            self.assertIn('consider that by the proposed dietary', conclusion_ch)

            sec4_ch = zf.read('OEBPS/08-section-4.xhtml').decode('utf-8')
            self.assertIn('Pages 86–87 are absent from the current scan set.', sec4_ch)

    def test_user_edits_flow_into_epub_and_http_download_works(self):
        import io
        import zipfile
        custom_edits = {'spreads': {'5': {'segments': {'s2': 'CUSTOM_EPUB_EDIT_MARKER paragraph.'}}}}
        custom_epub = self.export_epub.build_epub_bytes(edits=custom_edits, rules_all={})
        with zipfile.ZipFile(io.BytesIO(custom_epub)) as zf:
            ch3 = zf.read('OEBPS/03-editors-note.xhtml').decode('utf-8')
            self.assertIn('CUSTOM_EPUB_EDIT_MARKER paragraph.', ch3)

        spread_html = reader.reader_page(1)
        self.assertIn('id="epub-download-link" href="/export/epub" target="_blank"', spread_html)
        self.assertIn('id="epub-iframe-helper"', spread_html)
        parallel_html = reader.parallel_page(1)
        self.assertIn('id="epub-download-link" href="/export/epub" target="_blank"', parallel_html)

        srv = ThreadingHTTPServer(('127.0.0.1', 0), reader.Handler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with patch.object(reader.Handler, 'log_message', lambda *a, **kw: None):
                with urllib.request.urlopen(f'http://127.0.0.1:{srv.server_port}/export/epub') as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(resp.headers.get('Content-Type'), 'application/epub+zip')
                    self.assertIn('John_Howard_The_State_of_the_Prisons_EN.epub', resp.headers.get('Content-Disposition', ''))
                    payload = resp.read()
                    self.assertTrue(payload.startswith(b'PK'))
        finally:
            srv.shutdown()
            srv.server_close()
            t.join()


class DocxExportTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        import export_docx
        cls.export_docx = export_docx
        cls.docx_bytes = export_docx.build_docx_bytes()

    def test_ooxml_validity_a4_setup_tables_footnotes_and_bookmarks(self):
        import io
        import zipfile
        import xml.etree.ElementTree as ET
        ns = {'w': self.export_docx.W_NS}
        with zipfile.ZipFile(io.BytesIO(self.docx_bytes)) as zf:
            for nm in zf.namelist():
                ET.fromstring(zf.read(nm))
            doc = ET.fromstring(zf.read('word/document.xml'))
            fns = ET.fromstring(zf.read('word/footnotes.xml'))

        body = doc.find('w:body', ns)
        self.assertEqual(self.export_docx._local(list(body)[-1].tag), 'sectPr')

        # Verify A4 page dimensions (11906 x 16838 twips)
        pg_sz = body.find('.//w:sectPr/w:pgSz', ns)
        self.assertEqual(pg_sz.attrib[f'{{{self.export_docx.W_NS}}}w'], '11906')
        self.assertEqual(pg_sz.attrib[f'{{{self.export_docx.W_NS}}}h'], '16838')

        # Verify tables have matching tblGrid and cells ending in <w:p>
        tables = doc.findall('.//w:tbl', ns)
        self.assertGreaterEqual(len(tables), 80)
        for tbl in tables:
            cols = len(tbl.findall('w:tblGrid/w:gridCol', ns))
            for tr in tbl.findall('w:tr', ns):
                tcs = tr.findall('w:tc', ns)
                self.assertEqual(len(tcs), cols)
                for tc in tcs:
                    self.assertEqual(self.export_docx._local(list(tc)[-1].tag), 'p')

        # Verify native Word footnotes match inline references 1:1
        ref_ids = [int(r.attrib[f'{{{self.export_docx.W_NS}}}id']) for r in doc.findall('.//w:footnoteReference', ns)]
        real_fns = [f for f in fns.findall('w:footnote', ns) if int(f.attrib[f'{{{self.export_docx.W_NS}}}id']) > 0]
        fn_ids = [int(f.attrib[f'{{{self.export_docx.W_NS}}}id']) for f in real_fns]
        self.assertEqual(ref_ids, fn_ids)
        self.assertGreaterEqual(len(real_fns), 220)

        # Verify zero broken internal hyperlink anchors
        bm_names = {b.attrib[f'{{{self.export_docx.W_NS}}}name'] for b in doc.findall('.//w:bookmarkStart', ns)}
        for hl in doc.findall('.//w:hyperlink', ns):
            anc = hl.attrib.get(f'{{{self.export_docx.W_NS}}}anchor', '')
            if anc:
                self.assertIn(anc, bm_names, f'Missing bookmark anchor {anc}')

        full_text = ''.join(doc.itertext())
        self.assertIn('succeeding to the estate of his father', full_text)
        self.assertIn('George Smith, late keeper of Tothill-fields', full_text)
        self.assertNotIn('\t', full_text)

    def test_docx_user_edits_sidebar_button_and_http_download(self):
        import io
        import zipfile
        import xml.etree.ElementTree as ET
        custom_edits = {'spreads': {'5': {'segments': {'s2': 'CUSTOM_DOCX_EDIT_MARKER paragraph.'}}}}
        custom_docx = self.export_docx.build_docx_bytes(edits=custom_edits, rules_all={})
        with zipfile.ZipFile(io.BytesIO(custom_docx)) as zf:
            doc_txt = ''.join(ET.fromstring(zf.read('word/document.xml')).itertext())
            self.assertIn('CUSTOM_DOCX_EDIT_MARKER paragraph.', doc_txt)

        spread_html = reader.reader_page(1)
        self.assertIn('id="docx-download-link" href="/export/docx" target="_blank"', spread_html)
        parallel_html = reader.parallel_page(1)
        self.assertIn('id="docx-download-link" href="/export/docx" target="_blank"', parallel_html)

        srv = ThreadingHTTPServer(('127.0.0.1', 0), reader.Handler)
        t = threading.Thread(target=srv.serve_forever, daemon=True)
        t.start()
        try:
            with patch.object(reader.Handler, 'log_message', lambda *a, **kw: None):
                with urllib.request.urlopen(f'http://127.0.0.1:{srv.server_port}/export/docx') as resp:
                    self.assertEqual(resp.status, 200)
                    self.assertEqual(
                        resp.headers.get('Content-Type'),
                        'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
                    )
                    self.assertIn('John_Howard_The_State_of_the_Prisons_EN_A4.docx', resp.headers.get('Content-Disposition', ''))
                    payload = resp.read()
                    self.assertTrue(payload.startswith(b'PK'))
        finally:
            srv.shutdown()
            srv.server_close()
            t.join()


class CanonicalRussianTranslationTests(unittest.TestCase):
    def test_spread_14_poem_is_note_and_saved_edits_are_preserved(self):
        import book_document
        with tempfile.TemporaryDirectory() as tmp:
            page_file = Path(tmp) / 'pages.json'
            spread_file = Path(tmp) / 'spreads.json'
            english_file = Path(tmp) / 'english.json'
            page_data = {'pages': {'21': {'b0': 'ПРАВКА ОСНОВНОГО ТЕКСТА',
                                           'b3': 'ПРАВКА СТИХА СНОСКИ',
                                           'fn-2': 'ПРАВКА ПРИМЕЧАНИЯ'},
                                   '22': {'b2': 'ПРАВКА ПРОДОЛЖЕНИЯ СТИХА'}},
                         'variant_choices': {'example': 'сохранённый выбор'}}
            page_file.write_text(json.dumps(page_data, ensure_ascii=False), encoding='utf-8')
            spread_file.write_text(json.dumps({'version': 1, 'spreads': {}}, ensure_ascii=False), encoding='utf-8')
            english_file.write_text(json.dumps({'version': 1, 'spreads': {}}, ensure_ascii=False), encoding='utf-8')
            before = [x.read_bytes() for x in (page_file, spread_file, english_file)]
            with patch.object(book_document, 'BOOK_EDITS_PATH', page_file), \
                 patch.object(translation, 'EDITS_FILE', spread_file), \
                 patch.object(inline_editor, 'EDITS_FILE', english_file):
                english, segments = reader.segment_state(14)
                self.assertIn('href="#footnote-14-s0-2"', english)
                self.assertIn('id="footnote-14-s0-2"', english)
                self.assertIn('book-verse thomson-note-verse', english)
                self.assertIn('thomson-note-continuation', english)
                self.assertTrue(segments['s3'].startswith('prison, 20th March'))
                saved = {'version': 1, 'spreads': {'14': {'segments': {'s1': 'ПОЛЬЗОВАТЕЛЬСКИЕ СТРОКИ'}, 'history': []}}}
                rendered, modified = reader.segment_state(14, edits=saved)
                self.assertEqual(modified['s1'], 'ПОЛЬЗОВАТЕЛЬСКИЕ СТРОКИ')
                self.assertIn('aria-label="Примечание 2: стихотворение Томсона">ПОЛЬЗОВАТЕЛЬСКИЕ СТРОКИ', rendered)
                ru = translation.BASE_TRANSLATIONS[14]
                self.assertIn('Флит от 20 марта 1728 года', ru)
                self.assertLess(ru.index('² Комитет этот воспет'), ru.index('Могу ли позабыть'))
                self.assertLess(ru.index('Могу ли позабыть'), ru.index('Слава союзу патриотов'))
                self.assertIn('попытки к бегству.¹', ru)
                self.assertIn('«Рассуждении о преступлениях и наказаниях»²', ru)
                self.assertIn('² Комитет этот воспет', translation.render_translation(ru))
                for view in ('book', 'aligned'):
                    p21 = reader.parallel_page(21, view=view)
                    p22 = reader.parallel_page(22, view=view)
                    self.assertIn('doc2-joined-start', p21)
                    self.assertIn('doc2-joined-end', p21)
                    self.assertIn('ПРАВКА ОСНОВНОГО ТЕКСТА', p21)
                    self.assertIn('id="en-fn-2">This committee', p21)
                    self.assertIn('id="ru-fn-2">ПРАВКА ПРИМЕЧАНИЯ', p21)
                    self.assertLess(p21.index('id="ru-fn-2">ПРАВКА ПРИМЕЧАНИЯ'), p21.index('ПРАВКА СТИХА СНОСКИ'))
                    self.assertLess(p22.index('doc2-note-continuation" aria-label="Продолжение'), p22.index('ПРАВКА ПРОДОЛЖЕНИЯ СТИХА'))
                    self.assertIn('name="b3"', p21)
                    self.assertIn('name="b2"', p22)
                canonical = reader.reader_page(14)
                self.assertIn('ПРАВКА ОСНОВНОГО ТЕКСТА', canonical)
                self.assertLess(canonical.index('ПРАВКА ПРИМЕЧАНИЯ'), canonical.index('ПРАВКА СТИХА СНОСКИ'))
                output = reader.export_russian_translation().decode('utf-8')
                p21txt = output[output.index('СТРАНИЦА 21 ·'):output.index('СТРАНИЦА 22 ·')]
                p22txt = output[output.index('СТРАНИЦА 22 ·'):output.index('СТРАНИЦА 23 ·')]
                self.assertIn('Флит от 20 марта', p21txt)
                self.assertIn('Сноска 2. ПРАВКА ПРИМЕЧАНИЯ\nПРАВКА СТИХА СНОСКИ', p21txt)
                self.assertIn('Продолжение сноски 2 с предыдущей страницы.\nПРАВКА ПРОДОЛЖЕНИЯ СТИХА', p22txt)
                self.assertEqual(before, [x.read_bytes() for x in (page_file, spread_file, english_file)])

    def test_spread_14_and_15_note_editing_and_fee_table(self):
        from html.parser import HTMLParser
        import book_document

        class CaptureText(HTMLParser):
            def __init__(self):
                super().__init__(convert_charrefs=True)
                self.parts = []
            def handle_data(self, value):
                self.parts.append(value)

        # Inline render markup must not change a single character of the
        # editable segment, including tabs and user corrections.
        _, segments = reader.segment_state(15)
        original = segments['s5'].replace('Petty larceny', 'CUSTOM FEE')
        rendered = inline_editor.render_verified_block(original, 15, 's5', '')
        parser = CaptureText()
        parser.feed(rendered)
        self.assertEqual(''.join(parser.parts), original)
        group = rendered[rendered.index('fee-note-group'):]
        self.assertLess(group.index('footnote-15-s5-2'), group.index('The Clerk of the Peace'))
        self.assertLess(group.index('The Clerk of the Peace'), group.index('role="table"'))
        self.assertIn('.is-editing .spread-14 .thomson-note-verse{display:block', reader.STYLE)
        self.assertIn('.is-editing .spread-15 .verified-footnote{display:block', reader.STYLE)
        self.assertIn('.doc2-footnotes .doc2-note-table .doc-book-table{font:inherit}', reader.STYLE)
        # If English pagination changes, never move unrelated page-23 prose.
        from types import SimpleNamespace
        changed_page = SimpleNamespace(page_num=23, blocks=[SimpleNamespace(block_id='b1', tag='p', en_text='Different prose')], footnotes=[])
        self.assertFalse(reader.misplaced_note_fragment(23, 'b1', changed_page))
        self.assertEqual(reader.note_interrupted_join_class(23, 'b3', changed_page), '')

        with tempfile.TemporaryDirectory() as tmp:
            page_file, spread_file, english_file = [Path(tmp) / n for n in ('pages.json', 'spreads.json', 'english.json')]
            page_data = {'pages': {'21': {'b3': 'МОЙ СТИХ', 'fn-2': 'МОЯ СНОСКА'},
                                   '22': {'b2': 'МОЁ ПРОДОЛЖЕНИЕ'},
                                   '23': {'b1': 'МОЯ ТАКСА', 'b2': 'Побор\t£\ts.\td.\nМОЯ СТРОКА\t1\t2\t3',
                                          'fn-2': 'МОЁ ПРИМЕЧАНИЕ'}},
                         'variant_choices': {'example': 'выбор'}}
            spread_value = translation.BASE_TRANSLATIONS[15].replace('Разбор тюремных дел', 'МОЯ ПРАВКА')
            spread_data = {'version': 1, 'spreads': {'15': {'text': spread_value, 'history': [{'text': 'ИСТОРИЯ'}]}}}
            page_file.write_text(json.dumps(page_data, ensure_ascii=False), encoding='utf-8')
            spread_file.write_text(json.dumps(spread_data, ensure_ascii=False), encoding='utf-8')
            english_file.write_text(json.dumps({'version': 1, 'spreads': {}}, ensure_ascii=False), encoding='utf-8')
            before = [f.read_bytes() for f in (page_file, spread_file, english_file)]
            with patch.object(book_document, 'BOOK_EDITS_PATH', page_file), \
                 patch.object(translation, 'EDITS_FILE', spread_file), \
                 patch.object(inline_editor, 'EDITS_FILE', english_file):
                for view in ('book', 'aligned'):
                    p21 = reader.parallel_page(21, view=view)
                    p22 = reader.parallel_page(22, view=view)
                    p23 = reader.parallel_page(23, view=view)
                    e21 = p21.split('id="edit-doc-translation"', 1)[1]
                    e22 = p22.split('id="edit-doc-translation"', 1)[1]
                    e23 = p23.split('id="edit-doc-translation"', 1)[1]
                    self.assertLess(e21.index('name="b4"'), e21.index('name="fn-2"'))
                    self.assertLess(e21.index('name="fn-2"'), e21.index('name="b3"'))
                    self.assertLess(e22.index('name="b8"'), e22.index('Продолжение примечания 2'))
                    self.assertLess(e22.index('Продолжение примечания 2'), e22.index('name="b2"'))
                    self.assertLess(e23.index('name="b3"'), e23.index('name="fn-2"'))
                    self.assertLess(e23.index('name="fn-2"'), e23.index('name="b1"'))
                    self.assertLess(e23.index('name="b1"'), e23.index('name="b2"'))
                    self.assertIn('doc2-note-table', p23[p23.index('id="en-fn-2"'):p23.index('id="en-fn-3"')])
                    self.assertLess(p23.index('id="ru-fn-2">МОЁ ПРИМЕЧАНИЕ'), p23.index('МОЯ ТАКСА'))
                    self.assertIn('МОЯ СТРОКА', p23)
                html = reader.reader_page(15)
                self.assertLess(html.index('МОЁ ПРИМЕЧАНИЕ'), html.index('МОЯ ТАКСА'))
                self.assertIn('МОЯ ПРАВКА', html)
                fixed = translation.presentation_text(spread_value, 15)
                self.assertLess(fixed.index('по заключению под стражу'), fixed.index('² См. таблицу'))
                self.assertLess(fixed.index('² См. таблицу'), fixed.index('Клерк мирового суда в одном из'))
                self.assertLess(fixed.index('Побор\t'), fixed.index('³ Клерки'))
                ru_html = translation.render_translation(spread_value, spread_number=15)
                self.assertIn('fee-note-group', ru_html)
                self.assertLess(ru_html.index('fee-note-group'), ru_html.index('translation-table'))
                self.assertEqual(translation.presentation_text(fixed, 15), fixed)
                self.assertEqual(translation.presentation_text('мой произвольный текст', 15), 'мой произвольный текст')
                out = reader.export_russian_translation().decode('utf-8')
                p23txt = out[out.index('СТРАНИЦА 23 ·'):out.index('СТРАНИЦА 24 ·')]
                self.assertIn('Сноска 2. МОЁ ПРИМЕЧАНИЕ\nМОЯ ТАКСА\nПобор\t', p23txt)
                self.assertEqual(before, [f.read_bytes() for f in (page_file, spread_file, english_file)])

    def test_page_mapping_does_not_use_chapter_start_as_page_number(self):
        self.assertEqual(reader.book_pages_for_spread(2), [2, 3, 4])
        self.assertEqual(reader.book_pages_for_spread(7), [9, 10, 11])
        self.assertEqual(reader.book_pages_for_spread(9), [12, 13, 14])
        self.assertEqual(reader.book_pages_for_spread(111), [185, 186])

    def test_display_and_download_use_live_page_edits_and_keep_spread_overrides(self):
        import json
        import book_document
        with tempfile.TemporaryDirectory() as tmp:
            page_file = Path(tmp) / 'pages.json'
            spread_file = Path(tmp) / 'spreads.json'
            page_data = {'pages': {'2': {'b1': 'СОХРАНЁННАЯ ПРАВКА <текст>', 'b2': ''}},
                         'variant_choices': {'example': 'свой вариант'}}
            spread_data = {'version': 1, 'spreads': {'2': {'text': 'ОТДЕЛЬНАЯ ПРАВКА РАЗВОРОТА',
                                                            'history': []}}}
            page_file.write_text(json.dumps(page_data, ensure_ascii=False), encoding='utf-8')
            spread_file.write_text(json.dumps(spread_data, ensure_ascii=False), encoding='utf-8')
            before = page_file.read_bytes(), spread_file.read_bytes()
            with patch.object(book_document, 'BOOK_EDITS_PATH', page_file), \
                 patch.object(translation, 'EDITS_FILE', spread_file):
                spread = reader.reader_page(2)
                self.assertIn('Итоговый перевод с вашими правками', spread)
                self.assertIn('СОХРАНЁННАЯ ПРАВКА &lt;текст&gt;', spread)
                self.assertIn('ОТДЕЛЬНАЯ ПРАВКА РАЗВОРОТА', spread)
                self.assertIn('href="/parallel/2"', spread)
                self.assertIn('href="/export/translation.txt"', spread)
                parallel = reader.parallel_page(2)
                self.assertIn('СОХРАНЁННАЯ ПРАВКА &lt;текст&gt;', parallel)
                self.assertIn('href="/spread/2#spread-translation"', parallel)
                self.assertIn('не объединены автоматически', parallel)
                output = reader.export_russian_translation().decode('utf-8')
                self.assertIn('СОХРАНЁННАЯ ПРАВКА <текст>', output)
                self.assertIn('[Блок b2 ожидает перевода]', output)
                self.assertIn('ОТДЕЛЬНЫЕ ПРАВКИ РАЗВОРОТОВ', output)
                self.assertIn('ОТДЕЛЬНАЯ ПРАВКА РАЗВОРОТА', output)
                self.assertLess(output.index('СОХРАНЁННАЯ ПРАВКА'), output.index('ОТДЕЛЬНЫЕ ПРАВКИ'))
                self.assertEqual(before, (page_file.read_bytes(), spread_file.read_bytes()))
                srv = ThreadingHTTPServer(('127.0.0.1', 0), reader.Handler)
                t = threading.Thread(target=srv.serve_forever, daemon=True)
                t.start()
                try:
                    with patch.object(reader.Handler, 'log_message', lambda *a, **kw: None):
                        with urllib.request.urlopen(f'http://127.0.0.1:{srv.server_port}/export/translation.txt') as response:
                            self.assertEqual(response.status, 200)
                            self.assertEqual(response.headers.get_content_type(), 'text/plain')
                            self.assertEqual(response.read().decode('utf-8'), output)
                finally:
                    srv.shutdown()
                    srv.server_close()
                    t.join()


class Reader2ParallelBookTests(unittest.TestCase):
    def test_assembled_document_loaded_and_two_pages_rendered(self):
        import book_document
        corpus = book_document.get_corpus()
        self.assertEqual(len(corpus.chapters), 20)
        self.assertGreaterEqual(len(corpus.pages), 200)

        # Page 1: Front matter; Page 4: miles table; Page 11: Howard's Intro with footnote; Page 25: 5 tables
        html1 = reader.parallel_page(1)
        self.assertIn('class="doc2-open-book"', html1)
        self.assertIn('class="doc2-page doc2-page-left" lang="en"', html1)
        self.assertIn('class="doc2-page doc2-page-right" lang="ru"', html1)
        self.assertIn('СОСТОЯНИЕ ТЮРЕМ', html1)

        html4 = reader.parallel_page(4)
        self.assertIn('42,033', html4)
        self.assertIn('Первое заграничное путешествие, 1775', html4)

        html11 = reader.parallel_page(11, query='Провидение')
        self.assertIn('<mark>Провидение</mark>', html11)
        self.assertIn('id="en-fn-1"', html11)
        self.assertIn('id="ru-fn-1"', html11)

        html25_aligned = reader.parallel_page(25, view='aligned')
        self.assertIn('class="doc2-aligned-grid"', html25_aligned)
        self.assertIn('12,252', html25_aligned)

        # First 25 pages (Chapters 1-6) must all be completely translated by LLM
        for p in corpus.pages[:25]:
            _, state = book_document.get_page_translation(p)
            self.assertIn(state, ('llm', 'user'), f'Page {p.page_num} unexpected state {state}')

    def test_parallel_http_routes_edits_status_and_high_pages(self):
        import book_document
        import urllib.parse
        corpus = book_document.get_corpus()
        last_page = len(corpus.pages)

        with tempfile.TemporaryDirectory() as tmp:
            edits_p = Path(tmp) / 'book_edits.json'
            status_p = Path(tmp) / 'book_status.json'
            with patch.object(book_document, 'BOOK_EDITS_PATH', edits_p), \
                 patch.object(book_document, 'BOOK_STATUS_PATH', status_p), \
                 patch.object(reader.Handler, 'log_message', lambda *a, **kw: None):
                srv = ThreadingHTTPServer(('127.0.0.1', 0), reader.Handler)
                t = threading.Thread(target=srv.serve_forever, daemon=True)
                t.start()
                base_url = f'http://127.0.0.1:{srv.server_port}'
                try:
                    # High page number (>165) works cleanly
                    with urllib.request.urlopen(f'{base_url}/parallel/{last_page}') as resp:
                        self.assertEqual(resp.status, 200)
                        body = resp.read().decode('utf-8')
                        self.assertIn('Алфавитный указатель', body)

                    # Save user override on page 2 and verify it renders, then reset to LLM base
                    page = corpus.pages[1]
                    merged, _ = book_document.get_page_translation(page)
                    ids = [b.block_id for b in page.blocks if b.tag != 'hr'] + [fn.fn_id for fn in page.footnotes]
                    payload = {eid: merged.get(eid, '') for eid in ids}
                    payload.update({'action': 'save', 'expected': book_document.page_translation_revision(page),
                                    'b0': 'Пользовательский заголовок вступления',
                                    'b1': 'Пользовательский первый абзац.'})
                    form_data = urllib.parse.urlencode(payload).encode('utf-8')
                    req = urllib.request.Request(f'{base_url}/parallel-translation/2', data=form_data, method='POST')
                    req.add_header('Content-Type', 'application/x-www-form-urlencoded')
                    with urllib.request.urlopen(req) as resp:
                        self.assertEqual(resp.status, 200)
                        edited_html = resp.read().decode('utf-8')
                        self.assertIn('Пользовательский заголовок вступления', edited_html)
                        self.assertIn('С вашими правками', edited_html)
                        tracker = edited_html.split('<section class="tracking-card"', 1)[1].split('</section>', 1)[0]
                        self.assertIn('<option value="2">Стр. 2', tracker)

                    reset_data = urllib.parse.urlencode({'action': 'reset', 'expected': book_document.page_translation_revision(page)}).encode('utf-8')
                    req_reset = urllib.request.Request(f'{base_url}/parallel-translation/2', data=reset_data, method='POST')
                    req_reset.add_header('Content-Type', 'application/x-www-form-urlencoded')
                    with urllib.request.urlopen(req_reset) as resp:
                        reset_html = resp.read().decode('utf-8')
                        self.assertIn('Вступительная статья редактора', reset_html)
                        self.assertNotIn('Пользовательский заголовок вступления', reset_html)
                        tracker = reset_html.split('<section class="tracking-card"', 1)[1].split('</section>', 1)[0]
                        self.assertNotIn('<option value="2">Стр. 2', tracker)

                    # Status update on page 2
                    st_data = urllib.parse.urlencode({'status': 'accepted'}).encode('utf-8')
                    req_st = urllib.request.Request(f'{base_url}/parallel-status/2', data=st_data, method='POST')
                    req_st.add_header('Content-Type', 'application/x-www-form-urlencoded')
                    with urllib.request.urlopen(req_st) as resp:
                        st_html = resp.read().decode('utf-8')
                        self.assertIn('принято', st_html.lower())
                        tracker = st_html.split('<section class="tracking-card"', 1)[1].split('</section>', 1)[0]
                        self.assertIn('<option value="2">Стр. 2', tracker)
                        self.assertIn('Принятые страницы · 1', tracker)
                    # Both jump forms retain the selected view and search.
                    class NoRedirect(urllib.request.HTTPRedirectHandler):
                        def redirect_request(self, req, fp, code, msg, headers, newurl):
                            return None
                    opener = urllib.request.build_opener(NoRedirect)
                    try:
                        opener.open(base_url + '/parallel-go?page=2&view=aligned&q=prison')
                    except urllib.error.HTTPError as exc:
                        self.assertEqual(exc.code, 303)
                        self.assertEqual(exc.headers['Location'], '/parallel/2?view=aligned&q=prison')
                    try:
                        opener.open(base_url + '/go?spread=15&q=prison')
                    except urllib.error.HTTPError as exc:
                        self.assertEqual(exc.code, 303)
                        self.assertEqual(exc.headers['Location'], '/spread/15?q=prison')
                finally:
                    srv.shutdown()
                    srv.server_close()
                    t.join()

    def test_tracking_lists_follow_page_saves_choices_and_statuses(self):
        from html.parser import HTMLParser
        import book_document
        class Selects(HTMLParser):
            def __init__(self):
                super().__init__(); self.current = None; self.options = {}
            def handle_starttag(self, tag, attrs):
                attrs = dict(attrs)
                if tag == 'select':
                    self.current = attrs.get('id')
                    self.options[self.current] = []
                elif tag == 'option' and self.current is not None:
                    self.options[self.current].append(attrs.get('value'))
            def handle_endtag(self, tag):
                if tag == 'select': self.current = None
        def lists(html):
            parser = Selects(); parser.feed(html); return parser.options
        with tempfile.TemporaryDirectory() as tmp:
            edits_p, status_p = Path(tmp) / 'edits.json', Path(tmp) / 'status.json'
            edits_p.write_text(json.dumps({'pages': {'3': {'b1': 'правка'}, '5': {'b0': ''}, '999': {'b0': 'x'}, '8': {}},
                                               'variant_choices': {'chosen': 'вариант'}}), encoding='utf-8')
            status_p.write_text(json.dumps({'2': 'accepted', '3': 'accepted', '4': 'needs_work', '999': 'accepted'}), encoding='utf-8')
            with patch.object(book_document, 'BOOK_EDITS_PATH', edits_p), \
                 patch.object(book_document, 'BOOK_STATUS_PATH', status_p):
                corpus = book_document.get_corpus()
                items = [{'id': 'chosen', 'page': 7}, {'id': 'missing', 'page': 9}, {'id': 'chosen', 'page': 999}]
                def panel():
                    return reader.page_tracking_panel(corpus, book_document.load_user_page_edits(),
                        book_document.load_page_statuses(), book_document.load_variant_choices(), items, 'a & b', 'aligned')
                html = panel(); selectors = lists(html)
                self.assertEqual(selectors['doc2-edited-select'], ['', '3', '5', '7'])
                self.assertEqual(selectors['doc2-accepted-select'], ['', '2', '3'])
                self.assertIn('name="q" value="a &amp; b"', html)
                self.assertIn('name="view" value="aligned"', html)
                self.assertIn('Стр. 3 —', html)
                self.assertIn('есть правки, принято', html)
                book_document.set_page_status(3, 'needs_work')
                book_document.set_page_status(5, 'accepted')
                book_document.save_user_page_edits(3, {}, reset=True)
                selectors = lists(panel())
                self.assertEqual(selectors['doc2-edited-select'], ['', '5', '7'])
                self.assertEqual(selectors['doc2-accepted-select'], ['', '2', '5'])
                empty = reader.page_tracking_panel(corpus, {}, {}, {}, [])
                self.assertEqual(lists(empty)['doc2-edited-select'], [''])
                self.assertIn('Пока нет страниц', empty)
                self.assertIn('required disabled', empty)

    def test_tracking_lists_include_saved_spreads_without_calling_them_page_edits(self):
        from html.parser import HTMLParser
        class Selects(HTMLParser):
            def __init__(self):
                super().__init__(); self.current = None; self.options = {}
            def handle_starttag(self, tag, attrs):
                attrs = dict(attrs)
                if tag == 'select':
                    self.current = attrs.get('id'); self.options[self.current] = []
                elif tag == 'option' and self.current is not None:
                    self.options[self.current].append(attrs.get('value'))
            def handle_endtag(self, tag):
                if tag == 'select': self.current = None
        with tempfile.TemporaryDirectory() as tmp:
            ef, rf, cf = Path(tmp) / 'english.json', Path(tmp) / 'russian.json', Path(tmp) / 'corrections.json'
            ef.write_text(json.dumps({'version': 1, 'spreads': {'14': {'segments': {'s1': ''}, 'history': [], 'spread_review': {'state': 'accepted'}},
                '15': {'segments': {}, 'history': [], 'spread_review': {'state': 'accepted'}},
                '16': {'segments': {}, 'history': [], 'spread_review': {'state': 'needs_work'}}}}), encoding='utf-8')
            rf.write_text(json.dumps({'version': 1, 'spreads': {'20': {'text': 'мой перевод'}, '21': {'text': ''}}}), encoding='utf-8')
            cf.write_text(json.dumps({'17': [{'old': 'a', 'new': 'b'}]}))
            with patch.object(inline_editor, 'EDITS_FILE', ef), patch.object(translation, 'EDITS_FILE', rf), patch.object(reader, 'CORRECTIONS_FILE', cf):
                html = reader.spread_tracking_panel('x & y')
                parsed = Selects(); parsed.feed(html)
                self.assertEqual(parsed.options['spread-edited-select'], ['', '14', '17', '20'])
                self.assertEqual(parsed.options['spread-accepted-select'], ['', '14', '15'])
                self.assertIn('Разворот 020 — отдельный перевод', html)
                self.assertIn('name="q" value="x &amp; y"', html)
                self.assertIn('не объединяется с постраничными правками', html)

    def test_parallel_save_conflicts_incomplete_and_unknown_blocks_are_safe(self):
        import book_document
        page = book_document.get_corpus().pages[21]
        with tempfile.TemporaryDirectory() as tmp:
            edits_p = Path(tmp) / 'edits.json'
            edits_p.write_text(json.dumps({'pages': {'22': {'old-block': 'НЕ ТЕРЯТЬ'}}, 'variant_choices': {}}, ensure_ascii=False))
            with patch.object(book_document, 'BOOK_EDITS_PATH', edits_p), \
                 patch.object(reader.Handler, 'log_message', lambda *a, **kw: None):
                srv = ThreadingHTTPServer(('127.0.0.1', 0), reader.Handler)
                thread = threading.Thread(target=srv.serve_forever, daemon=True); thread.start()
                base = f'http://127.0.0.1:{srv.server_port}'
                def post(data):
                    req = urllib.request.Request(base + '/parallel-translation/22', data=urllib.parse.urlencode(data).encode(), method='POST')
                    try:
                        with urllib.request.urlopen(req) as response:
                            return response.status, response.read().decode()
                    except urllib.error.HTTPError as exc:
                        return exc.code, exc.read().decode()
                try:
                    with urllib.request.urlopen(base + '/parallel/22') as response:
                        body = response.read().decode()
                    token = book_document.page_translation_revision(page)
                    self.assertIn(f'name="expected" value="{token}"', body)
                    merged, _ = book_document.get_page_translation(page)
                    ids = [b.block_id for b in page.blocks if b.tag != 'hr'] + [fn.fn_id for fn in page.footnotes]
                    form = {key: merged.get(key, '') for key in ids}
                    form.update({'expected': token, 'action': 'save', 'b2': 'ПЕРВАЯ ПРАВКА'})
                    stale = dict(form, b2='ВТОРАЯ <ПРАВКА>')
                    self.assertEqual(post(form)[0], 200)
                    self.assertEqual(book_document.load_user_page_edits()['22']['b2'], 'ПЕРВАЯ ПРАВКА')
                    self.assertEqual(book_document.load_user_page_edits()['22']['old-block'], 'НЕ ТЕРЯТЬ')
                    before = edits_p.read_bytes()
                    status, response = post(stale)
                    self.assertEqual(status, 409)
                    self.assertIn('ВТОРАЯ &lt;ПРАВКА&gt;', response)
                    self.assertEqual(edits_p.read_bytes(), before)
                    self.assertEqual(post({'action': 'reset', 'expected': token})[0], 409)
                    current = book_document.page_translation_revision(page)
                    status, response = post({'action': 'save', 'expected': current, 'b2': 'НЕПОЛНАЯ'})
                    self.assertEqual(status, 400)
                    self.assertIn('НЕПОЛНАЯ', response)
                    self.assertEqual(edits_p.read_bytes(), before)
                    edits_p.write_text('{broken', encoding='utf-8')
                    with self.assertRaises(ValueError):
                        book_document.save_user_page_edits(22, {'b2': 'не записывать'})
                    self.assertEqual(edits_p.read_text(), '{broken')
                finally:
                    srv.shutdown(); srv.server_close(); thread.join()

    def test_section_3_translation_and_disputed_variants_selection(self):
        import book_document
        # Chapter 07 (Section III, pages 26..48) is fully translated in book_translations_ru.json
        base = book_document.load_base_translations()
        for p in range(26, 49):
            self.assertIn(str(p), base)
            self.assertTrue(base[str(p)])
        html_p36 = reader.parallel_page(36)
        self.assertIn('doc2-variants-panel', html_p36)
        self.assertIn('doc2-variant-hl', html_p36)
        self.assertIn('doc2-en-variant-hl', html_p36)
        self.assertIn('p36-iron-dogs', html_p36)

        # Spread 23 also highlights and renders disputed variants
        spread_html = translation.panel(23, english_verified=True)
        self.assertIn('doc2-variants-panel', spread_html)
        self.assertIn('doc2-variant-hl', spread_html)
        self.assertIn('p36-iron-dogs', spread_html)

        # Selecting an alternative option updates both parallel page 36 and spread 23
        with tempfile.TemporaryDirectory() as tmp:
            edits_p = Path(tmp) / 'book_edits.json'
            spread_edits_p = Path(tmp) / 'spread_edits.json'
            with patch.object(book_document, 'BOOK_EDITS_PATH', edits_p), \
                 patch.object(translation, 'EDITS_FILE', spread_edits_p):
                ok, _ = book_document.apply_variant_choice('p36-iron-dogs', 'в мешке на железных таганах')
                self.assertTrue(ok)
                updated_p36 = reader.parallel_page(36)
                self.assertIn('в мешке на железных таганах', updated_p36)
                self.assertIn('✓2', updated_p36)
                updated_s23 = translation.panel(23, english_verified=True)
                self.assertIn('в мешке на железных таганах', updated_s23)

                # Custom variant via HTTP POST on /parallel-variant/36
                with patch.object(reader.Handler, 'log_message', lambda *a, **kw: None):
                    srv = ThreadingHTTPServer(('127.0.0.1', 0), reader.Handler)
                    t = threading.Thread(target=srv.serve_forever, daemon=True)
                    t.start()
                    base_url = f'http://127.0.0.1:{srv.server_port}'
                    try:
                        payload = urllib.parse.urlencode({
                            'variant_id': 'p36-iron-dogs',
                            'action': 'custom',
                            'custom_text': 'в мешке на чугунных печных подставках',
                        }).encode('utf-8')
                        req = urllib.request.Request(f'{base_url}/parallel-variant/36', data=payload, method='POST')
                        req.add_header('Content-Type', 'application/x-www-form-urlencoded')
                        with urllib.request.urlopen(req) as resp:
                            body = resp.read().decode('utf-8')
                            self.assertEqual(resp.status, 200)
                            self.assertIn('в мешке на чугунных печных подставках', body)
                            self.assertIn('Выбранный вариант перевода подставлен в текст и сохранён.', body)
                    finally:
                        srv.shutdown()
                        srv.server_close()
                        t.join()

    def test_section_4_foreign_prisons_part_2_and_variants(self):
        import book_document
        base = book_document.load_base_translations()
        corpus = book_document.get_corpus()
        for page in range(83, 113):
            expected = {b.block_id for b in corpus.pages[page - 1].blocks if b.tag != 'hr'}
            expected.update(f.fn_id for f in corpus.pages[page - 1].footnotes)
            self.assertEqual(set(base[str(page)]), expected, page)
            self.assertTrue(all(value.strip() for value in base[str(page)].values()), page)
        for spread in range(51, 68):
            self.assertTrue(translation.BASE_TRANSLATIONS[spread].strip(), spread)
        # The last spread also contains the beginning of page 112.
        self.assertIn('САН-ФЕРНАНДО', translation.BASE_TRANSLATIONS[67])
        self.assertIn('Тюрьму обслуживают терапевт,', translation.BASE_TRANSLATIONS[67])
        self.assertNotIn('хирург и капеллан; имеется также', translation.BASE_TRANSLATIONS[67])
        self.assertIn('АВСТРИЙСКАЯ ФЛАНДРИЯ', translation.BASE_TRANSLATIONS[62])
        for item in book_document.load_translation_variants():
            if 83 <= item['page'] <= 112:
                self.assertIn(item['options'][0], base[str(item['page'])][item['block_id']])
                self.assertIn(item['options'][0], translation.BASE_TRANSLATIONS[item['spread']])
                self.assertIn(item['id'], reader.parallel_page(item['page']))
                self.assertIn(item['id'], translation.panel(item['spread'], english_verified=True))
        # Page 112 contains only the footnote heading in the page corpus;
        # the table itself is present in spread 68 and is not invented here.
        self.assertEqual(base['112']['fn-1'], 'ТАБЕЛЬ ПИТАНИЯ В САН-ФЕРНАНДО.')

    def test_section_4_spain_and_france_continued(self):
        import book_document
        base = book_document.load_base_translations()
        corpus = book_document.get_corpus()
        for page in range(113, 131):
            source = corpus.pages[page - 1]
            expected = {b.block_id for b in source.blocks if b.tag != 'hr'}
            expected.update(f.fn_id for f in source.footnotes)
            self.assertEqual(set(base[str(page)]), expected, page)
            self.assertTrue(all(value.strip() for value in base[str(page)].values()))
        for spread in range(68, 78):
            self.assertTrue(translation.BASE_TRANSLATIONS[spread].strip())
        diet = translation.BASE_TRANSLATIONS[68]
        self.assertIn('¹ ТАБЛИЦА ПИТАНИЯ В САН-ФЕРНАНДО.', diet)
        self.assertIn('двадцать пять фунтов', diet)
        self.assertIn('² Олья', diet)
        self.assertIn('состоялась', translation.BASE_TRANSLATIONS[70][-100:])
        self.assertTrue(translation.BASE_TRANSLATIONS[71].startswith('при свете факелов'))
        self.assertIn('В комнатах\t47\nНа соломе\t209\nВ подземельях\t16\nВ лазаретах\t33\nВсего\t305', translation.BASE_TRANSLATIONS[73])
        self.assertIn('Всего — 305', base['121']['fn-1'])
        self.assertIn('ТЮРЬМА ДЛЯ ДОЛЖНИКОВ', base['130']['b0'].upper())
        self.assertIn('греческих и римско-католических церквях', translation.BASE_TRANSLATIONS[77])
        for item in book_document.load_translation_variants():
            if 113 <= item['page'] <= 130:
                self.assertIn(item['options'][0], base[str(item['page'])][item['block_id']])
                self.assertIn(item['options'][0], translation.BASE_TRANSLATIONS[item['spread']])
                self.assertIn(item['id'], reader.parallel_page(item['page']))
                self.assertIn(item['id'], translation.panel(item['spread'], english_verified=True))
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(book_document, 'BOOK_EDITS_PATH', Path(tmp) / 'book.json'), \
                 patch.object(translation, 'EDITS_FILE', Path(tmp) / 'spread.json'):
                ok, _ = book_document.apply_variant_choice('p117-kings-evidence', 'свидетелем короны')
                self.assertTrue(ok)
                self.assertIn('свидетелем короны', reader.parallel_page(117))
                self.assertIn('свидетелем короны', translation.panel(70, english_verified=True))

    def test_section_5_and_start_section_6(self):
        import book_document
        base = book_document.load_base_translations()
        corpus = book_document.get_corpus()
        for page in range(131, 141):
            source = corpus.pages[page - 1]
            expected = {b.block_id for b in source.blocks if b.tag != 'hr'}
            expected.update(f.fn_id for f in source.footnotes)
            self.assertEqual(set(base[str(page)]), expected, page)
            self.assertTrue(all(text.strip() for text in base[str(page)].values()), page)
        for spread in range(78, 84):
            self.assertTrue(translation.BASE_TRANSLATIONS[spread].strip(), spread)
        self.assertIn('16,882\t419', translation.BASE_TRANSLATIONS[79])
        self.assertIn('Эдинбургский Толбут\t13\t22', translation.BASE_TRANSLATIONS[81])
        self.assertIn('РАЗДЕЛ VI', translation.BASE_TRANSLATIONS[80])
        self.assertTrue(translation.BASE_TRANSLATIONS[81].startswith('позором'))
        self.assertTrue(translation.BASE_TRANSLATIONS[82].startswith('успехов в науке'))
        self.assertTrue(translation.BASE_TRANSLATIONS[83].startswith('ожидать страшных последствий'))
        self.assertIn('пример полной и действенной реформы', translation.BASE_TRANSLATIONS[83])
        for item in book_document.load_translation_variants():
            if 131 <= item['page'] <= 140:
                self.assertIn(item['options'][0], base[str(item['page'])][item['block_id']])
                self.assertIn(item['options'][0], translation.BASE_TRANSLATIONS[item['spread']])
                self.assertIn(item['id'], reader.parallel_page(item['page']))
                self.assertIn(item['id'], translation.panel(item['spread'], english_verified=True))
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(book_document, 'BOOK_EDITS_PATH', Path(tmp) / 'book.json'), \
                 patch.object(translation, 'EDITS_FILE', Path(tmp) / 'spread.json'):
                ok, _ = book_document.apply_variant_choice('p133-militia', 'местное ополчение')
                self.assertTrue(ok)
                self.assertIn('местное ополчение', reader.parallel_page(133))
                self.assertIn('местное ополчение', translation.panel(79, english_verified=True))

    def test_irish_prisons_and_newgate_translation(self):
        import book_document
        base = book_document.load_base_translations()
        corpus = book_document.get_corpus()
        for page in range(141, 149):
            source = corpus.pages[page - 1]
            expected = {b.block_id for b in source.blocks if b.tag != 'hr'}
            expected.update(f.fn_id for f in source.footnotes)
            self.assertEqual(set(base[str(page)]), expected, page)
            self.assertTrue(all(text.strip() for text in base[str(page)].values()), page)
        for spread in range(84, 89):
            self.assertTrue(translation.BASE_TRANSLATIONS[spread].strip(), spread)
        self.assertIn('Оковы с железными перекладинами жестоки', base['141']['b9'])
        self.assertIn('виски;²', translation.BASE_TRANSLATIONS[84])
        self.assertIn('¹ Запрет проносить', translation.BASE_TRANSLATIONS[85])
        self.assertTrue(translation.BASE_TRANSLATIONS[86].startswith('определённый срок'))
        self.assertIn('¹ Следует заметить', translation.BASE_TRANSLATIONS[86])
        self.assertIn('² Моя подробность', translation.BASE_TRANSLATIONS[86])
        self.assertIn('НЬЮГЕЙТ¹', translation.BASE_TRANSLATIONS[87])
        self.assertIn('1783. 22 августа\t113\t224', translation.BASE_TRANSLATIONS[87])
        self.assertTrue(translation.BASE_TRANSLATIONS[88].startswith('этих пособий'))
        self.assertIn('За каждый проступок\t0\t14\t10', translation.BASE_TRANSLATIONS[88])
        self.assertIn('При поступлении каждого должника в платное отделение\t0\t3\t0', base['148']['b9'])
        self.assertEqual(translation.BASE_TRANSLATIONS[84].count('\n\n¹ '), 2)
        self.assertEqual(translation.BASE_TRANSLATIONS[88].count('\n\n¹ '), 2)
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(book_document, 'BOOK_EDITS_PATH', Path(tmp) / 'book.json'), \
                 patch.object(translation, 'EDITS_FILE', Path(tmp) / 'spread.json'):
                for item in book_document.load_translation_variants():
                    if 141 <= item['page'] <= 148 or item['id'] == 'p140-bridewell':
                        self.assertIn(item['options'][0], base[str(item['page'])][item['block_id']])
                        self.assertIn(item['options'][0], translation.BASE_TRANSLATIONS[item['spread']])
                        self.assertIn(item['id'], reader.parallel_page(item['page']))
                        self.assertIn(item['id'], translation.panel(item['spread'], english_verified=True))
                custom = 'особый пользовательский вариант оков'
                ok, _ = book_document.apply_variant_choice('p141-bar-bolts', custom)
                self.assertTrue(ok)
                self.assertIn(custom, reader.parallel_page(141))
                self.assertIn(custom, translation.panel(85, english_verified=True))

    def test_newgate_and_fleet_continued(self):
        import book_document
        base = book_document.load_base_translations()
        corpus = book_document.get_corpus()
        for page in range(149, 153):
            source = corpus.pages[page - 1]
            expected = {b.block_id for b in source.blocks if b.tag != 'hr'}
            expected.update(f.fn_id for f in source.footnotes)
            self.assertEqual(set(base[str(page)]), expected, page)
            self.assertTrue(all(text.strip() for text in base[str(page)].values()), page)
        spread89 = translation.BASE_TRANSLATIONS[89]
        spread90 = translation.BASE_TRANSLATIONS[90]
        self.assertIn('За каждый ордер с возможностью освобождения под залог\t3\t6\t8', spread89)
        self.assertIn('1774. 26 апреля\t171\t71\t1782. 8 января\t62\t6', spread89)
        self.assertIn('¹ Снесена в 1845–1846 годах.', spread89)
        self.assertIn('² «Rules»', spread89)
        self.assertTrue(spread89.split('\n\n¹ ')[0].endswith('и'))
        self.assertTrue(spread90.startswith('темноватые'))
        self.assertIn('¹ Поборы такого же рода', spread90)
        self.assertIn('И за каждое дело сверх трёх\t0\t0\t4', spread90)
        self.assertIn('Помимо 1s. за каждое', base['152']['b5'])
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(book_document, 'BOOK_EDITS_PATH', Path(tmp) / 'book.json'), \
                 patch.object(translation, 'EDITS_FILE', Path(tmp) / 'spread.json'):
                for item in book_document.load_translation_variants():
                    if 149 <= item['page'] <= 152:
                        self.assertIn(item['options'][0], base[str(item['page'])][item['block_id']])
                        self.assertIn(item['options'][0], translation.BASE_TRANSLATIONS[item['spread']])
                        self.assertIn(item['id'], reader.parallel_page(item['page']))
                        self.assertIn(item['id'], translation.panel(item['spread'], english_verified=True))
                custom = 'название игры по выбору читателя'
                ok, _ = book_document.apply_variant_choice('p151-mississippi', custom)
                self.assertTrue(ok)
                self.assertIn(custom, reader.parallel_page(151))
                self.assertIn(custom, translation.panel(90, english_verified=True))

    def test_fleet_rules_and_poultry_compter(self):
        import book_document
        base = book_document.load_base_translations()
        corpus = book_document.get_corpus()
        for page in range(153, 157):
            source = corpus.pages[page - 1]
            expected = {b.block_id for b in source.blocks if b.tag != 'hr'}
            expected.update(f.fn_id for f in source.footnotes)
            self.assertEqual(set(base[str(page)]), expected, page)
            self.assertTrue(all(text.strip() for text in base[str(page)].values()), page)
        spread91 = translation.BASE_TRANSLATIONS[91]
        spread92 = translation.BASE_TRANSLATIONS[92]
        self.assertIn('восемнадцати законов', spread91)
        self.assertTrue(spread91.endswith('водостоков во'))
        self.assertTrue(spread92.startswith('дворе. Глашатай'))
        self.assertIn('1\t6\t8', base['155']['b0'])
        self.assertIn('0\t0\t7½', base['155']['b1'])
        self.assertIn('0\t0\t7½', spread92)
        self.assertIn('ПОЛТРИ-КОМПТЕР', spread92)
        self.assertIn('Двор маленький,', spread92)
        self.assertIn('¹ Следовало бы пожелать', spread92)
        self.assertIn('доктора Уильяма Смита', base['156']['fn-2'])
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(book_document, 'BOOK_EDITS_PATH', Path(tmp) / 'book.json'), \
                 patch.object(translation, 'EDITS_FILE', Path(tmp) / 'spread.json'):
                for item in book_document.load_translation_variants():
                    if 153 <= item['page'] <= 156:
                        self.assertIn(item['options'][0], base[str(item['page'])][item['block_id']])
                        self.assertIn(item['options'][0], translation.BASE_TRANSLATIONS[item['spread']])
                        self.assertIn(item['id'], reader.parallel_page(item['page']))
                        self.assertIn(item['id'], translation.panel(item['spread'], english_verified=True))
                custom = 'выбранное читателем название должности'
                ok, _ = book_document.apply_variant_choice('p153-tipstaff', custom)
                self.assertTrue(ok)
                self.assertIn(custom, reader.parallel_page(153))
                self.assertIn(custom, translation.panel(91, english_verified=True))

    def test_wood_street_compter_and_bridewell(self):
        import book_document
        base = book_document.load_base_translations()
        corpus = book_document.get_corpus()
        for page in (157, 158):
            source = corpus.pages[page - 1]
            expected = {b.block_id for b in source.blocks if b.tag != 'hr'}
            expected.update(f.fn_id for f in source.footnotes)
            self.assertEqual(set(base[str(page)]), expected, page)
            self.assertTrue(all(value.strip() for value in base[str(page)].values()), page)
        a, b = translation.BASE_TRANSLATIONS[93], translation.BASE_TRANSLATIONS[94]
        self.assertTrue(a.startswith('но, поскольку он вымощен'))
        self.assertTrue(a.split('\n\n¹ ')[0].endswith('чтобы их'))
        self.assertTrue(b.startswith('врач, доктор Леттсом'))
        self.assertIn('¹ В этой тюрьме', a)
        self.assertIn('¹ Поскольку мне часто', b)
        self.assertIn('² Словарь Джонсона.', b)
        self.assertIn('срок заключения ограничен сорока днями', base['157']['fn-1'])
        self.assertIn('восемь с половиной унций', base['158']['b3'])
        self.assertTrue(b.split('\n\n¹ ')[0].endswith('должны посещать'))
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(book_document, 'BOOK_EDITS_PATH', Path(tmp) / 'book.json'), \
                 patch.object(translation, 'EDITS_FILE', Path(tmp) / 'spread.json'):
                for item in book_document.load_translation_variants():
                    if 157 <= item['page'] <= 158:
                        self.assertIn(item['options'][0], base[str(item['page'])][item['block_id']])
                        self.assertIn(item['options'][0], translation.BASE_TRANSLATIONS[item['spread']])
                        self.assertIn(item['id'], reader.parallel_page(item['page']))
                        self.assertIn(item['id'], translation.panel(item['spread'], english_verified=True))
                custom = 'пользовательский вариант названия сбора'
                ok, _ = book_document.apply_variant_choice('p157-floorage', custom)
                self.assertTrue(ok)
                self.assertIn(custom, reader.parallel_page(157))
                self.assertIn(custom, translation.panel(93, english_verified=True))

    def test_bridewell_savoy_and_kings_bench(self):
        import book_document
        base = book_document.load_base_translations()
        corpus = book_document.get_corpus()
        for page in range(159, 166):
            source = corpus.pages[page - 1]
            expected = {b.block_id for b in source.blocks if b.tag != 'hr'}
            expected.update(f.fn_id for f in source.footnotes)
            self.assertEqual(set(base[str(page)]), expected, page)
            self.assertTrue(all(value.strip() for value in base[str(page)].values()), page)
        a, b, c = (translation.BASE_TRANSLATIONS[n] for n in (95, 96, 97))
        self.assertTrue(a.startswith('её каждое воскресенье'))
        self.assertTrue(a.endswith('несколько'))
        self.assertTrue(b.startswith('более проветриваемые'))
        self.assertTrue(b.endswith('несколько видов'))
        self.assertTrue(c.startswith('работы для бедных'))
        self.assertTrue(c.endswith('из моих'))
        self.assertIn('1772\t1709\t1778\t1027', a)
        self.assertIn('1783. 29 октября\t52', b)
        self.assertIn('1776. 28 мая\t395 (см. замечания)', c)
        self.assertIn('279', base['164']['b0'])
        self.assertIn('725', base['164']['b0'])
        self.assertTrue(translation.BASE_TRANSLATIONS[98].startswith('посещений'))
        self.assertIn('¹ 32-й год Георга II.', translation.BASE_TRANSLATIONS[98])
        self.assertIn('29. Заключённому', base['165']['b0'])
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(book_document, 'BOOK_EDITS_PATH', Path(tmp) / 'book.json'), \
                 patch.object(translation, 'EDITS_FILE', Path(tmp) / 'spread.json'):
                for item in book_document.load_translation_variants():
                    if 159 <= item['page'] <= 165:
                        self.assertIn(item['options'][0], base[str(item['page'])][item['block_id']])
                        self.assertIn(item['options'][0], translation.BASE_TRANSLATIONS[item['spread']])
                        self.assertIn(item['id'], reader.parallel_page(item['page']))
                        self.assertIn(item['id'], translation.panel(item['spread'], english_verified=True))
                custom = 'выбранный читателем вариант устройства'
                ok, _ = book_document.apply_variant_choice('p162-hemp-blocks', custom)
                self.assertTrue(ok)
                self.assertIn(custom, reader.parallel_page(162))
                self.assertIn(custom, translation.panel(97, english_verified=True))

    def test_kings_bench_marshalsea_and_hertfordshire(self):
        import book_document
        base = book_document.load_base_translations()
        corpus = book_document.get_corpus()
        for page in range(166, 171):
            source = corpus.pages[page - 1]
            expected = {b.block_id for b in source.blocks if b.tag != 'hr'}
            expected.update(f.fn_id for f in source.footnotes)
            self.assertEqual(set(base[str(page)]), expected, page)
            self.assertTrue(all(value.strip() for value in base[str(page)].values()), page)
        a, b, c = (translation.BASE_TRANSLATIONS[n] for n in (99, 100, 101))
        self.assertTrue(a.startswith('в суд или к судье'))
        self.assertTrue(a.endswith('и чтобы маршал'))
        self.assertTrue(b.startswith('устанавливал порядок'))
        self.assertIn('¹ Упразднена в 1849 году.', b)
        self.assertIn('² Изначально тюрьма', b)
        self.assertTrue(c.startswith('ХЕРТФОРДШИР'))
        self.assertIn('¹ Мне достоверно сообщили', c)
        self.assertIn('1776. 14 февраля\tзаключённых 2\t1782. 9 апреля\tзаключённых 1', c)
        self.assertIn('1776. 1 марта\tзаключённых 2\t1779. 24 апреля\tзаключённых 3', c)
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(book_document, 'BOOK_EDITS_PATH', Path(tmp) / 'book.json'), \
                 patch.object(translation, 'EDITS_FILE', Path(tmp) / 'spread.json'):
                for item in book_document.load_translation_variants():
                    if 166 <= item['page'] <= 170:
                        self.assertIn(item['options'][0], base[str(item['page'])][item['block_id']])
                        self.assertIn(item['options'][0], translation.BASE_TRANSLATIONS[item['spread']])
                        self.assertIn(item['id'], reader.parallel_page(item['page']))
                        self.assertIn(item['id'], translation.panel(item['spread'], english_verified=True))
                custom = 'выбранный читателем вариант наказания'
                ok, _ = book_document.apply_variant_choice('p170-gauntlet', custom)
                self.assertTrue(ok)
                self.assertIn(custom, reader.parallel_page(170))
                self.assertIn(custom, translation.panel(101, english_verified=True))

    def test_essex_kent_sussex_and_surrey(self):
        import book_document
        base = book_document.load_base_translations()
        corpus = book_document.get_corpus()
        for page in range(171, 177):
            source = corpus.pages[page - 1]
            expected = {b.block_id for b in source.blocks if b.tag != 'hr'}
            expected.update(f.fn_id for f in source.footnotes)
            self.assertEqual(set(base[str(page)]), expected, page)
            self.assertTrue(all(value.strip() for value in base[str(page)].values()), page)
        a, b, c = (translation.BASE_TRANSLATIONS[n] for n in (102, 103, 104))
        self.assertTrue(a.split('\n\n¹ ')[0].endswith('у них есть'))
        self.assertTrue(b.startswith('казарменные кровати'))
        self.assertIn('¹ Те удобства', a)
        self.assertIn('недостаток заботы о них', base['172']['fn-1'])
        self.assertNotIn('недостаток заботы о них', base['173']['b0'])
        self.assertIn('¹ Этот исправительный дом', b)
        self.assertIn('1773. 17 декабря\t11\t7\t1779. 9 марта\t12\t6', b)
        self.assertTrue(c.startswith('Эта тюрьма имеет два этажа'))
        self.assertIn('подача воды из Темзы была отключена', c)
        self.assertIn('плавучих тюрьмах', base['176']['fn-1'])
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(book_document, 'BOOK_EDITS_PATH', Path(tmp) / 'book.json'), \
                 patch.object(translation, 'EDITS_FILE', Path(tmp) / 'spread.json'):
                for item in book_document.load_translation_variants():
                    if 171 <= item['page'] <= 176:
                        self.assertIn(item['options'][0], base[str(item['page'])][item['block_id']])
                        self.assertIn(item['options'][0], translation.BASE_TRANSLATIONS[item['spread']])
                        self.assertIn(item['id'], reader.parallel_page(item['page']))
                        self.assertIn(item['id'], translation.panel(item['spread'], english_verified=True))
                custom = 'выбранный читателем исторический термин'
                ok, _ = book_document.apply_variant_choice('p173-hop-bagging', custom)
                self.assertTrue(ok)
                self.assertIn(custom, reader.parallel_page(173))
                self.assertIn(custom, translation.panel(103, english_verified=True))

    def test_prisons_through_berkshire(self):
        import book_document
        base = book_document.load_base_translations()
        corpus = book_document.get_corpus()
        for page in range(177, 187):
            source = corpus.pages[page - 1]
            expected = {b.block_id for b in source.blocks if b.tag != 'hr'}
            expected.update(f.fn_id for f in source.footnotes)
            self.assertEqual(set(base[str(page)]), expected, page)
            self.assertTrue(all(value.strip() for value in base[str(page)].values()), page)
        for spread in range(105, 111):
            self.assertTrue(translation.BASE_TRANSLATIONS[spread].strip(), spread)
        self.assertEqual(translation.BASE_TRANSLATIONS[105].count('\n\n¹ '), 2)
        self.assertIn('² Во время выездной сессии', translation.BASE_TRANSLATIONS[105])
        self.assertIn('¹ Он приковывал', translation.BASE_TRANSLATIONS[107])
        self.assertIn('² Несчастный должник', translation.BASE_TRANSLATIONS[107])
        self.assertEqual(translation.BASE_TRANSLATIONS[109].count('\n\n¹ '), 2)
        self.assertEqual(translation.BASE_TRANSLATIONS[110].count('\n\n¹ '), 2)
        self.assertIn('1774. 13 декабря\tзаключённых 3\t1779. 23 сентября\tзаключённых 6', translation.BASE_TRANSLATIONS[106])
        self.assertIn('Кузнецу за наложение и снятие оков\t0\t2\t0', translation.BASE_TRANSLATIONS[110])
        self.assertIn('опасности помешательства или отчаяния', base['186']['fn-1'])
        self.assertIn('двадцати мужчин и пяти женщин', base['185']['b11'])
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(book_document, 'BOOK_EDITS_PATH', Path(tmp) / 'book.json'), \
                 patch.object(translation, 'EDITS_FILE', Path(tmp) / 'spread.json'):
                for item in book_document.load_translation_variants():
                    if 177 <= item['page'] <= 185:
                        self.assertIn(item['options'][0], base[str(item['page'])][item['block_id']])
                        self.assertIn(item['options'][0], translation.BASE_TRANSLATIONS[item['spread']])
                        self.assertIn(item['id'], reader.parallel_page(item['page']))
                        self.assertIn(item['id'], translation.panel(item['spread'], english_verified=True))
                custom = 'выбранный читателем термин устройства'
                ok, _ = book_document.apply_variant_choice('p181-thumbscrews', custom)
                self.assertTrue(ok)
                self.assertIn(custom, reader.parallel_page(181))
                self.assertIn(custom, translation.panel(108, english_verified=True))

    def test_final_index_and_front_matter_complete_the_book(self):
        import book_document
        import re
        corpus = book_document.get_corpus()
        base = book_document.load_base_translations()
        pattern = r'(?<![A-Za-zА-Яа-яЁё])\d+(?:[-–]\d+)?'
        self.assertEqual(len(corpus.pages), 281)
        for page in corpus.pages:
            expected = {b.block_id for b in page.blocks if b.tag != 'hr'}
            expected.update(fn.fn_id for fn in page.footnotes)
            self.assertEqual(set(base[str(page.page_num)]), expected, page.page_num)
            self.assertTrue(all(value.strip() for value in base[str(page.page_num)].values()), page.page_num)
        for page in corpus.pages[274:]:
            for block in page.blocks:
                if block.tag == 'hr':
                    continue
                self.assertEqual(re.findall(pattern, block.en_text),
                                 re.findall(pattern, base[str(page.page_num)][block.block_id]),
                                 (page.page_num, block.block_id))
        for n in (159, 160):
            english = '\n'.join(v for v in reader.segment_state(n)[1].values() if v != 'INDEX')
            self.assertEqual(re.findall(pattern, english),
                             re.findall(pattern, translation.BASE_TRANSLATIONS[n]), n)
            self.assertIn('translation-index', translation.panel(n, english_verified=True))
        self.assertTrue(translation.BASE_TRANSLATIONS[159].startswith('Число жителей в Амстердаме'))
        self.assertTrue(translation.BASE_TRANSLATIONS[160].endswith('Зволле, 60'))
        self.assertIn('СОДЕРЖАНИЕ', translation.BASE_TRANSLATIONS[164])
        self.assertIn('ИЗДАТЕЛИ:', base['281']['b10'])
        items = [x for x in book_document.load_translation_variants() if 275 <= x['page'] <= 280]
        self.assertEqual(len(items), 10)
        with tempfile.TemporaryDirectory() as tmp:
            page_file, spread_file = Path(tmp) / 'pages.json', Path(tmp) / 'spreads.json'
            with patch.object(book_document, 'BOOK_EDITS_PATH', page_file), \
                 patch.object(translation, 'EDITS_FILE', spread_file):
                for item in items:
                    self.assertEqual(base[str(item['page'])][item['block_id']].count(item['options'][0]), 1)
                    self.assertEqual(translation.BASE_TRANSLATIONS[item['spread']].count(item['options'][0]), 1)
                    self.assertIn(item['id'], reader.parallel_page(item['page']))
                    self.assertIn('spread-var-' + item['id'], translation.panel(item['spread'], english_verified=True))
                output = reader.export_russian_translation().decode('utf-8')
                self.assertIn('Перевод подготовлен для всех страниц', output)
                self.assertIn('СТРАНИЦА 281', output)
                self.assertIn('ИЗДАТЕЛИ:', output)
                self.assertNotIn('перевод книги ещё не завершён', output)
                custom = 'проверенный исторический термин'
                ok, _ = book_document.apply_variant_choice('p276-ransomers', custom)
                self.assertTrue(ok)
                self.assertIn(custom, reader.parallel_page(276))
                self.assertIn(custom, translation.panel(159, english_verified=True))
                self.assertIn(custom, reader.export_russian_translation().decode('utf-8'))
                data = json.loads(page_file.read_text())
                data['pages']['1'] = {'b0': ''}
                page_file.write_text(json.dumps(data, ensure_ascii=False))
                self.assertIn('перевод книги ещё не завершён', reader.export_russian_translation().decode('utf-8'))

    def test_index_pages_and_spreads_preserve_references(self):
        import book_document
        import re
        base = book_document.load_base_translations()
        corpus = book_document.get_corpus()
        number_pattern = r'(?<![A-Za-zА-Яа-яЁё])\d+(?:[-–]\d+)?'
        for page in range(263, 275):
            source = corpus.pages[page - 1]
            expected = {b.block_id for b in source.blocks if b.tag != 'hr'}
            expected.update(fn.fn_id for fn in source.footnotes)
            self.assertEqual(set(base[str(page)]), expected, page)
            for block in source.blocks:
                if block.tag == 'hr':
                    continue
                ru = base[str(page)][block.block_id]
                self.assertTrue(ru.strip(), (page, block.block_id))
                self.assertEqual(re.findall(number_pattern, block.en_text),
                                 re.findall(number_pattern, ru), (page, block.block_id))
        for n in range(156, 159):
            english = '\n'.join(v for v in reader.segment_state(n)[1].values() if v != 'INDEX')
            russian = translation.BASE_TRANSLATIONS[n]
            self.assertEqual(re.findall(number_pattern, english), re.findall(number_pattern, russian), n)
            panel = translation.panel(n, english_verified=True)
            self.assertIn('translation-index', panel)
            self.assertIn('\n', russian)
        self.assertIn('.translation-index .verified-paragraph{white-space:pre-line', reader.STYLE)
        self.assertTrue(translation.BASE_TRANSLATIONS[156].endswith('Бремен, 62\n299'))
        self.assertTrue(translation.BASE_TRANSLATIONS[157].startswith('Бретон, аббат'))
        self.assertTrue(translation.BASE_TRANSLATIONS[158].endswith('Число казней в Амстердаме, 54'))
        self.assertIn('ro6', base['268']['b32'])
        self.assertIn('ro2 n.', base['269']['b10'])
        self.assertIn('g n.', base['268']['b2'])
        items = [x for x in book_document.load_translation_variants() if 263 <= x['page'] <= 273]
        self.assertEqual(len(items), 11)
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(book_document, 'BOOK_EDITS_PATH', Path(tmp) / 'pages.json'), \
                 patch.object(translation, 'EDITS_FILE', Path(tmp) / 'spreads.json'):
                for item in items:
                    self.assertEqual(base[str(item['page'])][item['block_id']].count(item['options'][0]), 1)
                    self.assertEqual(translation.BASE_TRANSLATIONS[item['spread']].count(item['options'][0]), 1)
                    self.assertIn(item['id'], reader.parallel_page(item['page']))
                    self.assertIn('spread-var-' + item['id'], translation.panel(item['spread'], english_verified=True))
                custom = 'пользовательский вариант записи о горячке'
                ok, _ = book_document.apply_variant_choice('p270-missing-heading', custom)
                self.assertTrue(ok)
                self.assertIn(custom, reader.parallel_page(270))
                self.assertIn(custom, translation.panel(158, english_verified=True))
                self.assertIn(custom, reader.export_russian_translation().decode('utf-8'))

    def test_transportation_tables_and_editorial_notes(self):
        import book_document
        base = book_document.load_base_translations()
        corpus = book_document.get_corpus()
        for page in range(253, 263):
            source = corpus.pages[page - 1]
            expected = {b.block_id for b in source.blocks if b.tag != 'hr'}
            expected.update(fn.fn_id for fn in source.footnotes)
            self.assertEqual(set(base[str(page)]), expected, page)
            self.assertTrue(all(value.strip() for value in base[str(page)].values()), page)
            for block in source.blocks:
                if block.tag != 'table':
                    continue
                en_rows = [line.split('\t') for line in block.en_text.splitlines()]
                ru_rows = [line.split('\t') for line in base[str(page)][block.block_id].splitlines()]
                self.assertEqual(len(en_rows), len(ru_rows), (page, block.block_id))
                for en, ru in zip(en_rows, ru_rows):
                    self.assertEqual(len(en), len(ru), (page, block.block_id, en))
                    for e, r in zip(en, ru):
                        if not e.strip() or e.strip().isdigit() or e.strip() in ('—', '4²'):
                            self.assertEqual(e, r, (page, block.block_id, en))
        for spread in range(150, 156):
            self.assertTrue(translation.BASE_TRANSLATIONS[spread].strip(), spread)
        self.assertTrue(translation.BASE_TRANSLATIONS[150].startswith('ТАБЛИЦА IV'))
        self.assertTrue(translation.BASE_TRANSLATIONS[152].endswith('Джордж Смит, бывший'))
        self.assertTrue(translation.BASE_TRANSLATIONS[153].startswith('смотритель исправительного дома'))
        self.assertTrue(translation.BASE_TRANSLATIONS[154].endswith('в конце'))
        self.assertTrue(translation.BASE_TRANSLATIONS[155].startswith('прошлого века'))
        self.assertIn('«Уплачено тюремщиком графства Суррей за копию списка\t£0\t7\t6', base['254']['fn-1'])
        self.assertIn('«И тюремщиком каждого из других графств\t0\t5\t0', translation.BASE_TRANSLATIONS[151])
        self.assertIn('1782–1783\t—\t—\t6\t—\t52\t1\t—\t—\t49', base['256']['b10'])
        self.assertIn('ПРИМЕЧАНИЕ F. — КАЗНИ В АНГЛИИ', translation.BASE_TRANSLATIONS[155])
        self.assertIn('.translation-table.statistical-table .restored-row{grid-template-columns:minmax(58px,2.4fr) repeat(var(--numeric-cols),minmax(0,1fr))}', reader.STYLE)
        self.assertIn('--numeric-cols:10', translation.render_translation(translation.BASE_TRANSLATIONS[152]))
        items = [x for x in book_document.load_translation_variants() if 253 <= x['page'] <= 262]
        self.assertEqual(len(items), 10)
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(book_document, 'BOOK_EDITS_PATH', Path(tmp) / 'pages.json'), \
                 patch.object(translation, 'EDITS_FILE', Path(tmp) / 'spreads.json'):
                for item in items:
                    self.assertIn(item['options'][0], base[str(item['page'])][item['block_id']])
                    self.assertIn(item['options'][0], translation.BASE_TRANSLATIONS[item['spread']])
                    self.assertIn(item['id'], reader.parallel_page(item['page']))
                    self.assertIn('spread-var-' + item['id'], translation.panel(item['spread'], english_verified=True))
                custom = 'пользовательский судебный список'
                ok, _ = book_document.apply_variant_choice('p254-calendar', custom)
                self.assertTrue(ok)
                self.assertIn(custom, reader.parallel_page(254))
                self.assertIn(custom, translation.panel(151, english_verified=True))
                self.assertIn(custom, reader.export_russian_translation().decode('utf-8'))

    def test_conclusion_and_statistical_tables(self):
        import book_document
        base = book_document.load_base_translations()
        corpus = book_document.get_corpus()
        for page in range(243, 253):
            source = corpus.pages[page - 1]
            expected = {b.block_id for b in source.blocks if b.tag != 'hr'}
            expected.update(fn.fn_id for fn in source.footnotes)
            self.assertEqual(set(base[str(page)]), expected, page)
            self.assertTrue(all(value.strip() for value in base[str(page)].values()), page)
            for block in source.blocks:
                if block.tag != 'table':
                    continue
                en_rows = [line.split('\t') for line in block.en_text.splitlines()]
                ru_rows = [line.split('\t') for line in base[str(page)][block.block_id].splitlines()]
                self.assertEqual(len(en_rows), len(ru_rows), (page, block.block_id))
                for en, ru in zip(en_rows, ru_rows):
                    self.assertEqual(len(en), len(ru), (page, block.block_id, en))
                    for e, r in zip(en, ru):
                        if not e.strip() or e.strip().isdigit():
                            self.assertEqual(e, r, (page, block.block_id, en))
        for spread in range(143, 150):
            self.assertTrue(translation.BASE_TRANSLATIONS[spread].strip(), spread)
        self.assertTrue(translation.BASE_TRANSLATIONS[143].startswith('из содержащегося выше'))
        self.assertTrue(translation.BASE_TRANSLATIONS[143].endswith('необходимых целей,'))
        self.assertTrue(translation.BASE_TRANSLATIONS[144].startswith('ни какого-либо лица'))
        self.assertIn('¹ Я не включаю тех больных осуждённых', translation.BASE_TRANSLATIONS[147])
        self.assertIn('262', base['246']['b0'])
        self.assertIn('282', base['248']['b1'])
        self.assertIn('ТАБЛИЦА IV', base['252']['b2'])
        self.assertNotIn('ТАБЛИЦА IV', translation.BASE_TRANSLATIONS[149])
        items = [x for x in book_document.load_translation_variants() if 243 <= x['page'] <= 251]
        self.assertEqual(len(items), 8)
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(book_document, 'BOOK_EDITS_PATH', Path(tmp) / 'pages.json'), \
                 patch.object(translation, 'EDITS_FILE', Path(tmp) / 'spreads.json'):
                for item in items:
                    self.assertIn(item['options'][0], base[str(item['page'])][item['block_id']])
                    self.assertIn(item['options'][0], translation.BASE_TRANSLATIONS[item['spread']])
                    self.assertIn(item['id'], reader.parallel_page(item['page']))
                    self.assertIn(item['id'], translation.panel(item['spread'], english_verified=True))
                custom = 'пользовательское обозначение заявителя'
                ok, _ = book_document.apply_variant_choice('p243-informer', custom)
                self.assertTrue(ok)
                self.assertIn(custom, reader.parallel_page(243))
                self.assertIn(custom, translation.panel(144, english_verified=True))
                self.assertIn(custom, reader.export_russian_translation().decode('utf-8'))

    def test_penitentiary_regulations_and_conclusions(self):
        import book_document
        base = book_document.load_base_translations()
        corpus = book_document.get_corpus()
        for page in range(233, 243):
            source = corpus.pages[page - 1]
            expected = {b.block_id for b in source.blocks if b.tag != 'hr'}
            expected.update(fn.fn_id for fn in source.footnotes)
            self.assertEqual(set(base[str(page)]), expected, page)
            self.assertTrue(all(value.strip() for value in base[str(page)].values()), page)
        for spread in range(138, 143):
            self.assertTrue(translation.BASE_TRANSLATIONS[spread].strip(), spread)
        self.assertTrue(translation.BASE_TRANSLATIONS[138].startswith('работает на Темзе'))
        self.assertIn('¹ Парламентский акт о пенитенциарных домах', translation.BASE_TRANSLATIONS[139])
        self.assertIn('ЗАКЛЮЧЕНИЕ', translation.BASE_TRANSLATIONS[140])
        self.assertIn('¹ «Сколько людей этого класса', translation.BASE_TRANSLATIONS[141])
        self.assertIn('² «Если господа медики', translation.BASE_TRANSLATIONS[141])
        self.assertIn('по предлагаемому рациону', translation.BASE_TRANSLATIONS[142])
        self.assertIn('сто фунтов', base['239']['b1'])
        self.assertIn('не менее пяти фунтов', base['240']['b0'])
        self.assertIn('ignoramus', base['242']['b0'])
        for item in book_document.load_translation_variants():
            if 233 <= item['page'] <= 240:
                self.assertIn(item['options'][0], base[str(item['page'])][item['block_id']])
                self.assertIn(item['options'][0], translation.BASE_TRANSLATIONS[item['spread']])
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(book_document, 'BOOK_EDITS_PATH', Path(tmp) / 'pages.json'), \
                 patch.object(translation, 'EDITS_FILE', Path(tmp) / 'spreads.json'):
                self.assertIn('p233-turnstiles', reader.parallel_page(233))
                self.assertIn('p233-turnstiles', translation.panel(138, english_verified=True))
                ok, _ = book_document.apply_variant_choice('p233-turnstiles', 'проверенные ограждения')
                self.assertTrue(ok)
                self.assertIn('проверенные ограждения', reader.parallel_page(233))
                self.assertIn('проверенные ограждения', translation.panel(138, english_verified=True))
                export = reader.export_russian_translation().decode('utf-8')
                self.assertIn('проверенные ограждения', export)
                self.assertIn('СТРАНИЦА 242', export)

    def test_hulks_fever_and_penitentiary_houses(self):
        import book_document
        base = book_document.load_base_translations()
        corpus = book_document.get_corpus()
        for page in range(223, 233):
            source = corpus.pages[page - 1]
            expected = {b.block_id for b in source.blocks if b.tag != 'hr'}
            expected.update(fn.fn_id for fn in source.footnotes)
            self.assertEqual(set(base[str(page)]), expected, page)
            self.assertTrue(all(value.strip() for value in base[str(page)].values()), page)
        for spread in range(133, 138):
            self.assertTrue(translation.BASE_TRANSLATIONS[spread].strip(), spread)
        self.assertIn('в Уоррене', base['223']['b0'])
        self.assertIn('¹ «Некоторые утверждают', translation.BASE_TRANSLATIONS[135])
        self.assertIn('² «Тюремщик в Рединге', translation.BASE_TRANSLATIONS[135])
        self.assertIn('Всего\t1937', translation.BASE_TRANSLATIONS[136])
        self.assertIn('¹ Поскольку тюремная горячка', translation.BASE_TRANSLATIONS[136])
        self.assertIn('² «Здесь, возможно, уместно', translation.BASE_TRANSLATIONS[136])
        self.assertIn('³ «После моего возвращения', translation.BASE_TRANSLATIONS[136])
        self.assertIn('Божественное Провидение', translation.BASE_TRANSLATIONS[137])
        self.assertIn('Р——д У——фф\t£2\t2\t0', base['229']['fn-2'])
        self.assertIn('У——м А——н\t2\t2\t0', translation.BASE_TRANSLATIONS[137])
        for item in book_document.load_translation_variants():
            if 222 <= item['page'] <= 229 and item['spread'] >= 133:
                self.assertIn(item['options'][0], base[str(item['page'])][item['block_id']])
                self.assertIn(item['options'][0], translation.BASE_TRANSLATIONS[item['spread']])
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(book_document, 'BOOK_EDITS_PATH', Path(tmp) / 'pages.json'), \
                 patch.object(translation, 'EDITS_FILE', Path(tmp) / 'spreads.json'):
                self.assertIn('p223-warren', reader.parallel_page(223))
                self.assertIn('p223-warren', translation.panel(133, english_verified=True))
                ok, _ = book_document.apply_variant_choice('p223-warren', 'в названном месте')
                self.assertTrue(ok)
                self.assertIn('в названном месте', reader.parallel_page(223))
                self.assertIn('в названном месте', translation.panel(133, english_verified=True))
                export = reader.export_russian_translation().decode('utf-8')
                self.assertIn('в названном месте', export)
                self.assertIn('СТРАНИЦА 232', export)

    def test_quarantine_schools_and_start_of_hulks(self):
        import book_document
        base = book_document.load_base_translations()
        corpus = book_document.get_corpus()
        for page in range(213, 223):
            source = corpus.pages[page - 1]
            expected = {b.block_id for b in source.blocks if b.tag != 'hr'}
            expected.update(fn.fn_id for fn in source.footnotes)
            self.assertEqual(set(base[str(page)]), expected, page)
            self.assertTrue(all(value.strip() for value in base[str(page)].values()), page)
        for spread in range(129, 133):
            self.assertTrue(translation.BASE_TRANSLATIONS[spread].strip(), spread)
        self.assertIn('¹ «Эта комната была побелена', translation.BASE_TRANSLATIONS[129])
        self.assertIn('¹ «Через несколько дней после отплытия', translation.BASE_TRANSLATIONS[130])
        self.assertIn('¹ «Я часто упоминал', translation.BASE_TRANSLATIONS[130])
        self.assertIn('² Говард построил', translation.BASE_TRANSLATIONS[130])
        self.assertIn('приходящих учеников', translation.BASE_TRANSLATIONS[131])
        self.assertIn('ОБЩИЕ ПРАВИЛА', translation.BASE_TRANSLATIONS[132])
        self.assertIn('сто семьдесят шесть', base['222']['b1'])
        for item in book_document.load_translation_variants():
            if 213 <= item['page'] <= 219:
                self.assertIn(item['options'][0], base[str(item['page'])][item['block_id']])
                self.assertIn(item['options'][0], translation.BASE_TRANSLATIONS[item['spread']])
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(book_document, 'BOOK_EDITS_PATH', Path(tmp) / 'pages.json'), \
                 patch.object(translation, 'EDITS_FILE', Path(tmp) / 'spreads.json'):
                self.assertIn('p213-foul-bill', reader.parallel_page(213))
                self.assertIn('p213-foul-bill', translation.panel(129, english_verified=True))
                ok, _ = book_document.apply_variant_choice('p213-foul-bill', 'с особым свидетельством')
                self.assertTrue(ok)
                self.assertIn('с особым свидетельством', reader.parallel_page(213))
                self.assertIn('с особым свидетельством', translation.panel(129, english_verified=True))
                export = reader.export_russian_translation().decode('utf-8')
                self.assertIn('с особым свидетельством', export)
                self.assertIn('СТРАНИЦА 222', export)

    def test_section_vii_finished_through_wales(self):
        import book_document
        base = book_document.load_base_translations()
        corpus = book_document.get_corpus()
        for page in range(207, 213):
            source = corpus.pages[page - 1]
            self.assertEqual(source.chapter_idx, 11)
            expected = {b.block_id for b in source.blocks if b.tag != 'hr'}
            expected.update(fn.fn_id for fn in source.footnotes)
            self.assertEqual(set(base[str(page)]), expected, page)
            self.assertTrue(all(value.strip() for value in base[str(page)].values()), page)
        self.assertEqual(corpus.pages[212].chapter_idx, 12)
        self.assertIn('213', base)
        for spread in range(124, 129):
            self.assertTrue(translation.BASE_TRANSLATIONS[spread].strip(), spread)
        self.assertIn('под землёй,²', translation.BASE_TRANSLATIONS[124])
        self.assertIn('² В винный погреб', translation.BASE_TRANSLATIONS[124])
        self.assertIn('¹ Над скамьёй судьи', translation.BASE_TRANSLATIONS[124])
        self.assertIn('двадцать семь недель', translation.BASE_TRANSLATIONS[124])
        self.assertTrue(translation.BASE_TRANSLATIONS[125].startswith('в 2s. 6d.'))
        self.assertIn('¹ «Все постельные принадлежности', translation.BASE_TRANSLATIONS[126])
        self.assertIn('² «В городской тюрьме Честера', translation.BASE_TRANSLATIONS[126])
        self.assertIn('1782. 24 сентября\t3\t0', translation.BASE_TRANSLATIONS[128])
        self.assertIn('¹ «Прежде чем оставить этот предмет', translation.BASE_TRANSLATIONS[128])
        for item in book_document.load_translation_variants():
            if 207 <= item['page'] <= 212:
                self.assertIn(item['options'][0], base[str(item['page'])][item['block_id']])
                self.assertIn(item['options'][0], translation.BASE_TRANSLATIONS[item['spread']])
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(book_document, 'BOOK_EDITS_PATH', Path(tmp) / 'pages.json'), \
                 patch.object(translation, 'EDITS_FILE', Path(tmp) / 'spreads.json'):
                self.assertIn('p209-oakum', reader.parallel_page(209))
                self.assertIn('p209-oakum', translation.panel(126, english_verified=True))
                ok, _ = book_document.apply_variant_choice('p209-oakum', 'работой по разборке канатов')
                self.assertTrue(ok)
                self.assertIn('работой по разборке канатов', reader.parallel_page(209))
                self.assertIn('работой по разборке канатов', translation.panel(126, english_verified=True))
                export = reader.export_russian_translation().decode('utf-8')
                self.assertIn('работой по разборке канатов', export)
                self.assertIn('СТРАНИЦА 212', export)
                self.assertIn('СТРАНИЦА 213', export)

    def test_prisons_bodmin_through_lancaster(self):
        import book_document
        base = book_document.load_base_translations()
        corpus = book_document.get_corpus()
        for page in range(197, 207):
            source = corpus.pages[page - 1]
            expected = {b.block_id for b in source.blocks if b.tag != 'hr'}
            expected.update(fn.fn_id for fn in source.footnotes)
            self.assertEqual(set(base[str(page)]), expected, page)
            self.assertTrue(all(value.strip() for value in base[str(page)].values()), page)
        for n in range(118, 124):
            self.assertTrue(translation.BASE_TRANSLATIONS[n].strip(), n)
        self.assertTrue(translation.BASE_TRANSLATIONS[118].startswith('семь пенсов за дюжину'))
        self.assertIn('поскольку получают довольствие от графства,', translation.BASE_TRANSLATIONS[118])
        self.assertTrue(translation.BASE_TRANSLATIONS[119].startswith('получают только шестую часть'))
        self.assertTrue(translation.BASE_TRANSLATIONS[119].endswith('Никому'))
        self.assertTrue(translation.BASE_TRANSLATIONS[120].startswith('нельзя разрешать'))
        self.assertIn('если нет, перед его лицом', base['202']['fn-1'])
        self.assertNotIn('перед его лицом', base['203']['b3'])
        self.assertIn('святой церкви', base['202']['b5'].lower())
        self.assertIn('¹ Над скамьёй судьи', base['206']['b6'])
        self.assertNotIn('скамьёй судьи', base['206']['fn-1'])
        for item in book_document.load_translation_variants():
            if 197 <= item['page'] <= 205:
                self.assertIn(item['options'][0], base[str(item['page'])][item['block_id']])
                self.assertIn(item['options'][0], translation.BASE_TRANSLATIONS[item['spread']])
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(book_document, 'BOOK_EDITS_PATH', Path(tmp) / 'pages.json'), \
                 patch.object(translation, 'EDITS_FILE', Path(tmp) / 'spreads.json'):
                self.assertIn('p197-supersedeas', reader.parallel_page(197))
                self.assertIn('p197-supersedeas', translation.panel(119, english_verified=True))
                ok, _ = book_document.apply_variant_choice('p197-supersedeas', 'новый судебный приказ')
                self.assertTrue(ok)
                self.assertIn('новый судебный приказ', reader.parallel_page(197))
                self.assertIn('новый судебный приказ', translation.panel(119, english_verified=True))
                self.assertIn('новый судебный приказ', reader.export_russian_translation().decode('utf-8'))

    def test_prisons_oxford_through_cornwall(self):
        import book_document
        base = book_document.load_base_translations()
        corpus = book_document.get_corpus()
        for page in range(187, 197):
            source = corpus.pages[page - 1]
            expected = {b.block_id for b in source.blocks if b.tag != 'hr'}
            expected.update(f.fn_id for f in source.footnotes)
            self.assertEqual(set(base[str(page)]), expected, page)
            self.assertTrue(all(value.strip() for value in base[str(page)].values()), page)
        for n in range(111, 118):
            self.assertTrue(translation.BASE_TRANSLATIONS[n].strip(), n)
        self.assertIn('опасности помешательства или отчаяния', translation.BASE_TRANSLATIONS[111])
        self.assertIn('возникает опасность приобрести привычку', translation.BASE_TRANSLATIONS[112])
        self.assertIn('целый скелет с лёгкими цепями', base['188']['fn-1'])
        self.assertNotIn('целый скелет с лёгкими цепями', base['189']['b5'])
        self.assertEqual(translation.BASE_TRANSLATIONS[113].count('\n\n¹ '), 2)
        self.assertIn('¹ Магистраты могут', translation.BASE_TRANSLATIONS[114])
        self.assertIn('² Знаменитому устройству', translation.BASE_TRANSLATIONS[114])
        self.assertIn('³ Письмо старшего доктора', translation.BASE_TRANSLATIONS[114])
        self.assertIn('¹ Этот господин', translation.BASE_TRANSLATIONS[115])
        self.assertIn('² Воскресные школы', translation.BASE_TRANSLATIONS[115])
        self.assertIn('¹ Палата общин получила бы много таких отчётов', translation.BASE_TRANSLATIONS[116])
        self.assertIn('1778.\tНичего не потрачено,\tничего не заработано\t6\t4', translation.BASE_TRANSLATIONS[116])
        self.assertTrue(translation.BASE_TRANSLATIONS[117].endswith('по четыре —'))
        self.assertIn('пятьдесят два фута на сорок четыре', base['196']['b4'])
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(book_document, 'BOOK_EDITS_PATH', Path(tmp) / 'book.json'), \
                 patch.object(translation, 'EDITS_FILE', Path(tmp) / 'spread.json'):
                for item in book_document.load_translation_variants():
                    if 186 <= item['page'] <= 195:
                        self.assertIn(item['options'][0], base[str(item['page'])][item['block_id']])
                        self.assertIn(item['options'][0], translation.BASE_TRANSLATIONS[item['spread']])
                        self.assertIn(item['id'], reader.parallel_page(item['page']))
                        self.assertIn(item['id'], translation.panel(item['spread'], english_verified=True))
                custom = 'пользовательский вариант исторического термина'
                ok, _ = book_document.apply_variant_choice('p193-henges', custom)
                self.assertTrue(ok)
                self.assertIn(custom, reader.parallel_page(193))
                self.assertIn(custom, translation.panel(116, english_verified=True))

    def test_section_4_foreign_prisons_part_1_and_variants(self):
        import book_document
        base = book_document.load_base_translations()
        for p in range(49, 83):
            self.assertIn(str(p), base)
            self.assertTrue(base[str(p)])
        for s in range(31, 51):
            self.assertTrue(translation.current_text(s).strip())

        # Amsterdam table on page 55 / spread 35 and Russia chapters on pages 72..78
        html_p55 = reader.parallel_page(55)
        self.assertIn('288', html_p55)
        self.assertIn('АМСТЕРДАМ', html_p55)

        html_p72 = reader.parallel_page(72)
        self.assertIn('РОССИЯ', html_p72)
        self.assertIn('p72-catherine-nakaz', html_p72)
        self.assertIn('doc2-variants-panel', html_p72)

        html_p77 = reader.parallel_page(77)
        self.assertIn('Бутырках', html_p77)
        self.assertIn('Квас', html_p77)

        spread_45 = translation.panel(45, english_verified=True)
        self.assertIn('p72-catherine-nakaz', spread_45)

        with tempfile.TemporaryDirectory() as tmp:
            edits_p = Path(tmp) / 'book_edits.json'
            spread_edits_p = Path(tmp) / 'spread_edits.json'
            with patch.object(book_document, 'BOOK_EDITS_PATH', edits_p), \
                 patch.object(translation, 'EDITS_FILE', spread_edits_p):
                nakaz_opt = (
                    'Не должно сажать в одно место: 1) обвиняемого, против которого суть токмо вероятности; '
                    '2) изобличённого во преступлении; 3) осуждённого к заключению в темницу в наказание.'
                )
                ok, _ = book_document.apply_variant_choice('p72-catherine-nakaz', nakaz_opt)
                self.assertTrue(ok)
                self.assertIn('суть токмо вероятности', reader.parallel_page(72))
                self.assertIn('суть токмо вероятности', translation.panel(45, english_verified=True))


if __name__ == '__main__':
    unittest.main()
