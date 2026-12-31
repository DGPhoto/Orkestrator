"""S01 (R06, D1): where a new project is kept, with Git first (docs/V41-S01.md).

Only the choice: nothing here reads or writes a file, starts a program or looks at an existing project.
Input and output are functions given by the caller.
"""
from dataclasses import dataclass

# What Beta means, for a person who has to decide.
BETA_NOTICE = (
    'This choice is Beta. It works and it stays supported, but it is less proven than Git: Orkestrator copies files to '
    'a folder that you, or a sync program, can change at the same time, so it may stop to ask you what to do. '
    'Problems that put your files at risk are corrected; new features may come only to the Git choices. '
    'If you are not sure, choose GitHub or a local Git repository.')
BETA_QUESTION = 'Use {title} (Beta) anyway?'
QUESTION = 'Where should the project be kept?'


@dataclass(frozen=True)
class Option:
    key: str
    title: str
    description: str
    mode: str               # `storage.mode` of project.json, one of core.storage.MODES
    beta: bool = False      # shows BETA_NOTICE and needs a confirmation
    account: bool = False   # needs an online account
    local_git: bool = False  # the address in `repositories` is a Git repository on this computer

    @property
    def label(self):
        """The line shown in the list."""
        return f"{self.title}{' (Beta)' if self.beta else ''}: {self.description}"


# In the order they are offered. A local Git repository is the storage kind `github` (the project lives in the Git
# repository at the configured address) with an address on this computer. The kind `local` is the exported folder.
OPTIONS = (
    Option('github', 'GitHub',
           'recommended. An online copy of your project with its whole history. Needs a free GitHub account.',
           'github', account=True),
    Option('git', 'Local Git repository',
           'stable, no account needed. The whole history stays on this computer; there is no online copy.',
           'github', local_git=True),
    Option('gdrive', 'Google Drive',
           'your project folder inside Google Drive, history kept on this computer. Needs a Google account.',
           'gdrive', beta=True, account=True),
    Option('local', 'Local folder',
           'your project as normal files in a folder on this computer, history kept by Orkestrator.',
           'local', beta=True),
)
DEFAULT = OPTIONS[0].key


def option(key):
    """The option called ``key``. KeyError if there is none."""
    for item in OPTIONS:
        if item.key == key:
            return item
    raise KeyError(key)


def offered(drive_found=True):
    """The options to show, in order. Google Drive is left out when it was not found on this computer."""
    return tuple(item for item in OPTIONS if drive_found or item.key != 'gdrive')


def confirm(item, say, yes_no):
    """True if ``item`` can be used. A Beta option first says what Beta means, then needs a yes (Enter is a no)."""
    if not item.beta:
        return True
    say(BETA_NOTICE, 'WARN')
    return yes_no(BETA_QUESTION.format(title=item.title), False) is True


def choose(ask_choice, say, yes_no, drive_found=True):
    """Ask where a new project is kept and return the Option. A Beta option that is not confirmed brings back the list.

    ``ask_choice(question, [(key, label)], default)`` returns a key, ``say(text, level)`` shows a line and
    ``yes_no(question, default)`` returns True or False: the methods of the wizard."""
    choices = [(item.key, item.label) for item in offered(drive_found)]
    while True:
        item = option(ask_choice(QUESTION, choices, DEFAULT))
        if confirm(item, say, yes_no):
            return item
