"""Community health files: mostly report-only rules about what must, and must not, be in a repo."""

import re

import yaml

from ..model import join_lines, split_lines

from ..config import Config, applies
from ..model import Repo, Result
from .files import managed_paths

TEMPLATE_DIR = '.github/ISSUE_TEMPLATE/'
ADVISORY_SUFFIX = '/security/advisories/new'
CONTACT_LINK = '''contact_links:
  - name: Report a security vulnerability
    url: https://github.com/{org}/{repo}/security/advisories/new
    about: Never report security vulnerabilities in public issues. Report them privately here, as described in our security policy.
'''


def _matching(repo: Repo, patterns: list[str]) -> list[str]:
    compiled = [re.compile(p) for p in patterns]
    return [path for path in repo.tree if any(rx.fullmatch(path) for rx in compiled)]


def _kept(paths: list[str], result: Result) -> list[str]:
    """Without the files this run removes, their contents no longer matter."""
    return [p for p in paths if result.files.get(p, '') is not None]


def _squash(text: str) -> str:
    """Hand-written files wrap lines wherever they like, so compare with whitespace collapsed."""
    return ' '.join(text.split())


def _fill(text: str, repo: Repo) -> str:
    return text.replace('{org}', repo.org).replace('{repo}', repo.name)


def missing_snippets(text: str, snippets: list[str]) -> list[str]:
    haystack = _squash(text)
    return [s for s in snippets if _squash(s) not in haystack]


def has_security_contact(config_text: str) -> bool:
    try:
        data = yaml.safe_load(config_text) or {}
    except yaml.YAMLError:
        return False
    links = data.get('contact_links') if isinstance(data, dict) else None
    return any(str(link.get('url', '')).rstrip('/').endswith(ADVISORY_SUFFIX) for link in links or [] if isinstance(link, dict))


def _issue_templates(repo: Repo, rule: dict, result: Result) -> None:
    # A repo with any template of its own inherits nothing from the org, including the org config.yml.
    if not any(p.startswith(TEMPLATE_DIR) for p in repo.tree):
        return
    path = next((p for p in (TEMPLATE_DIR + 'config.yml', TEMPLATE_DIR + 'config.yaml') if p in repo.tree), None)
    if path is None:
        if rule.get('create_missing', True):
            result.files[TEMPLATE_DIR + 'config.yml'] = _fill(CONTACT_LINK, repo)
            result.details.append(f'add `{TEMPLATE_DIR}config.yml` with a private security reporting link')
        else:
            result.notes.append(f'has its own issue templates but no `{TEMPLATE_DIR}config.yml` with a security contact link')
    elif not has_security_contact(repo.read(path) or ''):
        # Existing files keep their own settings and links, so a human adds the entry.
        result.notes.append(f'{path} has no contact link ending in `{ADVISORY_SUFFIX}`')


ORG_POLICY = 'https://github.com/{org}/.github/blob/master/SECURITY.md'
_HEADING = re.compile(r'^(#{1,6})\s+(.*?)\s*#*\s*$')
_FENCE = re.compile(r'^\s*(```|~~~)')


def _headings(lines: list[str]) -> list[tuple[int, int, str]]:
    """(line index, level, title) of every Markdown heading outside code fences."""
    found, fenced = [], False
    for i, line in enumerate(lines):
        if _FENCE.match(line):
            fenced = not fenced
        elif not fenced and (m := _HEADING.match(line)):
            found.append((i, len(m.group(1)), m.group(2).strip().lower()))
    return found


def _key(heading: tuple[int, int, str]) -> tuple[int, str]:
    return heading[1], heading[2]


