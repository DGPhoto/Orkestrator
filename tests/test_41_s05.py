"""S05: likely credentials and sensitive files. Every secret here is invented, and built from pieces so that this
file does not contain one."""
import os
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from orchestrator.core import sensitive_files as sf

ROOT = Path(__file__).resolve().parents[1]
BODY = 'Zq7' + 'mN4kT9wB2xR6' * 4  # letters and digits, no real service issued it
INVENTED = 'Tr0ub4dor' + '-invented'
WORDS = 'correct-horse' + '-battery'

# type -> (text before the secret, the secret, text after)
SECRETS = [
    ('aws-access-key', 'id = ', 'AK' + 'IA' + 'QZ7' * 5 + 'X', ''),
    ('github-token', 'x ', 'gh' + 'p_' + BODY[:36], ''),
    ('github-token', 'x ', 'github' + '_pat_' + BODY, ''),
    ('gitlab-token', '"', 'gl' + 'pat-' + BODY[:20], '"'),
    ('slack-token', '', 'xo' + 'xb-' + BODY[:30], ''),
    ('slack-token', 'https://', 'hooks.slack' + '.com/services/' + 'T0INVENT/B0INVENT/' + BODY[:24], ''),
    ('google-key', '', 'AI' + 'za' + BODY[:35], ''),
    ('stripe-key', '', 'sk' + '_live_' + BODY[:24], ''),
    ('package-registry-token', '//registry.invalid/:_authToken=', 'np' + 'm_' + BODY[:36], ''),
    ('service-token', '', 'S' + 'G.' + BODY[:22] + '.' + BODY[:43], ''),
    ('azure-storage-key', 'Name=a;', 'Account' + 'Key=' + BODY + BODY[:35] + '==', ''),
    ('ai-service-key', 'key ', 'sk' + '-ant-' + BODY[:40], ''),
    ('signed-web-token', '', 'ey' + 'J' + BODY[:20] + '.ey' + 'J' + BODY[:20] + '.' + BODY[:30], ''),
    (sf.PRIVATE_KEY, '', '-----BEGIN ' + 'RSA PRIVATE KEY-----', ''),
    (sf.PRIVATE_KEY, '', '-----BEGIN ' + 'PRIVATE KEY-----', '\\n' + BODY),
    (sf.PRIVATE_KEY, '', '-----BEGIN ' + 'PGP PRIVATE KEY BLOCK-----', ''),
    (sf.URL_PASSWORD, 'postgres://app:', INVENTED, '@db.invalid/x'),
    (sf.ASSIGNED, 'password = "', INVENTED, '"'),
    (sf.ASSIGNED, "DB_PASSWORD: str = '", WORDS, "'"),
    (sf.ASSIGNED, '{"clientSecret": "', BODY, '"}'),
    (sf.ASSIGNED, 'settings["api_key"] = "', BODY, '"'),
    (sf.ASSIGNED, 'AWS_SECRET_ACCESS_KEY = "', BODY[:40], '"'),
    (sf.ASSIGNED, '<password>', INVENTED, '</password>'),
    (sf.ASSIGNED, '"Server=db;Password=', INVENTED, ';User=a"'),
    (sf.ASSIGNED, 'Authorization: Bearer ', BODY, ''),
]


def memory(files):
    """A reader over {path: bytes or text}."""
    def read(path, size):
        data = files[path]
        return (data.encode() if isinstance(data, str) else data)[:size]
    return read


def scan(files, **kw):
    return sf.scan(list(files), memory(files), **kw)


class Names(unittest.TestCase):
    def test_sensitive_names_are_found(self):
        for kind, names in {
            sf.ENV_FILE: ('.env', 'app/.env.local', '.env.example', 'prod.env', '.ENV', '.envrc', '.env.bak'),
            sf.KEY_FILE: ('id_rsa', 'keys/id_ed25519', 'server.pem', 'tls.KEY', 'cert.p12', 'a.pfx', 'a.ppk', 'id_rsa.old'),
            sf.STORE: ('.netrc', '.aws/credentials', '.git-credentials', '.pgpass', 'credentials.json', 'x.jks',
                       'secrets.yml', 'vault.kdbx', '.docker/config.json', '.kube/config', '.htpasswd', 'a.tfstate',
                       'service-account-x.json'),
        }.items():
            for name in names:
                with self.subTest(name):
                    self.assertEqual(scan({name: ''})['findings'], [{'path': name, 'line': None, 'type': kind}])

    def test_ordinary_names_are_not(self):
        names = ('environment.py', 'id_rsa.pub', 'keys.py', 'credentials.py', 'config.json', '.env/lib/a.py',
                 'monkey', 'docs/secrets.md', 'tokens.css')
        self.assertEqual(scan(dict.fromkeys(names, ''))['findings'], [])


