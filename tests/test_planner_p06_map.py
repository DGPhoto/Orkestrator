"""Offline plan maps from temporary instances. No browser, agents or external commands."""
import io
import json
import re
import tempfile
import unittest
import xml.etree.ElementTree as ET
from contextlib import redirect_stderr, redirect_stdout
from html import escape
from pathlib import Path
from unittest.mock import patch

from orchestrator.planner.__main__ import main


def save(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding='utf-8')


def task(tid, **extra):
    return {'id': tid, 'title': 'Task ' + tid, 'description': f'Instructions for {tid} in src/{tid}.py',
            'objective': 'Deliver ' + tid, 'acceptance_criteria': [f'Check {tid}', 'Review changes'],
            'repository': 'app', 'integration_branch': 'dev', 'stream': 'work', 'priority': 'normal',
            'allowed_paths': [f'src/{tid}.py'], **extra}


def graph(page):
    svg = ET.fromstring(re.search(r'<svg .*?</svg>', page, re.S)[0])
    nodes = {node.get('data-id'): node for node in svg.findall('g[@data-id]')}
    return svg, nodes


def panel(page, tid):
    return page.split(f'<dialog id="task-{tid}"', 1)[1].split('</dialog>', 1)[0]


class PlanMap(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = Path(tmp.name).resolve()
        self.root = self.base / 'instance'
        self.repo = self.base / 'repository'
        self.repo.mkdir()
        self.out = self.base / 'reports' / 'map.html'
        self.installed = self.root / 'state' / 'plan' / 'current.json'
        self.initial = self.root / 'plan.json'
        self.states = self.root / 'state' / 'tasks'
        save(self.root / 'project.json', {
            'project': {'id': 'example'},
            'repositories': {'app': {'url': self.repo.as_uri(), 'integration_branches': {'dev': {}}}},
            'workers': {'development': 1},
            'agents': {'one': {'command': ['fake'], 'max_sessions': 2}, 'two': {'command': ['fake']}},
            'roles': {'author': 'one', 'reviewer': 'two'},
            'validation': {'steps': [{'name': 'check', 'command': ['fake']}]}})
        self.title = 'Find <script>alert("x")</script> & "review"'
        self.full = 'Full instructions\n  for B & C\n</div><script>bad()</script>\nLast line ✓'
        self.tasks = [
            task('C', depends_on=['B', 'A'], description_file='missing.md'),
            task('B', depends_on=['A'], title=self.title, priority='urgent',
                 description_file='full.md', description='Short version', allowed_paths=['src/B&<1>.py']),
            task('A'), task('D', allowed_paths=['src/B&<1>.py']),
            task('E', status='suspended'), task('F', depends_on=['B']), task('G')]
        save(self.initial, {'schema_version': 1, 'tasks': [task('OLD')]})
        save(self.installed, {'schema_version': 1, 'priorities': ['urgent', 'normal'], 'tasks': self.tasks})
        (self.root / 'full.md').write_bytes(self.full.encode('utf-8-sig'))
        save(self.states / 'A.json', {'status': 'DONE'})
        save(self.states / 'F.json', {'status': 'REVIEWING', 'report': 'private state'})
        guard = patch('subprocess.Popen', side_effect=AssertionError('unexpected command'))
        guard.start()
        self.addCleanup(guard.stop)

    def invoke(self, *args, expected=0, out=None):
        output = io.StringIO()
        with redirect_stdout(output), redirect_stderr(output):
            code = main(['map', '--instance', str(self.root), '--out', str(out or self.out), *args])
        self.assertEqual(code, expected, output.getvalue())
        return output.getvalue()

    def page(self, *args):
        self.invoke(*args)
        return self.out.read_text(encoding='utf-8')

    def test_graph_levels_directions_conflicts_status_and_limited_start(self):
        page = self.page()
        svg, nodes = graph(page)
        self.assertEqual(set(nodes), set('ABCDEFG'))
        x = {tid: int(node.get('transform').split('(')[1].split()[0]) for tid, node in nodes.items()}
        self.assertEqual(len(set(x.values())), 3)
        arrows = svg.findall('path[@class="dependency"]')
        self.assertEqual({(p.get('data-from'), p.get('data-to')) for p in arrows},
                         {('A', 'B'), ('A', 'C'), ('B', 'C'), ('B', 'F')})
        for arrow in arrows:
            self.assertLess(x[arrow.get('data-from')], x[arrow.get('data-to')])
            self.assertEqual(arrow.get('marker-end'), 'url(#arrow)')
        conflict, = svg.findall('g[@class="conflict"]')
        self.assertIn('both change src/B&<1>.py', conflict.findtext('title'))
        self.assertIsNotNone(conflict.find('path[@stroke-dasharray]'))
        self.assertEqual(conflict.get('aria-controls'), 'reason')
        for tid, status in [('A', 'Completed'), ('B', 'To do'), ('E', 'Suspended'), ('F', 'In progress')]:
            self.assertEqual(nodes[tid].findtext('text[@class="status"]'), status)
        self.assertIn('faded', nodes['A'].get('class'))
        self.assertEqual([tid for tid, n in nodes.items() if 'first' in n.get('class')], ['B'])
        self.assertIn('Priority urgent', nodes['B'].get('aria-label'))
        for fragment in ('Tasks remaining</dt><dd>6', 'Completed</dt><dd>1', 'Can start now</dt><dd class="starts">1',
                         '2 could start without slot limits', 'Conflicting pairs</dt><dd class="pairs">1',
                         'Missing description file (1)'):
            self.assertIn(fragment, page)

    def test_panels_escape_content_and_support_keyboard_search_and_touch(self):
        page = self.page()
        _, nodes = graph(page)
        for task_data in self.tasks:
            tid = task_data['id']
            self.assertEqual(nodes[tid].get('tabindex'), '0')
            self.assertEqual(nodes[tid].get('aria-controls'), 'task-' + tid)
            body = panel(page, tid)
            description = self.full if tid == 'B' else task_data['description']
            for text in [description, task_data['title'], task_data['objective'],
                         *task_data['acceptance_criteria'], *task_data['allowed_paths']]:
                self.assertIn(escape(text), body)
        self.assertIn('<li>A</li>', panel(page, 'B'))
        self.assertIn('With D because both change src/B&amp;&lt;1&gt;.py', panel(page, 'B'))
        self.assertIn('With B because', panel(page, 'D'))
        self.assertIn('Cannot read missing.md', panel(page, 'C'))
        self.assertEqual(nodes['B'].get('data-title'), self.title)
        self.assertNotIn('Short version', page)
        self.assertNotIn('private state', page)
        self.assertEqual(page.count('<script>'), 1)
        self.assertNotIn('innerHTML', page)
        self.assertNotRegex(page, r'(?i)https?://|\bsrc=|\bhref=|@import|\bfetch\(')
        for feature in ('prefers-color-scheme', 'overflow:auto', 'type="search"', 'node.dataset.title',
                        'node.dataset.id', "addEventListener('click'", "event.key === 'Enter'", '.showModal()'):
            self.assertIn(feature, page)

    def test_all_simulates_full_plan_but_retains_saved_status(self):
        save(self.states / 'A.json', {'integrated_sha': 'abc123', 'status': 'INTEGRATING'})
        save(self.states / 'F.json', {'status': 'SUSPENDED', 'started': True})
        self.assertIn('faded', graph(self.page())[1]['A'].get('class'))
        page = self.page('--all')
        _, nodes = graph(page)
        self.assertNotIn('faded', nodes['A'].get('class'))
        self.assertIn('Completed', nodes['A'].get('aria-label'))
        self.assertIn('Suspended', nodes['F'].get('aria-label'))
        self.assertIn('first', nodes['A'].get('class'))
        self.assertNotIn('first', nodes['B'].get('class'))
        self.assertIn('simulates the plan from the beginning', page)

    def test_completed_assignment_and_conflict_match_analyze_in_both_modes(self):
        save(self.installed, {'schema_version': 1, 'tasks': [
            task('A', description_file='full.md', shared_resources=['book & <notes>']),
            task('D', shared_resources=['book & <notes>'])]})
        report = self.base / 'analysis.json'
        for flags in ([], ['--all']):
            with self.subTest(flags=flags), redirect_stdout(io.StringIO()):
                self.assertEqual(main(['analyze', '--instance', str(self.root), '--json', str(report), *flags]), 0)
                data = json.loads(report.read_bytes())
                self.assertNotIn('details', data)
                page = self.page(*flags)
                self.assertIn(escape(self.full), panel(page, 'A'))
                svg, nodes = graph(page)
                self.assertEqual([tid for tid, n in nodes.items() if 'first' in n.get('class')],
                                 data['first_start']['limited'])
                self.assertEqual(len(svg.findall('g[@class="conflict"]')), len(data['conflicts']))
                if flags:
                    self.assertIn('both use book &amp; &lt;notes&gt;', panel(page, 'D'))
                else:
                    self.assertNotIn('both use', page)

    def test_explicit_and_legacy_plan_all_done_and_unavailable_settings(self):
        (self.root / 'project.json').unlink()
        save(self.states / 'OLD.json', {'status': 'DONE'})
        page = self.page('--plan', str(self.initial))
        self.assertEqual(set(graph(page)[1]), {'OLD'})
        self.assertIn('Tasks remaining</dt><dd>0', page)
        self.assertIn('No usable project.json', page)
        self.installed.unlink()
        self.assertEqual(self.page(), page)
        save(self.states / 'OLD.json', {'id': 'OTHER', 'status': 'DONE'})
        page = self.page()
        self.assertIn('Cannot verify OLD.json', page)
        self.assertIn('first', graph(page)[1]['OLD'].get('class'))

    def test_repeatable_output_and_no_other_writes(self):
        def snapshot():
            return {p: p.read_bytes() if p.is_file() else None for p in self.base.rglob('*')
                    if p not in (self.out, self.out.parent)}
        before = snapshot()
        self.invoke()
        first = self.out.read_bytes()
        self.invoke()
        self.assertEqual(self.out.read_bytes(), first)
        self.assertEqual(snapshot(), before)

    def test_rejects_protected_destinations_and_external_description(self):
        proposal = self.base / 'draft.json'
        save(proposal, {'schema_version': 1, 'tasks': [task('X', description_file='../external.md')]})
        original = proposal.read_bytes()
        (self.base / 'external.md').write_text('outside content', encoding='utf-8')
        for out in (proposal, self.repo / 'new' / 'map.html', self.root / 'new' / 'map.html'):
            self.assertIn('not saved', self.invoke('--plan', str(proposal), out=out, expected=1))
        self.assertEqual(proposal.read_bytes(), original)
        self.assertFalse((self.root / 'new').exists())
        self.assertFalse((self.repo / 'new').exists())
        page = self.page('--plan', str(proposal))
        self.assertNotIn('outside content', page)
        self.assertIn('Instructions for X', page)

    def test_detects_repository_without_project_settings_and_redirected_output(self):
        (self.root / 'project.json').unlink()
        (self.repo / '.git').mkdir()
        (self.repo / '.git' / 'HEAD').touch()
        self.invoke(out=self.repo / 'reports' / 'map.html', expected=1)
        self.assertFalse((self.repo / 'reports').exists())
        try:
            self.out.parent.symlink_to(self.root, target_is_directory=True)
        except OSError:
            # Some Windows accounts cannot create links.
            return
        self.invoke(expected=1)
        self.assertFalse((self.root / 'map.html').exists())

    def test_failed_replace_and_invalid_plan_keep_existing_output(self):
        self.out.parent.mkdir()
        self.out.write_bytes(b'old map')
        with patch('orchestrator.planner.__main__.os.replace', side_effect=PermissionError) as replace:
            self.invoke(expected=1)
        replace.assert_called_once()
        self.assertEqual(list(self.out.parent.iterdir()), [self.out])
        self.assertEqual(self.out.read_bytes(), b'old map')
        save(self.installed, {'schema_version': 1, 'tasks': [task('A', depends_on=['A'])]})
        self.invoke(expected=1)
        self.installed.write_bytes(b'{')
        self.invoke(expected=1)
        self.assertEqual(self.out.read_bytes(), b'old map')
