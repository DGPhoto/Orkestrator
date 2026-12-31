"""M12: all the projects on one local page, only to look at."""
import json
import os
import re
import shutil
import unittest
from html.parser import HTMLParser
from unittest.mock import patch

import test_v14_projects as v14  # noqa: I001  (sets up the test environment first)
from orchestrator.core import projects as core
from orchestrator.ui import commands, progress, projects
from orchestrator.ui import projects_dashboard as dashboard

EVIL = '<script>alert(1)</script><img src="http://evil.example/x" onerror=\'x()\'>&"'
TAGS = {'html', 'head', 'meta', 'title', 'style', 'body', 'h1', 'p', 'table', 'thead', 'tbody', 'tr', 'th', 'td',
        'div', 'span', 'b', 'ul', 'li'}
ATTRIBUTES = {'lang', 'charset', 'http-equiv', 'content', 'name', 'class', 'scope', 'style', 'aria-hidden'}


class Page(HTMLParser):
    """Tags and attributes of the page, and the text of each cell."""

    def __init__(self, text):
        super().__init__()
        self.tags, self.attributes, self.rows, self.cell = set(), set(), [], False
        self.feed(text)
        self.rows = [row for row in self.rows if row]

    def handle_starttag(self, tag, attrs):
        self.tags.add(tag)
        self.attributes |= {name for name, _ in attrs}
        if tag == 'tr':
            self.rows.append([])
        elif tag == 'td':
            self.rows[-1].append('')
            self.cell = True
        elif self.cell:
            self.rows[-1][-1] += ' '

    def handle_endtag(self, tag):
        self.cell = self.cell and tag != 'td'

    def handle_data(self, data):
        if self.cell:
            self.rows[-1][-1] += data


class Case(v14.Case):
    def page(self, **over):
        path = dashboard.save(self.system(**over))
        text = path.read_text(encoding='utf-8')
        return text, {row[0].split()[0]: row for row in Page(text).rows}

    def entries(self, **over):
        return {p['name']: p for p in dashboard.collect(self.system(**over))['projects']}

    def plan(self, folder, done, total):
        self.state(folder, 'plan/current.json', {'tasks': [
            {'id': f'T{n}', 'title': f'Task {n}', 'status': 'approved'} for n in range(1, total + 1)]})
        for n in range(1, done + 1):
            self.state(folder, f'tasks/T{n}.json', {'status': 'DONE'})

    def works(self, folder, *jobs, age=0):
        self.run_engine(folder)
        self.state(folder, 'service.json', {'status': 'RUNNING', 'pid': 7})
        self.state(folder, 'heartbeat.json', {'epoch': self.clock.t - age, 'pid': 7, 'status': 'RUNNING',
                                              'jobs': list(jobs)})

    def name(self, folder, text):
        data = json.loads((folder / 'project.json').read_text(encoding='utf-8'))
        data['project'] = {**data.get('project', {}), 'name': text}
        (folder / 'project.json').write_text(json.dumps(data), encoding='utf-8')


class Fields(Case):
    def setUp(self):
        super().setUp()
        self.register(self.alpha, self.beta)
        for folder in (self.alpha, self.beta):
            self.name(folder, folder.name)

    def test_every_field_of_several_projects(self):
        self.plan(self.alpha, 1, 4)
        self.state(self.alpha, 'tasks/T2.json', {'status': 'DEVELOPING', 'started': True, 'job': {'step': 'develop'}})
        self.works(self.alpha, 'T2', 'T3', age=120)
        self.questions(self.alpha, 2)
        self.plan(self.beta, 2, 2)
        _, rows = self.page(pid_alive=lambda pid: pid == 7)
        _, state, workers, percent, questions, when = rows['alpha']
        self.assertIn('Running', state)
        self.assertIn('2 working', workers)
        self.assertIn('T2: writing code', workers)
        self.assertIn('T3', workers)
        self.assertIn('25%', percent)
        self.assertIn('1 of 4 tasks done', percent)
        self.assertRegex(questions, r'^\s*2\b')
        self.assertIn('Q-001: Go?', questions)
        self.assertRegex(when, r'2027-01-\d\d \d\d:\d\d \+00:00')
        self.assertIn('2 min before this page', when)
        _, state, workers, percent, questions, when = rows['beta']
        self.assertIn('Stopped', state)
        self.assertIn('none working', workers)
        self.assertIn('100%', percent)
        self.assertRegex(questions, r'^\s*0\s*$')
        self.assertIn('not known', when)

    def test_workers_are_counted_while_their_processes_are_registered(self):
        self.works(self.alpha, 'T1')
        self.state(self.alpha, 'processes/a.json', {'pid': 9})
        self.assertEqual(self.entries(pid_alive=lambda pid: True)['alpha']['workers']['count'], 1)

    def test_an_old_sign_of_activity_does_not_say_how_many_work(self):
        self.works(self.alpha, 'T1', age=3600)
        workers = self.entries(pid_alive=lambda pid: True)['alpha']['workers']
        self.assertEqual((workers['count'], workers['text']), (None, 'not known'))

    def test_the_name_for_commands_is_shown_with_the_name_of_the_project(self):
        self.name(self.alpha, 'First app')
        text, _ = self.page()
        self.assertIn('<b>First app</b>', text)
        self.assertIn('name for commands: alpha', text)

    def test_a_project_without_tasks_is_not_at_zero(self):
        self.assertEqual(self.entries()['alpha']['progress'], {'percent': None, 'text': 'no tasks yet'})