class Content(unittest.TestCase):
    def test_each_format_is_found_at_its_line(self):
        for kind, before, secret, after in SECRETS:
            for end in ('\n', '\r\n'):
                with self.subTest(kind, before=before, end=end):
                    got = scan({'src/a.py': end.join(['first', 'second', before + secret + after, 'last'])})
                    self.assertEqual(got, {'findings': [{'path': 'src/a.py', 'line': 3, 'type': kind}],
                                           'excepted': [], 'skipped': []})

    def test_settings_files_need_no_quotes(self):
        for name, line in (('a.yml', '  password: ' + INVENTED), ('a.ini', 'api_key=' + BODY + '  # note'),
                           ('Dockerfile', 'ENV APP_TOKEN=' + BODY), ('run.sh', 'export DB_PASSWORD=' + WORDS),
                           ('.npmrc', '//registry.invalid/:_authToken=' + BODY)):
            with self.subTest(name):
                expected = [{'path': name, 'line': 1, 'type': sf.ASSIGNED}]
                self.assertEqual(scan({name: line})['findings'], expected)

    def test_references_and_placeholders_are_not_secrets(self):
        text = '\n'.join((
            'password = os.environ["APP_PASSWORD"]', 'password = "${DB_PASSWORD}"', 'token: ${{ secrets.DEPLOY }}',
            'password: changeme', 'password = "********"', 'api_key = "your-api-key"', 'token = get_token()',
            'https://user:password@host.invalid/', 'http://localhost:8080/@scope/x', 'TOKEN_KIND = "drain_request"',
            'secret: my-app-secret', 'secret_key: /etc/app/tls.crt', 'password_label = "Password_1"',
            'https://user:${TOKEN}@host.invalid/', 'the sk-loading-indicator-wrapper-element class'))
        self.assertEqual(scan({'a.yml': text})['findings'], [])

    def test_text_encodings_of_windows(self):
        text = 'one\r\npassword = "' + INVENTED + '"\r\n'
        for encoding in ('utf-8-sig', 'utf-16', 'utf-32'):
            with self.subTest(encoding):
                got = scan({'a.txt': text.encode(encoding)})
                self.assertEqual(got['findings'], [{'path': 'a.txt', 'line': 2, 'type': sf.ASSIGNED}])
                self.assertEqual(got['skipped'], [])

    def test_this_change_is_clean(self):
        paths = ['orchestrator/core/sensitive_files.py', 'tests/test_41_s05.py', 'docs/V41-S05.md']
        self.assertEqual(sf.scan(paths, sf.folder(ROOT)), {'findings': [], 'excepted': [], 'skipped': []})


class NoValue(unittest.TestCase):
    def test_results_and_messages_never_contain_the_value(self):
        for kind, before, secret, after in SECRETS:
            for allowed in ((), ('a.yml',)):
                with self.subTest(kind, before=before, allowed=allowed):
                    got = scan({'a.yml': before + secret + after}, exceptions=allowed)
                    entries = got['findings'] + got['excepted'] + got['skipped']
                    self.assertTrue(entries)
                    shown = repr(got) + ' '.join(map(sf.message, entries))
                    for part in (secret, BODY[:12], INVENTED, WORDS):
                        self.assertNotIn(part, shown)

    def test_a_secret_in_the_file_name_is_hidden(self):
        secret = 'gh' + 'p_' + BODY[:36]
        name = f'notes/{secret}.bin'
        got = scan({name: b'\0'})
        self.assertEqual(got['findings'], [{'path': 'notes/***.bin', 'line': None, 'type': sf.SECRET_NAME}])
        self.assertEqual(got['skipped'], [{'path': 'notes/***.bin', 'reason': sf.BINARY}])
        self.assertNotIn(secret, repr(sf.scan(['../' + secret], memory({}))))

    def test_errors_do_not_repeat_what_they_received(self):
        secret = 'gh' + 'p_' + BODY[:36]
        with self.assertRaises(ValueError) as e:
            scan({}, exceptions=['../' + secret])
        self.assertNotIn(secret, str(e.exception))

        def read(path, size):
            raise OSError('cannot read ' + secret)
        got = sf.scan(['a.txt'], read)
        self.assertEqual(got['skipped'], [{'path': 'a.txt', 'reason': sf.UNREADABLE}])

    def test_messages_are_plain(self):
        self.assertEqual(sf.message({'path': 'a.py', 'line': 3, 'type': 'github-token'}),
                         'a.py, line 3: this looks like a secret (github token).')
        self.assertEqual(sf.message({'path': 'a.bin', 'reason': sf.BINARY}),
                         'a.bin: not checked: it is not a text file.')
        for kind in (sf.ENV_FILE, sf.KEY_FILE, sf.STORE, sf.SECRET_NAME):
            self.assertTrue(sf.message({'path': 'x', 'line': None, 'type': kind}).startswith('x: '))


