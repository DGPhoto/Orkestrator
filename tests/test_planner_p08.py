"""Whole-plan estimates and reviewer inputs from disposable project copies."""
import io
import json
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from orchestrator.planner import context
from orchestrator.planner.__main__ import main


def save(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value), encoding='utf-8')


def task(tid, path, *deps, description=None, **extra):
    return dict(id=tid, title=tid, objective='Deliver changes', description=description or 'Edit ' + path,
                stream='work', priority='normal', repository='app', integration_branch='dev',
                allowed_paths=[path], depends_on=list(deps), acceptance_criteria=['Checks pass'], **extra)


class Planner(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name).resolve()
        self.root = self.base / 'instance'
        self.home = self.base / 'home'
        self.out = self.base / 'result'
        self.source = self.root / 'plan.json'
        self.integration = self.root / 'worktrees/_integration/app__dev'
        self.config = dict(
            project={'id': 'example'},
            repositories={'app': {'url': 'https://example.invalid/repo', 'integration_branches': {'dev': {}}}},
            workers={'development': 3}, roles={'author': 'writer', 'reviewer': 'reader'},
            agents={'writer': {'command': ['fake'], 'max_sessions': 2}, 'reader': {'command': ['fake']}},
            validation={'steps': [{'name': 'check', 'command': ['fake']}]})
        self.parent = task('A', 'src/*', 'P', description='Search in src/a.py. Export in src/b.py.')
        self.plan = dict(schema_version=1, tasks=[task('P', 'prior.md'), self.parent, task('B', 'src/*', 'P')])
        save(self.root / 'state/tasks/P.json', {'status': 'DEVELOPING'})
        self.review = patch('orchestrator.planner.reviewer.propose')
        for guard in (patch.object(Path, 'home', return_value=self.home),
                      patch('subprocess.Popen', side_effect=AssertionError('unexpected process')), self.review):
            mock = guard.start()
            self.addCleanup(guard.stop)
        self.reviewer = mock
        self.parts = [dict(title=name, description='Implement ' + name, allowed_paths=['src/' + name + '.py'],
                           depends_on=[], acceptance_criteria=['Checks pass']) for name in ('a', 'b')]

    def run_cli(self, command, *args, expected=0):
        save(self.root / 'project.json', self.config)
        save(self.source, self.plan)
        log = io.StringIO()
        with redirect_stdout(log), redirect_stderr(log):
            code = main([command, '--instance', str(self.root), *map(str, args)])
        self.assertEqual(code, expected, log.getvalue())
        return log.getvalue()

    def analyze(self, *args):
        self.run_cli('analyze', '--json', self.out, *args)
        return json.loads(self.out.read_bytes())

    def test_waiting_split_improves_average_despite_extra_conflict(self):
        for assist in (False, True):
            with self.subTest(assist=assist):
                if assist:
                    self.parent['description'] = 'Find and export labels.'
                    self.reviewer.return_value = {'parts': self.parts}
                out = self.base / str(assist)
                log = self.run_cli('split', '--task', 'A', '--out', out, *(['--assist'] if assist else []))
                self.assertEqual(log.count('With available slots (1) P'), 2)
                before, after = log.split('\nAfter\n')
                self.assertIn('Average parallelism  1.00', before)
                self.assertIn('Average parallelism  1.33', after)
                self.assertIn('Maximum parallelism  2', after)
                self.assertIn('Conflicting pairs  2', after)
                self.assertIn('Narrow the allowed paths of B (src/*)', after)
                report = self.analyze('--plan', out / 'plan.json')
                schedule = report['simulation']
                self.assertEqual(schedule['steps'], 3)
                self.assertEqual(schedule['critical_path'], ['P', 'A1', 'B'])
                self.assertEqual(schedule['average_parallelism'], 4 / 3)
                self.assertEqual(schedule['max_parallelism'], 2)
                self.assertEqual(schedule['schedule'], [['P'], ['A1', 'A2'], ['B']])
                original = self.out.read_bytes()
                self.analyze('--plan', out / 'plan.json')
                self.assertEqual(self.out.read_bytes(), original)

    def test_serial_split_rejected_with_and_without_assistance(self):
        self.plan['tasks'].pop()
        self.parent['shared_resources'] = ['index']
        for assist in (False, True):
            if assist:
                del self.parent['shared_resources']
                self.parent['description'] = 'Find and export labels.'
                self.parts[1]['depends_on'] = ['A1']
                self.reviewer.return_value = {'parts': self.parts}
            log = self.run_cli('split', '--task', 'A', '--out', self.out, *(['--assist'] if assist else []))
            self.assertIn('No improvement', log)
            self.assertIn('Critical path  P -> A1 -> A2', log)
            self.assertFalse((self.out / 'plan.json').exists())

    def test_narrower_scopes_release_a_dependency_chain_earlier(self):
        self.config['agents']['writer']['max_sessions'] = 3
        self.plan['tasks'][-1] = task('B', 'src/other.py', 'P')
        self.plan['tasks'].append(task('C', 'guide.md', 'B'))
        out = self.base / 'split'
        log = self.run_cli('split', '--task', 'A', '--out', out)
        before, after = log.split('\nAfter\n')
        self.assertIn('Steps  4', before)
        self.assertIn('Steps  3', after)
        self.assertIn('fewer steps', after)
        result = self.analyze('--plan', out / 'plan.json')['simulation']
        self.assertEqual(result['schedule'], [['P'], ['A1', 'A2', 'B'], ['C']])
        self.assertEqual(result['critical_path'], ['P', 'B', 'C'])

    def test_work_starting_during_review_invalidates_comparison(self):
        self.parent['description'] = 'Find and export labels.'
        self.plan['tasks'].append(task('Z', 'extra.md'))

        def start(*args, **kwargs):
            save(self.root / 'state/tasks/Z.json', {'status': 'REVIEWING'})
            return {'parts': self.parts}

        self.reviewer.side_effect = start
        log = self.run_cli('split', '--assist', '--task', 'A', '--out', self.out, expected=1)
        self.assertIn('Work in progress changed', log)
        self.assertFalse((self.out / 'plan.json').exists())

    def test_completion_during_child_tool_review_invalidates_local_split(self):
        manual = self.base / 'catalog.json'
        save(manual, [{'type': 'skill', 'name': 'guide'}])

        def finish(config, data, out, **kwargs):
            self.assertTrue(kwargs['tools'])
            save(self.root / 'state/tasks/P.json', {'status': 'DONE'})
            return {'tasks': [{'id': row['id'], 'tools_to_consider': []} for row in data['tasks']]}

        self.reviewer.side_effect = finish
        log = self.run_cli('split', '--assist', '--catalog', manual, '--task', 'A', '--out', self.out, expected=1)
        self.assertIn('Completed tasks changed', log)
        self.assertFalse((self.out / 'plan.json').exists())

    def test_capacity_running_first_and_older_saved_state(self):
        self.plan['tasks'] = [task('A', 'a'), task('P', 'p'), task('B', 'b'), task('C', 'c', 'B')]
        self.assertEqual(self.analyze()['simulation']['schedule'], [['P', 'A'], ['B'], ['C']])
        self.assertEqual(self.analyze('--all')['simulation']['schedule'], [['A', 'B'], ['C', 'P']])
        self.config['workers']['development'] = 1
        self.assertEqual(self.analyze()['simulation']['schedule'], [['P'], ['A'], ['B'], ['C']])
        for item in self.plan['tasks']:
            save(self.root / 'state/tasks' / (item['id'] + '.json'), {'integrated_sha': 'merged'})
        result = self.analyze()['simulation']
        self.assertEqual((result['steps'], result['average_parallelism'], result['max_parallelism']), (0, 0, 0))
        self.assertEqual(result['critical_path'], [])

    def test_existing_started_marker_reserves_scope_before_new_work(self):
        save(self.root / 'state/tasks/P.json', {'started': True})
        self.plan['tasks'] = [task('A', 'src/*'), task('P', 'src/part.py'), task('C', 'doc')]
        report = self.analyze()
        self.assertEqual(report['in_progress'], ['P'])
        self.assertEqual(report['simulation']['schedule'], [['P', 'C'], ['A']])
        self.assertEqual(report['simulation']['critical_path'], ['P', 'A'])

    def test_missing_copy_and_one_tool_are_visible_in_report(self):
        skill = self.home / '.codex/skills/guide/SKILL.md'
        skill.parent.mkdir(parents=True)
        skill.write_bytes(b'---\nname: guide\n---')
        self.reviewer.return_value = {'tasks': [{'id': 'A', 'tools_to_consider': []}]}
        log = self.run_cli('tools', '--task', 'A', '--out', self.out)
        result = json.loads(self.out.read_bytes())
        self.assertEqual(result['catalog']['count'], 1)
        self.assertEqual(result['catalog']['folders'], ['~/.codex/skills'])
        for message in ('No local project copy', 'almost empty', '~/.codex/skills'):
            self.assertIn(message, log)
            self.assertIn(message, str(result))
        self.assertNotIn(str(self.home), log)

    def test_multiple_tool_sources_are_sorted_and_duplicate_entries_count_once(self):
        for path, name in [(self.home / '.codex/skills/first/SKILL.md', 'guide'),
                           (self.home / '.claude/commands/second.md', 'guide'),
                           (self.integration / '.claude/agents/extra.md', 'check')]:
            path.parent.mkdir(parents=True)
            path.write_text(f'---\nname: {name}\n---', encoding='utf-8')
        self.reviewer.return_value = {'tasks': [{'id': t['id'], 'tools_to_consider': []}
                                                for t in self.plan['tasks']]}
        result = self.analyze('--tools')
        self.assertEqual(result['catalog']['count'], 2)
        self.assertEqual(result['catalog']['folders'],
                         ['project/.claude/agents', '~/.claude/commands', '~/.codex/skills'])
        self.assertNotIn('almost empty', str(result))
        self.assertEqual(self.analyze('--tools'), result)

    def test_no_project_files_reported_for_draft_and_assisted_split(self):
        request = self.base / 'request.txt'
        request.write_text('Create src/a.py.', encoding='utf-8')
        (self.base / 'draft').mkdir()
        self.reviewer.return_value = dict(schema_version=1, tasks=[task('D', 'src/a.py')])
        log = self.run_cli('draft', '--request', request, '--out', self.base / 'draft')
        self.assertIn('No local project copy', log)
        self.parent['description'] = 'Find and export labels.'
        self.reviewer.return_value = {'parts': self.parts}
        log = self.run_cli('split', '--assist', '--task', 'A', '--out', self.out)
        self.assertIn('No local project copy', log)
        self.assertIn('almost empty', log)
        self.assertEqual(self.reviewer.call_count, 2)

    def git_reads(self, blobs, *, excluded=(), links=(), sizes=None):
        """List every entry, but permit reads only of the expected regular files."""
        sizes = sizes or {}

        def read(cmd, **kwargs):
            self.assertEqual(kwargs['cwd'], self.integration)
            self.assertEqual(kwargs['env']['GIT_ALLOW_PROTOCOL'], '')
            self.assertEqual(kwargs['env']['GIT_NO_LAZY_FETCH'], '1')
            if 'ls-tree' in cmd:
                self.assertIn('refs/heads/dev', cmd)
                records = []
                for name in [*blobs, *excluded, *links]:
                    mode = '120000' if name in links else '100644'
                    size = sizes.get(name, len(blobs.get(name, b'')))
                    prefix = '' if '--name-only' in cmd else f'{mode} blob {"a" * 40} {size}\t'
                    records.append(prefix + name)
                raw = ('\0'.join(records) + '\0').encode()
            elif 'log' in cmd:
                raw = b''
            else:
                self.assertIn('show', cmd)
                self.assertIn('--no-textconv', cmd)
                self.assertTrue(cmd[-2].startswith('refs/heads/dev:'))
                name = cmd[-2].split(':', 1)[1]
                self.assertIn(name, blobs)
                raw = blobs[name]
            return subprocess.CompletedProcess(cmd, 0, raw)

        return patch('subprocess.run', side_effect=read)

    def test_integration_branch_used_instead_of_unrelated_checkout(self):
        (self.integration / '.git').mkdir(parents=True)
        (self.integration / 'README.md').write_bytes(b'Wrong version')
        self.config['agents']['writer']['command'] += ['--mcp-config', 'src/settings.json']
        self.parent['description'] = 'Read src/settings.json and src/a.py.'
        self.reviewer.return_value = {'tasks': [{'id': 'A', 'tools_to_consider': []}]}
        blobs = {'README.md': b'Branch version', 'src/a.py': b'File contents'}

        with self.git_reads(blobs, excluded=['src/settings.json']):
            self.run_cli('tools', '--task', 'A', '--out', self.out)
        data = self.reviewer.call_args.args[1]
        self.assertEqual(data['readme'], {'app/dev': 'Branch version'})
        self.assertEqual(data['tasks'][0]['excerpts'], {'src/a.py': 'File contents'})

    def test_branch_readme_and_citations_reach_all_reviews_even_without_tools(self):
        self.parent['description'] = 'Find and export labels using src/a.py. See src/ignored.py and src/token.py.'
        self.integration.mkdir(parents=True)
        (self.integration / 'HEAD').touch()
        (self.integration / 'objects').mkdir()
        blobs = {'README.md': b'Project purpose', 'src/a.py': b'Implementation',
                 'src/.gitignore': b'ignored.py\n'}
        self.parent['description'] += ' Check src/link.py.'
        request = self.base / 'request.txt'
        request.write_text(self.parent['description'], encoding='utf-8')

        with self.git_reads(blobs, excluded=['src/ignored.py', 'src/token.py'], links=['src/link.py']):
            for command in ('tools', 'draft', 'split'):
                with self.subTest(command=command):
                    if command == 'draft':
                        self.reviewer.return_value = dict(schema_version=1, tasks=[task('D', 'src/a.py')])
                        (self.base / command).mkdir()
                        args = ['--request', request]
                    elif command == 'split':
                        self.reviewer.return_value = {'parts': self.parts}
                        args = ['--task', 'A', '--assist']
                    else:
                        self.reviewer.return_value = {'tasks': [{'id': 'A', 'tools_to_consider': []}]}
                        args = ['--task', 'A']
                    log = self.run_cli(command, '--out', self.base / command, *args)
                    data = self.reviewer.call_args.args[1]
                    self.assertLessEqual(context._size(data), context.INPUT_BYTES)
                    self.assertEqual(data['readme'], {'app/dev': 'Project purpose'})
                    entry = data['repositories'][0] if command == 'draft' else (
                        data['tasks'][0] if command == 'tools' else data)
                    self.assertEqual(entry['excerpts'], {'src/a.py': 'Implementation'})
                    self.assertNotIn('No local project copy', log)
                    self.assertIn('Catalog  0 tools', log)

    def test_directory_only_on_integration_branch_cannot_be_a_part_file(self):
        (self.integration / '.git').mkdir(parents=True)
        self.parent['description'] = 'Find and export labels.'
        self.parts[0]['allowed_paths'] = ['src/labels']
        self.reviewer.return_value = {'parts': self.parts}

        with self.git_reads({}, excluded=['src/labels/a.py']):
            log = self.run_cli('split', '--assist', '--task', 'A', '--out', self.out, expected=1)
        self.assertIn('individual files', log)
        self.assertFalse((self.out / 'plan.json').exists())

    def test_oversized_blob_and_unreadable_ignore_rules_exclude_excerpts(self):
        (self.integration / '.git').mkdir(parents=True)
        self.parent['description'] = 'See src/large.py and lib/other.py.'
        self.reviewer.return_value = {'tasks': [{'id': 'A', 'tools_to_consider': []}]}
        with self.git_reads({'README.md': b'Project'}, excluded=['src/large.py', 'lib/other.py'],
                            links=['lib/.gitignore'], sizes={'src/large.py': 8 * 1024 * 1024 + 1}):
            self.run_cli('tools', '--task', 'A', '--out', self.out)
        data = self.reviewer.call_args.args[1]
        self.assertEqual(data['readme'], {'app/dev': 'Project'})
        self.assertEqual(data['tasks'][0]['excerpts'], {})