class Damage(Case):
    def setUp(self):
        super().setUp()
        self.gamma, self.delta = self.make('gamma'), self.make('delta')
        self.register(self.alpha, self.beta, self.gamma, self.delta)
        for folder in (self.alpha, self.beta, self.gamma, self.delta):
            self.name(folder, folder.name)
            self.plan(folder, 1, 2)

    def test_missing_and_damaged_projects_are_listed_with_the_others(self):
        shutil.rmtree(self.beta)
        (self.gamma / 'project.json').write_text('{"broken', encoding='utf-8')
        (self.delta / 'project.json').unlink()
        _, rows = self.page()
        self.assertEqual(set(rows), {'alpha', 'beta', 'gamma', 'delta'})
        self.assertIn('50%', rows['alpha'][3])
        for name, why in (('beta', 'folder was not found'), ('gamma', 'could not be read'), ('delta', 'were not found')):
            self.assertIn('Unavailable', rows[name][1])
            self.assertIn(why, rows[name][1])
            for cell in rows[name][2:]:
                self.assertEqual(cell.strip(), 'not known')

    def test_an_unexpected_error_in_one_project_does_not_prevent_the_page(self):
        real = progress.collect

        def fails(ctx, folders, *args, **options):
            if folders[0].name == 'beta':
                raise RuntimeError('unexpected')
            return real(ctx, folders, *args, **options)
        with patch.object(progress, 'collect', fails):
            found = self.entries()
        self.assertEqual([n for n, p in found.items() if not p['available']], ['beta'])
        self.assertEqual(found['gamma']['progress']['percent'], 50)

    def test_what_cannot_be_read_is_not_known_and_never_zero(self):
        (self.alpha / 'state' / 'plan' / 'current.json').write_text('[', encoding='utf-8')
        (self.beta / 'questions').mkdir()
        (self.beta / 'questions' / 'questions.json').write_text('[', encoding='utf-8')
        (self.gamma / 'state' / 'tasks' / 'T1.json').write_text('{}', encoding='utf-8')
        found = self.entries()
        self.assertIsNone(found['alpha']['progress']['percent'])
        self.assertIsNone(found['beta']['questions']['count'])
        self.assertIsNone(found['gamma']['progress']['percent'])
        for name in ('alpha', 'beta', 'gamma'):
            self.assertTrue(found[name]['available'])
            self.assertTrue(any('could not be read' in note for note in found[name]['notes']), name)

    def test_damaged_settings_do_not_hide_an_engine_that_runs(self):
        self.works(self.alpha, 'T2')
        (self.alpha / 'project.json').write_text('[]', encoding='utf-8')
        found = self.entries(pid_alive=lambda pid: True)['alpha']
        self.assertEqual((found['state'], found['workers']['count']), ('Running', 1))
        self.assertTrue(found['notes'])

    def test_a_list_of_a_newer_version_is_an_error_and_not_an_empty_page(self):
        path = projects.registry_file(self.system())
        path.write_text('{"version": 99, "projects": {}}', encoding='utf-8')
        with self.assertRaisesRegex(commands.Stop, 'newer version'):
            dashboard.save(self.system())
        self.assertFalse(dashboard.page_file(self.system()).exists())


