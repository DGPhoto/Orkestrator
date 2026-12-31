"""The files and folders that a new task may change (G05, docs/V41-G05.md).

They are always chosen by a person: nothing typed, or a pattern that matches everything, is never taken as
"the whole project". The whole project has its own words in the questions and its own option in the commands.
Only new tasks pass here: the tasks already in a plan are not read nor changed.
"""
import os
import re
from pathlib import Path

from ..core.gitops import Perimeter
from ..core.storage import is_excluded, storage_repository
from ..core.util import safe_name
from .commands import Stop, one_line
from .project_files import is_link

WHOLE_PROJECT = '*'                 # how a plan writes it
WHOLE_WORDS = 'whole project'       # how a person chooses it when asked
WHOLE_OPTION = '--whole-project'    # and without questions
PATH_EXAMPLE = 'for example: src/ or docs/guide.md'
QUESTION = f'Which files or folders may be changed? Separate them with commas ({PATH_EXAMPLE}): '
WHOLE_HINT = f'If this task really needs to change any file of the project, type instead: {WHOLE_WORDS}'
HOW_TO_GIVE = ('Say which files or folders the task may change, for example: --paths src/ docs/guide.md. '
               f'To allow every file of the project, write {WHOLE_OPTION} instead.')
MOST_SHOWN = 12


def entries_of(text):
    return [x.strip() for x in re.split(r'[,;\n]', text or '') if x.strip()]


def clean_paths(text):
    """Turn what the user typed into plan patterns. Returns (patterns, error message).

    It only translates: no text gives the pattern of the whole project. For a new task use ``chosen_paths``,
    which refuses it."""
    entries = entries_of(text)
    if not entries:
        return [WHOLE_PROJECT], None
    out = []
    for entry in entries:
        path = entry.replace('\\', '/')
        while path.startswith('./'):
            path = path[2:]
        if (path.startswith(('/', '~')) or re.match(r'^[A-Za-z]:', path) or '..' in path.split('/')):
            return None, f'"{entry}" is outside the project. Write paths inside the project, {PATH_EXAMPLE}'
        path = path.rstrip('/')
        if not path:
            return None, f'"{entry}" is not a file or folder name. Write paths inside the project, {PATH_EXAMPLE}'
        if ':' in path:
            return None, f'"{entry}" contains ":", which cannot be used in a file name.'
        if path.startswith('.'):
            return None, (f'"{entry}" starts with a dot. Hidden files and folders (like .env) cannot be '
                          'given to a task.')
        patterns = [path] if any(c in path for c in '*?[') else [path, path + '/*']
        out += [p for p in patterns if p not in out]
    return out, None


def shown_paths(patterns):
    """The files of a task as the person typed them: without the ``path/*`` that ``clean_paths`` adds (V48)."""
    if patterns == [WHOLE_PROJECT]:
        return 'the whole project'
    return ', '.join(p for p in patterns if not (p.endswith('/*') and p[:-2] in patterns))


def means_everything(entry):
    """``entry`` is the whole project written as a path: ``.``, ``*``, ``**/*``, ``*.*``..."""
    path = entry.replace('\\', '/')
    while path.startswith('./'):
        path = path[2:]
    if path in ('', '.'):
        return True
    if path.startswith(('/', '.')):
        return False
    named = re.sub(r'\[!.[^\]]*\]', '', path)       # "any character but these" names nothing
    return '*' in path and not named.strip('*?/.')


def asks_for_everything(text):
    return ' '.join((text or '').strip(' \t"\'').casefold().split()) == WHOLE_WORDS


def chosen_paths(text, how):
    """(patterns, error) of the files typed for a new task. ``how``: how to choose the whole project here."""
    entries = entries_of(text)
    if not entries:
        return None, 'No file or folder was given.'
    for entry in entries:
        if means_everything(entry) or asks_for_everything(entry):
            return None, f'"{one_line(entry, 40)}" would allow every file of the project. {how}'
    return clean_paths(text)


# --- real paths of the project -------------------------------------------------------------------

def project_copy(cfg, instance, rid):
    """A folder of this computer with the files of the repository ``rid``, or None."""
    storage = cfg.data.get('storage') or {}
    if storage.get('project_dir') and storage_repository(cfg.data) == rid:
        return Path(storage['project_dir'])
    for branch in cfg.repo(rid).get('integration_branches') or {}:
        folder = Path(instance) / 'worktrees' / '_integration' / safe_name(f'{rid}__{branch}')
        if folder.is_dir():
            return folder
    return None


def top_entries(folder, repo_cfg):
    """Files and folders at the top of ``folder`` that a task can really be given: folders first, with "/"."""
    allowed = Perimeter(repo_cfg).allowed
    folders, files = [], []
    with os.scandir(folder) as found:
        for item in found:
            name = item.name
            if (not name.isprintable() or name != name.strip() or asks_for_everything(name)
                    or clean_paths(name) != ([name, name + '/*'], None)
                    or is_link(item.stat(follow_symlinks=False))):
                continue
            is_dir = item.is_dir(follow_symlinks=False)
            sample = name + '/x' if is_dir else name
            if not allowed(sample) or is_excluded(sample):
                continue
            if is_dir:
                folders.append(name + '/')
            else:
                files.append(name)
    return sorted(folders, key=str.casefold) + sorted(files, key=str.casefold)


def proposals(cfg, instance):
    """Lines that show the real files and folders of the project. Those that cannot be read now are left out:
    they are only a help, so a disconnected folder does not stop the new task."""
    lines = []
    repos = cfg.data.get('repositories') or {}
    for rid in repos:
        try:
            folder = project_copy(cfg, instance, rid)
            names = top_entries(folder, cfg.repo(rid)) if folder else []
        except OSError:
            continue
        if names:
            where = 'the project' if len(repos) == 1 else f'"{rid}"'
            more = len(names) - MOST_SHOWN
            lines.append(f'Files and folders of {where}: ' + ', '.join(names[:MOST_SHOWN])
                         + (f' and {more} more' if more > 0 else ''))
    return lines


# --- the choice ----------------------------------------------------------------------------------

def ask(read, say, lines=()):
    """Ask until the person names files or folders, or types the words for the whole project."""
    for line in lines:
        say(line)
    say(WHOLE_HINT)
    while True:
        text = read(QUESTION)
        if asks_for_everything(text):
            return [WHOLE_PROJECT]
        paths, error = chosen_paths(text, f'If this is what you want, type only: {WHOLE_WORDS}')
        if not error:
            return paths
        if not entries_of(text):
            error += f' Write at least one, {PATH_EXAMPLE}. To allow every file, type: {WHOLE_WORDS}'
        say(error, 'ERROR')


def typed(given):
    """What the options say, as one text: ``--paths`` can be repeated and takes more names."""
    return ','.join(p for group in getattr(given, 'paths', None) or [] for p in group)


def is_missing(given):
    return not getattr(given, 'whole_project', None) and not entries_of(typed(given))


def from_options(given):
    """The same from the options of the command. ``Stop`` when they are missing or cannot be used."""
    if is_missing(given):
        raise Stop(f'{HOW_TO_GIVE} Nothing was saved.')
    if getattr(given, 'whole_project', None):
        if getattr(given, 'paths', None):
            raise Stop(f'Use --paths or {WHOLE_OPTION}, not both. Nothing was saved.')
        return [WHOLE_PROJECT]
    paths, error = chosen_paths(typed(given), f'If this is what you want, write {WHOLE_OPTION} instead of --paths.')
    if error:
        raise Stop(f'--paths: {error} Nothing was saved.')
    return paths
