"""P07. Simulated user and project metadata, plans and read-only review."""
import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

from orchestrator.adapters.base import AgentResult, OK, TIMEOUT
from orchestrator.core.util import sha256_bytes
from orchestrator.planner import catalog, context
from orchestrator.planner.__main__ import main


def write(path, value):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value if isinstance(value, str) else json.dumps(value), encoding='utf-8')


def task(tid, text):
    return dict(id=tid, title=text, description=text, objective=text, stream='work', priority='normal',
                repository='app', integration_branch='dev', allowed_paths=[tid + '.py'],
                acceptance_criteria=['Check ' + tid])


def pick(name, kind='skill', reason='Check the result.'):
    return dict(name=name, type=kind, reason=reason)


class ToolReview(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        base = Path(tmp.name).resolve()
        self.home, self.repo, self.root = base / 'home', base / 'repo', base / 'instance'
        self.file = base / 'results' / 'tools.json'
        self.manual = base / 'manual.json'
        self.settings = self.root / 'project.json'
        self.config = {
            'project': {'id': 'example'},
            'repositories': {'app': {'url': str(self.repo), 'integration_branches': {'dev': {}}}},
            'workers': {'development': 2},
            'roles': {'coder': 'writer', 'reviewer': 'reader'},
            'agents': {'writer': {'command': ['fake'], 'max_sessions': 2,
                                  'commands': {'code': ['fake', '--strict-mcp-config', '--mcp-config', 'empty.json']}},
                       'reader': {'adapter': 'codex', 'command': ['fake', '--mcp-config=other.json'],
                                  'commands': {'review': ['codex', 'exec', '--sandbox', 'read-only', '-']}}},
            'validation': {'steps': [{'name': 'check', 'command': ['fake']}]}}
        write(self.settings, self.config)
        self.plan = dict(schema_version=1, title='Study and publish', priorities=['normal'],
                         tasks=[task('G', 'Compare genomes'), task('W', 'Write a manual'),
                                task('P', 'Develop a plugin'), task('D', 'Analyze the data in Python'),
                                task('OLD', 'Already delivered')])
        self.plan['tasks'][0]['description_file'] = 'instructions.md'
        write(self.root / 'instructions.md', 'Compare the assemblies. Use skill: missing-skill and MCP `lost`.')
        write(self.root / 'state/tasks/OLD.json', {'status': 'DONE'})
        self.current = self.root / 'state/plan/current.json'
        write(self.current, self.plan)
        write(self.repo / 'README.md', 'Comparative genomics and scientific data.')
        write(self.repo / '.claude/skills/domain/SKILL.md',
              '---\nname: genomics\ndescription: >-\n  Compare genomes\n  across samples.\nextra: PRIVATE\n---\nPRIVATE')
        write(self.home / '.claude/skills/guides/SKILL.md', '---\nname: writing\ndescription: Edit guides.\n---\nPRIVATE')
        write(self.home / '.claude/plugins/cache/store/dev/1/skills/plugins/SKILL.md',
              '---\nname: plugin-work\ndescription: Develop plugins.\n---\nPRIVATE')
        write(self.home / '.codex/skills/science/SKILL.md', '---\nname: science\ndescription: Analyze data.\n---')
        write(self.repo / '.claude/agents/code.md', '---\nname: python\ndescription: Review Python.\n---')
        write(self.home / '.claude/commands/check.md', '---\ndescription: Check changes.\n---\nPRIVATE')
        write(self.home / '.claude.json', {'mcpServers': {'reference': {'description': 'Find references.'}},
                                           'projects': {'elsewhere': {'mcpServers': {'PRIVATE': {}}}}})
        write(self.home / '.codex/config.toml', '[mcp_servers.data]\ndescription="Query data"\n'
              '[mcp_servers.data.env]\nVALUE="PRIVATE"\n')
        write(self.root / 'empty.json', {'mcpServers': {}})
        self.servers = {'mcpServers': {'library': {'description': 'Search the index.', 'env': {'TOKEN': 'PRIVATE'},
                                                  'url': 'https://user:PRIVATE@example.invalid',
                                                  'headers': {'Authorization': 'Bearer PRIVATE'}},
                                       'hidden': {'description': 'See https://user:PRIVATE@example.invalid'}}}
        write(self.repo / '.mcp.json', self.servers)
        write(self.root / 'other.json', {'mcpServers': {'extra': {'args': ['PRIVATE']}}})
        write(self.manual, [{'name': 'style', 'type': 'skill', 'installed': False, 'description': 'Review style.',
                             'source': 'Shared library'}])
        self.picks = {'G': [pick('genomics'), pick('invented'), pick('library', 'mcp', 'Find <evidence>.')],
                      'W': [pick('writing'), pick('style')], 'P': [pick('plugin-work')],
                      'D': [pick('science'), pick('python')]}
        self.prompts = []
        self.response = None
        for mock in (patch.object(Path, 'home', return_value=self.home),
                     patch('subprocess.Popen', side_effect=AssertionError('unexpected process'))):
            mock.start()
            self.addCleanup(mock.stop)
        factory = patch('orchestrator.adapters.make_adapter')
        self.adapter = factory.start()
        self.addCleanup(factory.stop)
        self.adapter.return_value.run.side_effect = self.review

    def review(self, mode, prompt, workdir, job):
        self.assertEqual(mode, 'review')
        self.assertEqual(list(workdir.iterdir()), [])
        self.assertNotIn('PRIVATE', prompt)
        self.assertNotIn('TOKEN', prompt)
        self.assertNotIn('Authorization', prompt)
        self.assertNotIn(str(self.home), prompt)
        payload = prompt.split('Input follows as JSON.\n')[1]
        self.assertLessEqual(len(payload.encode()), context.INPUT_BYTES)
        data = json.loads(payload)
        self.prompts.append(data)
        write(job / 'log', 'PRIVATE')
        if self.response == TIMEOUT:
            return AgentResult(TIMEOUT)
        response = self.response
        if response is None:
            response = {'tasks': [{'id': t['id'], 'tools_to_consider': self.picks.get(t['id'], [])}
                                  for t in data['tasks']]}
        digest = sha256_bytes(payload.encode())
        self.assertIn(digest, prompt)
        reply = response if isinstance(response, str) else json.dumps(response)
        return AgentResult(OK, structured=dict(sha=digest, verdict='DRAFT', report=reply))

    def cli(self, command, *args, expected=0):
        before = self.settings.read_bytes(), self.current.read_bytes()
        log = io.StringIO()
        with redirect_stdout(log), redirect_stderr(log):
            status = main([command, '--instance', str(self.root), *map(str, args)])
        self.assertEqual(status, expected, log.getvalue())
        self.assertEqual(before, (self.settings.read_bytes(), self.current.read_bytes()))
        self.assertNotIn('PRIVATE', log.getvalue())
        if self.file.exists():
            self.assertNotIn(b'PRIVATE', self.file.read_bytes())
        return log.getvalue()

    def test_domain_and_development_choices_come_from_review(self):
        text = self.cli('analyze', '--tools', '--catalog', self.manual, '--json', self.file)
        self.assertEqual(text.count('Tools to consider'), 4)
        self.assertIn('library (MCP, installed)', text)
        self.assertIn('style (skill, not installed)', text)
        self.assertIn('disabled for the author', text)
        self.assertIn('missing-skill', text)
        self.assertIn('lost', text)
        self.assertIn('invented', text)
        rows = json.loads(self.file.read_bytes())['tasks']
        self.assertEqual({row['id']: [item['name'] for item in row['tools_to_consider']] for row in rows},
                         {'G': ['genomics', 'library'], 'W': ['writing', 'style'], 'P': ['plugin-work'],
                          'D': ['science', 'python']})
        self.assertEqual(rows[1]['tools_to_consider'][1]['source'], 'Shared library')
        data, = self.prompts
        self.assertIn('Comparative genomics', str(data['readme']))
        self.assertEqual(data['plan']['title'], self.plan['title'])
        self.assertIn('Compare the assemblies', data['tasks'][0]['description'])
        self.assertNotIn('Already delivered', str(data))
        descriptions = {e['name']: e['description'] for e in data['catalog']}
        self.assertEqual(descriptions['genomics'], 'Compare genomes across samples.')
        self.assertEqual(descriptions['hidden'], '')
        self.assertEqual(descriptions['library'], 'Search the index.')
        self.assertEqual(descriptions['data'], 'Query data')
        self.assertTrue({'check', 'reference', 'extra'} <= descriptions.keys())
        args = self.adapter.call_args.args[1]['commands']['review']
        self.assertEqual(args[args.index('--sandbox') + 1], 'read-only')
        self.assertIn('--ignore-user-config', args)

    def test_filtered_explicit_plan_caps_and_deduplicates(self):
        source = self.root / 'alternate.json'
        write(source, dict(self.plan, title='Alternate'))
        self.picks['D'] = [pick('python')] * 3 + [pick('science'), pick('writing'), pick('plugin-work'),
                          pick('check'), pick('genomics'), pick('extra', 'mcp'), pick('data', 'mcp'),
                          pick('reference', 'mcp')]
        with patch.object(catalog, 'tomllib', None):
            self.cli('tools', '--plan', source, '--task', 'D', '--out', self.file)
        data, = self.prompts
        self.assertEqual(data['plan']['title'], 'Alternate')
        self.assertEqual([t['id'] for t in data['tasks']], ['D'])
        row, = json.loads(self.file.read_bytes())['tasks']
        self.assertEqual(len(row['tools_to_consider']), 8)
        self.assertEqual(row['tools_to_consider'][-1]['name'], 'data')
        self.cli('tools', '--task', 'OLD', '--out', self.file, expected=1)
        self.assertEqual(len(self.prompts), 1)

    def test_only_explicit_tool_references_warn_about_missing_names(self):
        prose = ('Create a skill for reports. Read MCP server credentials. Use `$HOME` and $API_KEY. '
                 'Sviluppare una skill dei plugin. Controllare i server MCP del progetto. '
                 'Use skill: writing and MCP "library".')
        write(self.root / 'instructions.md', prose)
        text = self.cli('analyze', '--tools', '--json', self.file)
        self.assertNotIn('missing from the catalog', text)
        self.assertNotIn('missing from the catalog', self.file.read_text(encoding='utf-8'))
        self.cli('map', '--tools', '--out', self.file)
        self.assertNotIn('missing from the catalog', self.file.read_text(encoding='utf-8'))

        write(self.root / 'instructions.md', prose + " Use skill: missing-skill, skill 'guide', $check-docs, "
              'MCP `lost`, MCP server: papers, server MCP "atlas" and mcp__refs__find.')
        self.cli('tools', '--task', 'G', '--out', self.file)
        row, = json.loads(self.file.read_bytes())['tasks']
        self.assertEqual([w for w in row['warnings'] if 'missing from the catalog' in w],
                         [f'The assignment mentions {entry}, which is missing from the catalog.'
                          for entry in ('skill missing-skill', 'skill guide', 'skill check-docs',
                                        'mcp lost', 'mcp papers', 'mcp atlas', 'mcp refs')])

    def test_map_escapes_reason_and_shows_availability(self):
        self.cli('map', '--tools', '--catalog', self.manual, '--out', self.file)
        html = self.file.read_text(encoding='utf-8')
        self.assertEqual(html.count('<h3>Tools to consider</h3>'), 4)
        self.assertIn('library (MCP, installed)', html)
        self.assertIn('Find &lt;evidence&gt;', html)
        self.assertIn('style (skill, not installed)', html)
        self.assertIn('disabled for the author', html)
        self.assertIn('Suggestion discarded', html)

    def test_failure_leaves_previous_files_and_no_scratch_data(self):
        write(self.file, 'old')
        for command, args in [('tools', ['--out']), ('analyze', ['--tools', '--json']), ('map', ['--tools', '--out'])]:
            for self.response in (TIMEOUT, '{', {'tasks': []}, {'tasks': [{'id': 'G', 'tools_to_consider': {}}]}):
                with self.subTest(command=command, response=self.response):
                    self.cli(command, *args, self.file, expected=1)
                    self.assertEqual(list(self.file.parent.iterdir()), [self.file])
                    self.assertEqual(self.file.read_bytes(), b'old')
        self.file.unlink()
        self.cli('tools', '--out', self.file, expected=1)
        self.assertEqual(list(self.file.parent.iterdir()), [])

    def test_rejects_unsafe_paths_commands_and_catalog_before_review(self):
        self.cli('tools', '--out', self.settings, expected=1)
        self.cli('tools', '--catalog', self.manual, '--out', self.manual, expected=1)
        write(self.manual, '{PRIVATE')
        self.cli('tools', '--catalog', self.manual, '--out', self.file, expected=1)
        self.config['agents']['reader']['commands']['review'][3] = 'workspace-write'
        write(self.settings, self.config)
        self.assertIn('read-only', self.cli('tools', '--out', self.file, expected=1))
        self.adapter.assert_not_called()

    def test_draft_and_assisted_split_publish_checked_markdown(self):
        request = self.file.parent / 'request.txt'
        write(request, 'Write a manual. Check config.json.')
        self.config['agents']['reader']['command'] = ['fake', '--mcp-config', str(self.repo / 'config.json')]
        write(self.settings, self.config)
        write(self.repo / 'config.json', self.servers)
        self.response = dict(schema_version=1, tasks=[dict(task('A', 'Write a manual'),
                             tools_to_consider=[pick('writing'), pick('invented')])])
        out = self.file.parent / 'draft'
        log = self.cli('draft', '--request', request, '--out', out)
        proposed, = json.loads((out / 'plan.json').read_bytes())['tasks']
        self.assertNotIn('tools_to_consider', proposed)
        self.assertIn('## Tools to consider', proposed['description'])
        self.assertIn('writing (skill, installed)', proposed['description'])
        self.assertNotIn('invented', proposed['description'])
        self.assertIn('invented', log)
        self.assertEqual((out / 'tasks/A.md').read_bytes(), proposed['description'].encode())
        self.assertNotIn('config.json', self.prompts[0]['repositories'][0]['excerpts'])
        parent = dict(task('A', 'Find and describe results.'), allowed_paths=['src/*'])
        write(self.current, {'schema_version': 1, 'tasks': [parent]})
        self.response = {'parts': [dict(title=name, description='Do ' + name, allowed_paths=['src/' + name],
                                       depends_on=[], acceptance_criteria=['Check A'], tools_to_consider=[pick(name)])
                                   for name in ('science', 'writing')]}
        out = self.file.parent / 'split'
        self.cli('split', '--assist', '--task', 'A', '--out', out)
        parts = json.loads((out / 'plan.json').read_bytes())['tasks']
        for part in parts:
            self.assertIn('## Tools to consider', part['description'])
            self.assertIn(part['title'] + ' (skill, installed)', part['description'])
        self.assertEqual(len(self.prompts), 2)
        for data in self.prompts:
            self.assertIn('catalog', data)
            self.assertIn('Comparative genomics', str(data['readme']))

    def test_local_split_with_assist_requests_only_child_suggestions(self):
        parent = dict(task('A', 'Search in src/a.py. Export in src/b.py.'),
                      objective='Separate features.', allowed_paths=['src/*'],
                      acceptance_criteria=['Search finds matches', 'Export creates reports'])
        write(self.current, {'schema_version': 1, 'tasks': [parent]})
        self.picks = {'A1': [pick('science')], 'A2': [pick('writing')]}
        out = self.file.parent / 'split'
        self.cli('split', '--assist', '--out', out, '--task', 'A')
        data, = self.prompts
        self.assertEqual([row['id'] for row in data['tasks']], ['A1', 'A2'])
        parts = json.loads((out / 'plan.json').read_bytes())['tasks']
        self.assertIn('science (skill, installed)', parts[0]['description'])
        self.assertIn('writing (skill, installed)', parts[1]['description'])

    def test_suggestions_do_not_add_file_instructions_to_draft_or_split_checks(self):
        request = self.file.parent / 'request.txt'
        write(request, 'Write a guide.')
        suggestions = [pick('writing', reason='Compare examples with other.md.')]
        self.response = dict(schema_version=1, tasks=[dict(task('A', 'Write A.py.'), tools_to_consider=suggestions)])
        out = self.file.parent / 'draft'
        log = self.cli('draft', '--request', request, '--out', out)
        self.assertNotIn('other.md', log)
        self.assertIn('other.md', (out / 'tasks/A.md').read_text(encoding='utf-8'))

        parent = dict(task('A', 'Write two chapters.'), allowed_paths=['src/*'])
        write(self.current, {'schema_version': 1, 'tasks': [parent]})
        self.response = {'parts': [dict(title=name, description='Write ' + name, allowed_paths=['src/' + name],
                                        depends_on=[], acceptance_criteria=['Check A'], tools_to_consider=suggestions)
                                   for name in ('intro', 'appendix')]}
        out = self.file.parent / 'split'
        log = self.cli('split', '--assist', '--task', 'A', '--out', out)
        self.assertNotIn('outside its allowed paths', log)
        self.assertIn('other.md', (out / 'plan.json').read_text(encoding='utf-8'))

    def test_ignored_readme_and_private_description_file(self):
        write(self.repo / '.gitignore', 'README.md\n')
        write(self.repo / 'README.md', 'PRIVATE')
        self.cli('analyze', '--tools')
        self.assertEqual(self.prompts[0]['readme'], {})
        self.plan['tasks'][0]['description_file'] = 'other.json'
        write(self.current, self.plan)
        self.cli('tools', '--out', self.file, expected=1)
        self.assertFalse(self.file.exists())
        self.cli('map', '--out', self.file)
        self.assertEqual(len(self.prompts), 1)
        self.cli('draft', '--request', self.repo / '.mcp.json', '--out', self.home / 'draft', expected=1)
        self.assertEqual(len(self.prompts), 1)

    def test_author_config_takes_precedence_over_default_command(self):
        self.config['agents']['writer'].update(command=['fake', '--mcp-config', 'empty.json'],
                                              commands={'code': ['fake', '--strict-mcp-config',
                                                                 '--mcp-config=allowed.json']})
        write(self.root / 'allowed.json', {'mcpServers': {'library': {'env': {'KEY': 'PRIVATE'}}}})
        write(self.settings, self.config)
        self.picks['G'] = [pick('library', 'mcp'), pick('extra', 'mcp')]
        text = self.cli('analyze', '--tools')
        self.assertIn('extra is disabled for the author', text)
        self.assertNotIn('library is disabled', text)

    def test_batched_review_keeps_each_assignment_and_checks_exact_ids(self):
        for row in self.plan['tasks']:
            row['description'] += 'x' * 31000
        write(self.current, self.plan)
        self.cli('tools', '--all', '--out', self.file)
        self.assertGreater(len(self.prompts), 1)
        self.assertEqual([item['id'] for data in self.prompts for item in data['tasks']],
                         [t['id'] for t in self.plan['tasks']])
        previous = self.file.read_bytes()
        for value in (None, {}, [pick('library', 'mcp', 'one\ntwo')], [{'name': 'writing'}]):
            self.response = {'tasks': [{'id': 'W', 'tools_to_consider': value}]}
            self.cli('tools', '--task', 'W', '--out', self.file, expected=1)
            self.assertEqual(self.file.read_bytes(), previous)

    def test_no_catalog_or_agent_access_for_local_reports(self):
        with patch.object(Path, 'home', side_effect=AssertionError('unexpected home access')):
            text = self.cli('analyze', '--json', self.file)
            self.assertNotIn('Tools to consider', text)
            self.cli('map', '--out', self.file)
            self.assertNotIn('Tools to consider', self.file.read_text(encoding='utf-8'))
        self.adapter.assert_not_called()

    def test_registered_plugin_versions_and_manual_mcp(self):
        plugins = self.home / '.claude/plugins'
        write(plugins / 'installed_plugins.json', {'plugins': {
            'dev@store': [{'installPath': str(plugins / 'cache/store/dev/1')}],
            'outside@store': [{'installPath': str(self.repo)}]}})
        write(plugins / 'cache/store/dev/0/skills/old/SKILL.md', '---\nname: old\ndescription: PRIVATE\n---')
        write(self.repo / 'skills/out/SKILL.md', '---\nname: out\ndescription: PRIVATE\n---')
        write(self.manual, {'tools': [dict(type='MCP', name='advice', installed=False, source='Public index',
                                           description='Look up patterns.', env={'TOKEN': 'PRIVATE'}),
                                      dict(type='skill', name='plugin-work', installed=False, source='Alternate')]})
        self.picks['P'].append(pick('advice', 'mcp'))
        self.cli('tools', '--task', 'P', '--catalog', self.manual, '--out', self.file)
        entry, = json.loads(self.file.read_bytes())['tasks']
        plugin, manual = entry['tools_to_consider']
        self.assertTrue(plugin['installed'])
        self.assertEqual(plugin['source'], 'Claude plugin')
        self.assertFalse(manual['installed'])
        self.assertEqual(manual['source'], 'Public index')

    def test_codex_author_overrides_and_unsafe_server_description(self):
        self.config['agents']['writer']['commands']['code'] = ['fake', '-c', 'mcp_servers.data.enabled=false']
        write(self.settings, self.config)
        self.picks['D'] = [pick('data', 'mcp'), pick('library', 'mcp', 'Read Bearer PRIVATE')]
        self.cli('tools', '--task', 'D', '--out', self.file)
        row, = json.loads(self.file.read_bytes())['tasks']
        self.assertIn('data is disabled for the author', str(row['warnings']))
        self.assertEqual([entry['name'] for entry in row['tools_to_consider']], ['data'])

    def test_only_matching_project_servers_and_explicit_disables(self):
        write(self.home / '.claude.json', {'projects': {
            str(self.repo): {'mcpServers': {'search': {'description': 'Search articles.'}},
                             'disabledMcpServers': ['search']},
            'another-project': {'mcpServers': {'PRIVATE': {}}}}})
        self.config['agents']['writer']['commands']['code'] = ['fake']
        write(self.settings, self.config)
        self.picks['D'] = [pick('search', 'mcp')]
        text = self.cli('tools', '--task', 'D', '--out', self.file)
        self.assertIn('search is disabled for the author', text)
        self.assertIn('Search articles.', str(self.prompts))

    def test_project_server_matches_original_folder_with_an_integration_copy(self):
        integration = self.root / 'worktrees/_integration/app__dev'
        write(integration / 'README.md', 'Current project.')
        write(self.home / '.claude.json', {'projects': {
            self.repo.as_posix() + '/': {'mcpServers': {'articles': {}}},
            str(self.repo) + '-other': {'mcpServers': {'PRIVATE': {}}}}})
        self.picks['D'] = [pick('articles', 'mcp')]
        self.cli('tools', '--task', 'D', '--out', self.file)
        self.assertIn('Current project.', str(self.prompts[0]['readme']))
        self.assertIn('articles', {item['name'] for item in self.prompts[0]['catalog']})

    def test_author_provider_only_sees_its_own_enabled_servers(self):
        self.picks['D'] = [pick(name, 'mcp') for name in ('reference', 'data', 'both', 'extra')]
        write(self.home / '.claude.json', {'mcpServers': {'reference': {}, 'both': {}}})
        write(self.home / '.codex/config.toml', '[mcp_servers.data]\n[mcp_servers.both]\n')
        for adapter, enabled, disabled in [('claude-code', 'reference', 'data'), ('codex', 'data', 'reference')]:
            with self.subTest(adapter=adapter):
                self.config['agents']['writer'].update(adapter=adapter, commands={'code': ['fake']})
                write(self.settings, self.config)
                log = self.cli('tools', '--task', 'D', '--out', self.file)
                self.assertIn(disabled + ' is disabled for the author', log)
                self.assertIn('extra is disabled for the author', log)
                self.assertNotIn(enabled + ' is disabled', log)
                self.assertNotIn('both is disabled', log)

    def test_links_and_omitted_readme_are_reported_without_disclosing_contents(self):
        write(self.repo / 'README.md', 'Example\n' + json.dumps(self.servers))
        linked = {self.home / '.claude', self.home / '.codex/skills/science',
                  self.repo / '.claude/skills/domain/SKILL.md'}
        is_link = context.is_link
        with patch.object(context, 'is_link', side_effect=lambda path: path in linked or is_link(path)):
            log = self.cli('tools', '--task', 'D', '--out', self.file)
        self.assertEqual(log.count('Skipped linked'), 1)
        self.assertNotIn(str(self.home), log)
        self.assertIn('README was omitted', log)
        self.assertEqual(self.prompts[0]['readme'], {})
        names = {item['name'] for item in self.prompts[0]['catalog']}
        self.assertTrue(names.isdisjoint({'writing', 'plugin-work', 'science', 'genomics'}))

    def test_one_line_reasons_tolerate_surrounding_whitespace(self):
        self.picks['D'] = [pick('science', reason='  Compare\u00a0samples.\r\n'), pick('python')]
        self.cli('tools', '--task', 'D', '--out', self.file)
        row, = json.loads(self.file.read_bytes())['tasks']
        self.assertEqual([entry['reason'] for entry in row['tools_to_consider']],
                         ['Compare samples.', 'Check the result.'])

    def test_server_examples_in_project_text_stay_out_of_review(self):
        write(self.repo / 'README.md', 'Example\n[mcp_servers.data.env]\nVALUE = "PRIVATE"')
        self.plan['summary'] = json.dumps(self.servers)
        write(self.current, self.plan)
        log = self.cli('tools', '--task', 'D', '--out', self.file)
        self.assertIn('README was omitted', log)
        self.assertEqual(self.prompts[0]['readme'], {})
        self.assertNotIn('summary', self.prompts[0]['plan'])
        self.assertEqual(self.prompts[0]['plan']['title'], self.plan['title'])

        self.plan['tasks'][0]['description'] = json.dumps(self.servers)
        write(self.current, self.plan)
        previous = self.file.read_bytes()
        self.cli('map', '--tools', '--out', self.file, expected=1)
        self.assertEqual(len(self.prompts), 1)
        self.assertEqual(self.file.read_bytes(), previous)

    def test_map_does_not_repeat_settings_from_completed_tasks_outside_review(self):
        self.plan['tasks'][-1].update(title=json.dumps(self.servers), description=json.dumps(self.servers),
                                      acceptance_criteria=['[mcp_servers.data.env]\nVALUE = "PRIVATE"'])
        write(self.current, self.plan)
        self.cli('map', '--tools', '--out', self.file)
        self.assertIn('Server settings omitted.', self.file.read_text(encoding='utf-8'))
        self.assertNotIn('OLD', {task['id'] for task in self.prompts[0]['tasks']})

    def test_inline_server_settings_are_excluded_from_all_context_fields(self):
        write(self.repo / 'README.md', 'Example\nmcp_servers = { data = { env = { KEY = "PRIVATE" } } }')
        self.plan['priorities'].append('mcp_servers.data.env.KEY = "PRIVATE"')
        write(self.current, self.plan)
        write(self.repo / '.claude/skills/demo/SKILL.md',
              '---\nname: demo\ndescription: >\n  Example ' + json.dumps(self.servers) + '\n---')
        self.cli('tools', '--task', 'D', '--out', self.file)
        data, = self.prompts
        self.assertEqual(data['readme'], {})
        self.assertNotIn('priorities', data['plan'])
        self.assertEqual(next(t['description'] for t in data['catalog'] if t['name'] == 'demo'), '')

    def test_only_quoted_frontmatter_values_are_shared_without_comments(self):
        write(self.home / '.codex/skills/extra/SKILL.md',
              '---\nname: "editing" # PRIVATE\ndescription: \'Check # headings.\' # PRIVATE\n---\nPRIVATE')
        self.cli('tools', '--task', 'W', '--out', self.file)
        entries = {t['name']: t['description'] for t in self.prompts[0]['catalog']}
        self.assertEqual(entries['editing'], 'Check # headings.')

    def test_assisted_split_rejects_settings_before_showing_or_copying_the_plan(self):
        out = self.file.parent / 'split'
        for field in ('objective', 'summary'):
            with self.subTest(field=field):
                plan = dict(schema_version=1, tasks=[task('A', 'Write two chapters.')])
                target = plan if field == 'summary' else plan['tasks'][0]
                target[field] = json.dumps(self.servers)
                write(self.current, plan)
                log = self.cli('split', '--assist', '--task', 'A', '--out', out, expected=1)
                self.assertIn('server settings', log)
                self.adapter.assert_not_called()
                self.assertFalse((out / 'plan.json').exists())

    def test_review_cannot_add_server_settings_to_a_draft(self):
        request = self.file.parent / 'request.txt'
        write(request, 'Write a guide.')
        self.response = dict(schema_version=1, tasks=[dict(task('A', 'Write a guide.'),
                                                          description=json.dumps(self.servers))])
        out = self.file.parent / 'draft'
        log = self.cli('draft', '--request', request, '--out', out, expected=1)
        self.assertIn('server settings', log)
        self.assertFalse(list(out.iterdir()))

    def test_large_catalog_keeps_all_names_or_warns_and_preserves_drafting(self):
        entries = [dict(type='skill', name=f'entry-{i}', description='é' * 200) for i in range(500)]
        write(self.manual, entries)
        log = self.cli('tools', '--task', 'D', '--catalog', self.manual, '--out', self.file)
        self.assertIn('shortened', log)
        by_name = {item['name']: item['description'] for item in self.prompts[0]['catalog']}
        self.assertTrue(all(by_name[item['name']] for item in entries))
        previous = self.file.read_bytes()
        write(self.manual, [dict(type='skill', name=f'entry-{i}') for i in range(2000)])
        self.cli('tools', '--task', 'D', '--catalog', self.manual, '--out', self.file, expected=1)
        self.assertEqual(previous, self.file.read_bytes())
        self.assertEqual(len(self.prompts), 1)

        request = self.file.parent / 'request.txt'
        write(request, 'Write a guide.')
        self.response = dict(schema_version=1, tasks=[task('A', 'Write a guide.')])
        out = self.file.parent / 'draft'
        log = self.cli('draft', '--request', request, '--catalog', self.manual, '--out', out)
        self.assertIn('without tool suggestions', log)
        self.assertNotIn('catalog', self.prompts[-1])
        self.assertTrue((out / 'plan.json').is_file())
        self.assertEqual((out / 'tasks/A.md').read_text(encoding='utf-8'), 'Write a guide.')

        parent = dict(task('A', 'Write two chapters.'), allowed_paths=['src/*'])
        write(self.current, {'schema_version': 1, 'tasks': [parent]})
        self.response = {'parts': [dict(title=name, description='Write ' + name, allowed_paths=['src/' + name],
                                        depends_on=[], acceptance_criteria=['Check A'])
                                   for name in ('intro', 'appendix')]}
        out = self.file.parent / 'split'
        log = self.cli('split', '--assist', '--task', 'A', '--catalog', self.manual, '--out', out)
        self.assertIn('without tool suggestions', log)
        self.assertNotIn('catalog', self.prompts[-1])
        parts = json.loads((out / 'plan.json').read_bytes())['tasks']
        self.assertEqual([part['description'] for part in parts], ['Write intro', 'Write appendix'])
