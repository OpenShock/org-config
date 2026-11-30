"""The checks, in the order they are applied."""

from dataclasses import dataclass

from . import actions, branches, community, files, msbuild, renovate, rulesets, settings, teams


@dataclass(frozen=True)
class Check:
    name: str
    destructive: bool = False  # only applied when named explicitly with --check
    direct: bool = False  # its file changes are committed to the default branch unless --pr is given


# Team access comes first so the CODEOWNERS that names a team is valid from its first commit.
# Rulesets come before settings so long-lived branches are protected before merge behaviour changes.
CHECKS = [
    Check('teams'),
    Check('files'),
    Check('renovate', direct=True),
    Check('community'),
    Check('actions'),
    Check('msbuild'),
    Check('rulesets'),
    Check('settings'),
    Check('branches', destructive=True),
]
BY_NAME = {c.name: c for c in CHECKS}


def run(name: str, repo, cfg):
    modules = {'files': files, 'renovate': renovate, 'community': community, 'actions': actions, 'msbuild': msbuild,
               'rulesets': rulesets, 'settings': settings, 'branches': branches, 'teams': teams}
    return modules[name].check(repo, cfg)