class Exceptions(unittest.TestCase):
    LINE = 'password = "' + INVENTED + '"'

    def test_only_the_named_path_is_excepted(self):
        names = ['tests/data/a.py', 'tests/data/b.py', 'data/a.py', 'tests/data/a.py.txt', 'Tests/data/a.py',
                 'x/tests/data/a.py']
        got = scan(dict.fromkeys(names, self.LINE), exceptions=['tests/data/a.py'])
        self.assertEqual([f['path'] for f in got['excepted']], names[:1])
        self.assertEqual([f['path'] for f in got['findings']], names[1:])

    def test_the_exception_covers_the_name_too_and_stays_visible(self):
        got = scan({'.env.example': 'A=1', '.env': 'A=1'}, exceptions=['.env.example'])
        self.assertEqual([f['path'] for f in got['findings']], ['.env'])
        self.assertEqual(got['excepted'], [{'path': '.env.example', 'line': None, 'type': sf.ENV_FILE}])

    def test_folders_and_patterns_cover_nothing(self):
        for exception in ('tests', 'tests/*', '*', '**/a.py'):
            with self.subTest(exception):
                got = scan({'tests/a.py': self.LINE}, exceptions=[exception])
                self.assertEqual((len(got['findings']), got['excepted']), (1, []))

    def test_wrong_exceptions_are_refused(self):
        for wrong in ('tests/a.py', [''], ['/a'], ['a/../b'], ['tests/'], ['./a'], [None]):
            with self.subTest(wrong), self.assertRaises(ValueError):
                scan({}, exceptions=wrong)


class SizeAndKind(unittest.TestCase):
    def test_large_file_is_read_up_to_the_limit_and_reported(self):
        line = 'password = "' + INVENTED + '"\n'
        asked = []

        def read(path, size):
            asked.append(size)
            return (line + 'x' * 200 + '\n' + line).encode()[:size]
        got = sf.scan(['big.py'], read, max_bytes=100)
        self.assertEqual(asked, [101])
        self.assertEqual(got['findings'], [{'path': 'big.py', 'line': 1, 'type': sf.ASSIGNED}])
        self.assertEqual(got['skipped'], [{'path': 'big.py', 'reason': sf.TOO_LARGE}])

    def test_the_exact_limit_is_not_too_large(self):
        self.assertEqual(scan({'a.py': 'x' * 100}, max_bytes=100)['skipped'], [])

    def test_binary_file_is_skipped_but_its_name_counts(self):
        data = b'\x89PNG\0' + ('password = "' + INVENTED + '"').encode()
        got = scan({'a.png': data, 'store.jks': data})
        self.assertEqual(got['findings'], [{'path': 'store.jks', 'line': None, 'type': sf.STORE}])
        self.assertEqual(got['skipped'], [{'path': p, 'reason': sf.BINARY} for p in ('a.png', 'store.jks')])

    def test_large_binary_file_is_reported_as_binary(self):
        self.assertEqual(scan({'a.bin': b'\0' * 50}, max_bytes=10)['skipped'],
                         [{'path': 'a.bin', 'reason': sf.BINARY}])


class Disk(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name) / 'repo'
        (self.root / 'dir').mkdir(parents=True)
        self.outside = Path(tmp.name) / 'outside'
        self.outside.mkdir()
        (self.outside / 'a.py').write_text('password = "' + INVENTED + '"')

    def test_files_missing_files_and_folders(self):
        (self.root / 'dir' / 'a.py').write_text('\npassword = "' + INVENTED + '"')
        got = sf.scan(['dir/a.py', 'dir', '.env', '../outside/a.py'], sf.folder(self.root))
        self.assertEqual(got['findings'], [{'path': 'dir/a.py', 'line': 2, 'type': sf.ASSIGNED}])
        self.assertEqual(got['skipped'], [{'path': 'dir', 'reason': sf.NOT_A_FILE},
                                          {'path': '.env', 'reason': sf.MISSING},
                                          {'path': '../outside/a.py', 'reason': sf.BAD_PATH}])

    def test_links_are_not_followed(self):
        try:
            os.symlink(self.outside / 'a.py', self.root / '.env')
            os.symlink(self.outside, self.root / 'linked', target_is_directory=True)
        except (OSError, NotImplementedError):
            self.skipTest('links are not available to this user')
        got = sf.scan(['.env', 'linked/a.py'], sf.folder(self.root))
        self.assertEqual(got['findings'], [{'path': '.env', 'line': None, 'type': sf.ENV_FILE}])
        self.assertEqual([s['reason'] for s in got['skipped']], [sf.LINK, sf.LINK])

    def test_file_that_cannot_be_read(self):
        (self.root / '.env').write_text('')
        with mock.patch.object(sf, 'open', side_effect=PermissionError('no'), create=True):
            got = sf.scan(['.env'], sf.folder(self.root))
        self.assertEqual([f['type'] for f in got['findings']], [sf.ENV_FILE])
        self.assertEqual(got['skipped'], [{'path': '.env', 'reason': sf.UNREADABLE}])


if __name__ == '__main__':
    unittest.main()