class Safety(Case):
    def test_project_text_cannot_insert_html(self):
        self.register(self.alpha, self.beta)
        self.name(self.alpha, EVIL)
        self.state(self.alpha, 'plan/current.json', {'tasks': [{'id': EVIL, 'title': EVIL, 'status': 'approved'}]})
        self.works(self.alpha, EVIL)
        (self.alpha / 'questions').mkdir()
        (self.alpha / 'questions' / 'questions.json').write_text(json.dumps({'items': [
            {'id': EVIL, 'task': EVIL, 'status': 'open', 'problem': EVIL}]}), encoding='utf-8')
        text, _ = self.page(pid_alive=lambda pid: True)
        self.assertGreaterEqual(text.count('&lt;script&gt;'), 4)     # name, worker, question, its task
        page = Page(text)
        self.assertLessEqual(page.tags, TAGS)
        self.assertLessEqual(page.attributes, ATTRIBUTES)
        self.assertEqual(len(page.rows), 2)

    def test_every_text_of_the_model_is_escaped(self):
        self.register(self.alpha)
        model = dashboard.collect(self.system())
        entry = model['projects'][0]
        for key in ('name', 'title', 'folder', 'state', 'reason', 'level', 'data_time', 'data_age'):
            entry[key] = EVIL
        entry['notes'] = [EVIL]
        entry['workers'] = {'count': 1, 'text': EVIL, 'tasks': [{'id': EVIL, 'phase': EVIL}]}
        entry['questions'] = {'count': 1, 'items': [{'id': EVIL, 'task': EVIL, 'question': EVIL}]}
        model['generated'] = EVIL
        for percent in (None, 5):
            entry['progress'] = {'percent': percent, 'text': EVIL}
            page = Page(dashboard.render(model))
            self.assertLessEqual(page.tags, TAGS)
            self.assertLessEqual(page.attributes, ATTRIBUTES)

    def test_no_external_resource_and_no_control(self):
        self.register(self.alpha)
        text, _ = self.page()
        page = Page(text)
        self.assertLessEqual(page.tags, TAGS)                       # no a, link, script, img, form, button, input
        self.assertLessEqual(page.attributes, ATTRIBUTES)           # no href, src, action, on...
        self.assertIsNone(re.search(r'https?:|url\(|@import|http-equiv="refresh"', text, re.I))
        self.assertIn("default-src 'none'", text)

    def test_secrets_and_the_home_folder_are_hidden(self):
        folder = self.make('omega', self.home)
        self.register(folder)
        (folder / 'questions').mkdir()
        (folder / 'questions' / 'questions.json').write_text(json.dumps({'items': [
            {'id': 'Q-1', 'status': 'open', 'problem': 'Use password=hunter2secret?'}]}), encoding='utf-8')
        text, _ = self.page()
        self.assertIn('Q-1', text)
        self.assertNotIn('hunter2secret', text)
        self.assertNotIn(str(self.home), text)


class TheFile(Case):
    def files(self, folder):
        return {str(p.relative_to(folder)): (p.read_bytes() if p.is_file() else None) for p in folder.rglob('*')}

    def test_it_is_in_the_data_folder_and_nothing_changes_in_a_project(self):
        self.register(self.alpha, self.beta)
        self.plan(self.alpha, 1, 2)
        folders = (self.alpha, self.beta, self.root / 'files')
        before = [self.files(f) for f in folders]
        path = dashboard.save(self.system())
        self.assertEqual(path.parent, projects.registry_file(self.system()).parent)
        self.assertEqual([self.files(f) for f in folders], before)

    def test_no_projects(self):
        text, rows = self.page()
        self.assertIn('There are no projects yet.', text)
        self.assertEqual(rows, {})

    def test_a_failed_write_keeps_the_earlier_page_and_leaves_nothing_behind(self):
        self.register(self.alpha)
        path = dashboard.save(self.system())
        path.write_text('earlier', encoding='utf-8')
        names = sorted(os.listdir(path.parent))
        with patch.object(core, '_replace', side_effect=PermissionError(13, 'in use')):
            with self.assertRaisesRegex(commands.Stop, 'could not be saved'):
                dashboard.save(self.system())
        self.assertEqual(path.read_text(encoding='utf-8'), 'earlier')
        self.assertEqual(sorted(os.listdir(path.parent)), names)
        dashboard.save(self.system())
        self.assertIn('<h1>Projects</h1>', path.read_text(encoding='utf-8'))


if __name__ == '__main__':
    unittest.main()