def with_sections(text: str, sections: list[tuple[str, list[str]]]) -> str:
    """The text ending with `sections` in order. Each is (Markdown starting with its heading, other titles it replaces).

    Any section with one of those headings is taken out first, wherever it is, so none appears twice.
    """
    lines, newline, _ = split_lines(text)
    tail: list[str] = []
    gone: set[tuple[int, str]] = set()
    for section, replaces in sections:
        wanted = section.strip('\n').splitlines()
        level, title = _key(_headings(wanted)[0])
        gone |= {(level, title), *((level, other.strip().lower()) for other in replaces)}
        tail += [*([''] if tail else []), *wanted]
    for start, level, title in reversed(_headings(lines)):
        if (level, title) in gone:
            end = next((i for i, lv, _ in _headings(lines) if i > start and lv <= level), len(lines))
            lines[start:end] = []
    while lines and not lines[-1].strip():
        lines.pop()
    return join_lines([*lines, *([''] if lines else []), *tail], newline, True)


def _readme_sections(repo: Repo, rule: dict, cfg: Config, result: Result) -> None:
    # The .github repo has no README of its own, its profile/README.md is the org's profile page.
    path = next((p for name in ('readme.md', 'profile/readme.md') for p in repo.tree if p.lower() == name), None)
    if path is None:
        return
    # A relative link only works from a README next to the policy, the profile page is shown on the org's page.
    own = 'SECURITY.md' in repo.tree and '/' not in path
    sections = []
    for entry in rule['sections']:
        text = _fill(cfg.path(entry['template']).read_text(encoding='utf-8'), repo)
        text = text.replace('{policy_name}', 'security policy' if own else 'OpenShock security policy')
        text = text.replace('{policy}', 'SECURITY.md' if own else _fill(ORG_POLICY, repo))
        sections.append((text, entry.get('replaces', [])))
    current = result.files.get(path, repo.read(path) or '')
    updated = with_sections(current, sections)
    if updated != current:
        headings = ', '.join(f'`{text.strip().splitlines()[0]}`' for text, _ in sections)
        result.files[path] = updated
        result.details.append(f'`{path}`: end with the standard {headings} sections, replacing any it had')


def check(repo: Repo, cfg: Config) -> Result:
    section = cfg.section('community')
    result = Result()

    if repo.name == '.github' and repo.private:
        result.notes.append('the .github repo is private, no repo inherits its community files')

    # A file the files check is about to add is not missing.
    managed = managed_paths(repo, cfg)
    for rule in section.get('required_files', []):
        if not applies(repo, rule) or _matching(repo, rule['any_of']):
            continue
        if not any(re.fullmatch(pattern, path) for pattern in rule['any_of'] for path in managed):
            result.notes.append(f'missing {rule["name"]}')

    for rule in section.get('forbidden_files', []):
        if not applies(repo, rule):
            continue
        for path in _matching(repo, rule['files']):
            if rule.get('delete', False):
                result.files[path] = None
                result.details.append(f'remove `{path}`: {rule["reason"]}')
            else:
                result.notes.append(f'`{path}` should not exist: {rule["reason"]}')

    for rule in section.get('must_contain', []):
        if not applies(repo, rule):
            continue
        paths = _kept(_matching(repo, rule['files']), result)
        if not paths and rule.get('missing', 'ignore') == 'report':
            result.notes.append(f'missing {rule["name"]}')
        repo.load(paths)
        for path in paths:
            snippets = [_fill(s, repo) for s in rule['contains']]
            for snippet in missing_snippets(repo.read(path) or '', snippets):
                result.notes.append(f'{path} does not contain `{snippet}` ({rule["name"]})')

    for rule in section.get('must_not_contain', []):
        if not applies(repo, rule):
            continue
        pattern = re.compile(rule['pattern'], re.I)
        paths = _kept(_matching(repo, rule['files']), result)
        repo.load(paths)
        for path in paths:
            lines = [str(n) for n, line in enumerate((repo.read(path) or '').splitlines(), 1) if pattern.search(line)]
            if lines:
                result.notes.append(f'{path} line {", ".join(lines)}: {rule["reason"]}')

    for rule in section.get('readme_sections', []):
        if applies(repo, rule):
            _readme_sections(repo, rule, cfg, result)

    issue_templates = section.get('issue_templates', {})
    if issue_templates.get('enabled', False) and applies(repo, issue_templates):
        _issue_templates(repo, issue_templates, result)
    return result
