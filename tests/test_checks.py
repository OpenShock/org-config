import datetime
import json
import pathlib
import tempfile
import unittest
from unittest import mock

from orgsync import apply, gh
from orgsync.checks import BY_NAME, actions, branches, community, files, msbuild, renovate, rulesets, teams
from orgsync.config import Config
from orgsync.model import Repo, Result

NOW = datetime.datetime(2026, 11, 13, tzinfo=datetime.UTC)


WORKFLOW = '''jobs:
  release:
    steps:
      - uses: actions/checkout@v7
      - name: Create release
        uses: softprops/action-gh-release@8a0cd651e5b2365bd640854a3fa5dfc70e4875f3 # v3.0.4
        with:
          draft: true
          prerelease: ${{ contains(github.ref_name, '-rc.') }}
          generate_release_notes: true
          files: |
            artifacts/a.zip
            artifacts/b-*.AppImage

      # trailing comment
      - run: echo done
'''


class RewriteBanned(unittest.TestCase):

    def test_gh_release_step(self):
        log = []
        out = actions.rewrite_banned(WORKFLOW, log)
        self.assertNotIn('softprops', out)
        self.assertIn('          gh release create "$TAG" \\\n', out)
        self.assertIn("          PRERELEASE: ${{ contains(github.ref_name, '-rc.') }}\n", out)
        self.assertIn('            --prerelease="$PRERELEASE" \\\n', out)
        self.assertIn('            artifacts/b-*.AppImage\n\n      # trailing comment\n      - run: echo done\n', out)
        self.assertEqual(len(log), 1)

    def test_unknown_input_is_left_alone(self):
        text = WORKFLOW.replace('draft: true', 'append_body: true')
        self.assertEqual(actions.rewrite_banned(text, []), text)

    def test_recursive_glob_is_left_alone(self):
        text = WORKFLOW.replace('artifacts/a.zip', 'artifacts/**/a.zip')
        self.assertEqual(actions.rewrite_banned(text, []), text)

    def test_step_with_id_is_left_alone(self):
        text = WORKFLOW.replace('- name: Create release', '- id: rel')
        self.assertEqual(actions.rewrite_banned(text, []), text)


PROPS = '''<Project>
    <PropertyGroup>
        <Company>Other</Company>
        <Version>1.0.0</Version>
    </PropertyGroup>
</Project>
'''


class MsBuild(unittest.TestCase):

    def test_update_existing(self):
        text, change = msbuild.set_property(PROPS, 'Company', 'OpenShock')
        self.assertIn('<Company>OpenShock</Company>', text)
        self.assertIn('Other', change)

    def test_insert_keeps_indentation(self):
        text, _ = msbuild.set_property(PROPS, 'Authors', 'A & B')
        self.assertIn('        <Version>1.0.0</Version>\n        <Authors>A &amp; B</Authors>\n    </PropertyGroup>', text)

    def test_noop(self):
        self.assertEqual(msbuild.set_property(PROPS, 'Version', '1.0.0'), (PROPS, None))


class Rulesets(unittest.TestCase):

    def test_live_defaults_do_not_count_as_drift(self):
        desired = {'name': 'x', 'rules': [{'type': 'deletion'}], 'conditions': {'ref_name': {'include': ['b', 'a'], 'exclude': []}}}
        live = {'name': 'x', 'target': 'branch', 'enforcement': 'active', 'id': 1,
                'rules': [{'type': 'deletion', 'parameters': {'x': 1}}],
                'conditions': {'ref_name': {'include': ['a', 'b'], 'exclude': []}}, 'bypass_actors': []}
        self.assertEqual(rulesets.normalize(live, like=desired), rulesets.normalize(desired))
        desired['rules'].append({'type': 'pull_request', 'parameters': {'required_approving_review_count': 1}})
        live['rules'].append({'type': 'pull_request', 'parameters': {'required_approving_review_count': 1, 'allowed_merge_methods': ['squash']}})
        self.assertEqual(rulesets.normalize(live, like=desired), rulesets.normalize(desired))
        live['rules'][1]['parameters']['required_approving_review_count'] = 2
        self.assertNotEqual(rulesets.normalize(live, like=desired), rulesets.normalize(desired))
        live['rules'][1]['parameters']['required_approving_review_count'] = 1
        live['rules'].append({'type': 'non_fast_forward'})
        self.assertNotEqual(rulesets.normalize(live, like=desired), rulesets.normalize(desired))


def make_config(root: pathlib.Path, toml: str, files: dict[str, object]) -> Config:
    for path, content in files.items():
        target = root / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content if isinstance(content, str) else json.dumps(content), encoding='utf-8')
    (root / 'org.toml').write_text('org = "Org"\n' + toml, encoding='utf-8')
    return Config(root / 'org.toml')


def ruleset(name: str, *rules: str, bypass: list | None = None) -> dict:
    return {'name': name, 'target': 'branch', 'enforcement': 'active',
            'conditions': {'ref_name': {'include': ['~DEFAULT_BRANCH'], 'exclude': []}},
            'rules': [{'type': r} for r in rules], 'bypass_actors': bypass or []}


BOT = {'actor_id': 7, 'actor_type': 'Integration', 'bypass_mode': 'always'}
RULESETS_TOML = '''
[rulesets]
prune = {prune}
[[rulesets.managed]]
file = "rulesets/shared/main.json"
[[rulesets.managed]]
file = "rulesets/shared/reviews.json"
include = ["App", "Lib"]
[rulesets.managed.extra_bypass]
app = [{{ actor_id = 7, actor_type = "Integration", bypass_mode = "always" }}]
'''


class FakeGitHub:
    """Answers the ruleset endpoints from a dict of live rulesets and records nothing else."""

    def __init__(self, live: list[dict] | None):
        self.live = live

    def __call__(self, path, method='GET', body=None, paginate=False):
        if self.live is None:
            raise gh.GhError(403, 'Upgrade to GitHub Pro')
        if '/rulesets?' in path:
            return [{'id': r['id'], 'name': r['name'], 'enforcement': r['enforcement'], 'source_type': 'Repository'} for r in self.live]
        return next(r for r in self.live if path.endswith(f'/rulesets/{r["id"]}'))


class RulesetFiles(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = pathlib.Path(tmp.name)

    def config(self, prune: bool = False, extra: dict | None = None) -> Config:
        return make_config(self.root, RULESETS_TOML.format(prune=str(prune).lower()), {
            'rulesets/shared/main.json': ruleset('main', 'deletion'),
            'rulesets/shared/reviews.json': ruleset('reviews', 'pull_request'),
            'rulesets/repos/Lib/tags.json': ruleset('tags', 'deletion'),
            'rulesets/repos/Lib/anything.json': ruleset('main', 'deletion', 'non_fast_forward'),
            **(extra or {}),
        })

    def plan(self, repo: Repo, cfg: Config, live: list[dict] | None):
        with mock.patch.object(gh, 'api', FakeGitHub(live)):
            return rulesets.check(repo, cfg)

    def test_shared_rulesets_follow_include(self):
        wanted = rulesets.desired_rulesets(Repo('Org', 'Other', 'main', 'abc', False), self.config())
        self.assertEqual(list(wanted), ['main'])

    def test_repo_folder_adds_and_replaces_by_name(self):
        wanted = rulesets.desired_rulesets(Repo('Org', 'lib', 'main', 'abc', False), self.config())
        self.assertEqual(sorted(wanted), ['main', 'reviews', 'tags'])
        self.assertEqual([r['type'] for r in wanted['main']['rules']], ['deletion', 'non_fast_forward'])

    def test_extra_bypass_is_per_repo(self):
        cfg = self.config()
        self.assertEqual(rulesets.desired_rulesets(Repo('Org', 'App', 'main', 'abc', False), cfg)['reviews']['bypass_actors'], [BOT])
        self.assertEqual(rulesets.desired_rulesets(Repo('Org', 'Lib', 'main', 'abc', False), cfg)['reviews']['bypass_actors'], [])

    def test_create_update_and_leave_alone(self):
        live = [{**ruleset('main', 'deletion'), 'id': 1}, {**ruleset('reviews', 'pull_request', bypass=[]), 'id': 2}]
        result = self.plan(Repo('Org', 'App', 'main', 'abc', False), self.config(), live)
        self.assertEqual([(c.method, c.endpoint) for c in result.api], [('PUT', 'repos/Org/App/rulesets/2')])
        self.assertEqual(result.api[0].body['bypass_actors'], [BOT])
        result = self.plan(Repo('Org', 'Other', 'main', 'abc', False), self.config(), [])
        self.assertEqual([(c.method, c.endpoint) for c in result.api], [('POST', 'repos/Org/Other/rulesets')])

    def test_unmanaged_is_reported_or_pruned(self):
        repo = Repo('Org', 'Other', 'main', 'abc', False)
        live = [{**ruleset('main', 'deletion'), 'id': 1}, {**ruleset('old', 'deletion'), 'id': 9}]
        result = self.plan(repo, self.config(prune=False), live)
        self.assertEqual((result.api, result.notes), ([], ['unmanaged ruleset `old` (active)']))
        result = self.plan(repo, self.config(prune=True), live)
        self.assertEqual([(c.method, c.endpoint) for c in result.api], [('DELETE', 'repos/Org/Other/rulesets/9')])
        self.assertEqual(result.notes, [])

    def test_free_plan_is_a_note_and_never_a_change(self):
        result = self.plan(Repo('Org', 'Other', 'main', 'abc', True), self.config(prune=True), None)
        self.assertEqual((result.api, len(result.notes)), ([], 1))

    def test_import_writes_only_what_has_no_file(self):
        cfg = self.config()
        live = [{**ruleset('main', 'deletion'), 'id': 1},
                {**ruleset('Tag Protection!', 'deletion', bypass=[{**BOT, 'extra': 'dropped'}]), 'id': 2, 'node_id': 'x'}]
        with mock.patch.object(gh, 'api', FakeGitHub(live)):
            written = rulesets.import_missing(Repo('Org', 'Other', 'main', 'abc', False), cfg)
        self.assertEqual(written, ['rulesets/repos/Other/tag-protection.json'])
        saved = json.loads((self.root / written[0]).read_text(encoding='utf-8'))
        self.assertEqual(saved, ruleset('Tag Protection!', 'deletion', bypass=[BOT]))
        self.assertIn('Tag Protection!', rulesets.desired_rulesets(Repo('Org', 'Other', 'main', 'abc', False), cfg))

    def test_app_bypasses_only_what_blocks_the_default_branch(self):
        cfg = self.config(extra={
            'rulesets/repos/Lib/release.json': {**ruleset('release', 'pull_request'), 'conditions': {'ref_name': {'include': ['refs/heads/release'], 'exclude': []}}},
            'rulesets/repos/Lib/named.json': {**ruleset('named', 'update', bypass=[BOT]), 'conditions': {'ref_name': {'include': ['refs/heads/dev'], 'exclude': []}}},
        })
        cfg.data['rulesets']['direct_commit_app'] = 42
        app = {'actor_id': 42, 'actor_type': 'Integration', 'bypass_mode': 'always'}
        wanted = rulesets.desired_rulesets(Repo('Org', 'Lib', 'dev', 'abc', False), cfg)
        self.assertEqual(wanted['reviews']['bypass_actors'], [app])
        self.assertEqual(wanted['named']['bypass_actors'], [BOT, app])
        # Deletion rules do not stop a commit, and `release` is not the default branch.
        self.assertEqual([wanted[n]['bypass_actors'] for n in ('main', 'tags', 'release')], [[], [], []])

    def test_app_bypass_follows_exclusions_and_wildcards(self):
        def blocks(include, exclude=(), branch='main'):
            ruleset = {'rules': [{'type': 'pull_request'}], 'conditions': {'ref_name': {'include': include, 'exclude': list(exclude)}}}
            return rulesets.blocks_default_branch(ruleset, Repo('Org', 'Lib', branch, 'abc', False))
        self.assertFalse(blocks(['~ALL'], ['refs/heads/main']))
        self.assertFalse(blocks(['~ALL'], ['~DEFAULT_BRANCH']))
        self.assertTrue(blocks(['refs/heads/ma*']))
        # `*` stays within one segment, `**` crosses them, the way GitHub matches refs.
        self.assertFalse(blocks(['refs/heads/*'], branch='release/1'))
        self.assertTrue(blocks(['refs/heads/**'], branch='release/1'))
        self.assertTrue(blocks(['refs/heads/release/*'], ['refs/heads/release/old*'], branch='release/1'))

    def test_folders_and_bypass_entries_must_name_a_repo(self):
        cfg = self.config()
        self.assertEqual(cfg.unknown_repos(['app', 'LIB', 'Other']), [])
        self.assertEqual(cfg.unknown_repos(['Other', 'Gone']), ['rulesets/repos/Lib', 'extra_bypass.app for rulesets/shared/reviews.json'])


RENOVATE_TOML = """
[renovate]
shared = "renovate/shared.json"

[renovate.uses]
app = ["npm"]
"""
ACTIONS = {'matchManagers': ['github-actions'], 'groupName': 'github-actions'}
GROUP = {'description': 'One PR', 'matchManagers': ['npm'], 'groupName': 'npm non-major'}
MERGE = {'matchManagers': ['npm'], 'automerge': True}
OWN = {'description': 'Patched by hand', 'matchPackageNames': ['left-pad'], 'automerge': False}
LEGACY = ['local>Org/org-config//renovate/default', 'local>Org/org-config//renovate/automerge']


class Renovate(unittest.TestCase):

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.cfg = make_config(pathlib.Path(tmp.name), RENOVATE_TOML, {
            'renovate/shared.json': {'description': 'shared', 'extends': ['config:recommended'], 'schedule': ['weekly'], 'packageRules': [ACTIONS]},
            'renovate/rules/npm.json': {'extends': ['config:recommended', ':automergePr'], 'packageRules': [GROUP, MERGE]},
            'renovate/repos/app.json': {'schedule': ['daily'], 'customManagers': [{'customType': 'regex'}], 'packageRules': [OWN]},
        })
        self.repo = Repo('Org', 'App', 'main', 'abc', False)

    def plan(self, content: object | None, name: str = 'App'):
        repo = Repo('Org', name, 'main', 'abc', False)
        if content is not None:
            text = content if isinstance(content, str) else json.dumps(content)
            repo.tree, repo._files = ['renovate.json'], {'renovate.json': text}
        return renovate.check(repo, self.cfg)

    def test_never_added_to_a_repo_without_it(self):
        self.assertFalse(self.plan(None).drift)

    def test_layers_are_joined_in_order_and_the_repo_comes_last(self):
        rendered = renovate.render(self.repo, self.cfg)
        self.assertEqual(list(rendered), ['$schema', 'description', 'extends', 'schedule', 'customManagers', 'packageRules'])
        self.assertEqual(rendered['extends'], ['config:recommended', ':automergePr'])
        self.assertEqual(rendered['schedule'], ['daily'])
        self.assertEqual(rendered['packageRules'], [ACTIONS, GROUP, MERGE, OWN])
        self.assertNotIn('local>', json.dumps(rendered))

    def test_repo_that_is_not_listed_gets_only_the_shared_layer(self):
        rendered = renovate.render(Repo('Org', 'Other', 'main', 'abc', False), self.cfg)
        self.assertEqual((rendered['extends'], rendered['schedule'], rendered['packageRules']), (['config:recommended'], ['weekly'], [ACTIONS]))
        self.assertNotIn('customManagers', rendered)

    def test_rendered_file_is_left_alone_however_it_is_formatted(self):
        rendered = renovate.render(self.repo, self.cfg)
        self.assertEqual(self.plan(json.dumps(rendered, indent=8)).files, {})

    def test_other_file_is_replaced_and_what_it_loses_is_named(self):
        gone = {'description': 'Only here', 'matchPackageNames': ['is-odd'], 'enabled': False}
        result = self.plan({'extends': ['config:recommended', ':dependencyDashboard', *LEGACY], 'timezone': 'Europe/Oslo', 'packageRules': [OWN, gone]})
        self.assertEqual(json.loads(result.files['renovate.json']), renovate.render(self.repo, self.cfg))
        dropped = [d for d in result.details if 'drops' in d]
        self.assertEqual(len(dropped), 3)
        self.assertIn(':dependencyDashboard', dropped[0])
        self.assertIn('setting `timezone`', dropped[1])
        self.assertIn('rule "Only here"', dropped[2])
        self.assertIn('renovate/repos/App.json', dropped[2])

    def test_generated_file_follows_a_change_in_the_rules(self):
        stale = renovate.render(self.repo, self.cfg)
        (self.cfg.root / 'renovate/repos/app.json').write_text(json.dumps({'packageRules': [OWN]}), encoding='utf-8')
        result = self.plan(stale)
        self.assertEqual(json.loads(result.files['renovate.json'])['schedule'], ['weekly'])
        self.assertEqual([d for d in result.details if 'drops' in d and 'schedule' in d], result.details[1:2])

    def test_file_edited_in_its_repo_is_overwritten_and_the_edit_is_named(self):
        edited = renovate.render(self.repo, self.cfg)
        edited['packageRules'] = [*edited['packageRules'], {'matchPackageNames': ['is-odd'], 'enabled': False}]
        result = self.plan(edited)
        self.assertEqual(json.loads(result.files['renovate.json']), renovate.render(self.repo, self.cfg))
        self.assertEqual(len([d for d in result.details if 'is-odd' in d]), 1)

    def test_unreadable_file_is_replaced(self):
        result = self.plan('{ // json5\n}')
        self.assertEqual(json.loads(result.files['renovate.json']), renovate.render(self.repo, self.cfg))

    def test_repo_files_must_name_a_repo(self):
        self.assertEqual(self.cfg.unknown_repos(['APP']), [])
        self.assertEqual(self.cfg.unknown_repos(['Other']), ['renovate/repos/app.json', 'renovate.uses.app'])
        self.cfg.data['renovate']['uses']['app'] = ['npm', 'cargo']
        self.assertEqual(self.cfg.unknown_repos(['App']), ['renovate.uses.app: no rule file cargo.json'])


class ManagedFiles(unittest.TestCase):

    def test_template_is_filled_in_per_repo(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = make_config(pathlib.Path(tmp.name), '''
[[files.managed]]
path = ".github/CODEOWNERS"
template = "templates/CODEOWNERS"
remove = ["CODEOWNERS"]
vars = { owners = "@a @b" }
[files.managed.repo_vars]
lib = { owners = "@a @b @c" }
''', {'templates/CODEOWNERS': '* {owners}\n/docs/ @a # {org}/{repo}\n'})
        for name, owners in (('App', '@a @b'), ('Lib', '@a @b @c')):
            repo = Repo('Org', name, 'main', 'abc', False)
            repo.tree, repo._files = ['CODEOWNERS'], {}
            wanted = f'* {owners}\n/docs/ @a # Org/{name}\n'
            self.assertEqual(files.check(repo, cfg).files, {'.github/CODEOWNERS': wanted, 'CODEOWNERS': None})
            repo.tree, repo._files = ['.github/CODEOWNERS'], {'.github/CODEOWNERS': wanted}
            self.assertFalse(files.check(repo, cfg).drift)
        self.assertEqual(cfg.unknown_repos(['App', 'Lib']), [])
        self.assertEqual(cfg.unknown_repos(['App']), ['repo_vars.lib for .github/CODEOWNERS'])


class TeamAccess(unittest.TestCase):

    def plan(self, repo: Repo, live: list[dict]):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = make_config(pathlib.Path(tmp.name), '''
[[teams.access]]
team = "maintainer"
permission = "maintain"
visibility = "public"
''', {})
        with mock.patch.object(gh, 'api', lambda path, method='GET', body=None, paginate=False: live):
            return teams.check(repo, cfg)

    def test_missing_or_weaker_access_is_raised(self):
        for live, have in (([], 'no access'), ([{'slug': 'Maintainer', 'permission': 'push'}], 'push')):
            change, = self.plan(Repo('Org', 'App', 'main', 'abc', False), live).api
            self.assertEqual((change.summary, change.method, change.endpoint, change.body),
                             (f'team maintainer: {have} -> maintain', 'PUT', 'orgs/Org/teams/maintainer/repos/Org/App', {'permission': 'maintain'}))

    def test_equal_or_stronger_access_and_private_repos_are_left_alone(self):
        for permission in ('maintain', 'admin'):
            self.assertFalse(self.plan(Repo('Org', 'App', 'main', 'abc', False), [{'slug': 'maintainer', 'permission': permission}]).drift)
        self.assertFalse(self.plan(Repo('Org', 'App', 'main', 'abc', True), []).drift)


class OpenPullRequest(unittest.TestCase):
    """The PR branch is always rebuilt as the default branch plus one commit with the whole plan."""

    FILES = {'CODEOWNERS': 'owners'}

    def deliver(self, branch: dict | None, pr: bool = True, behind: int = 0, force_allowed: bool = True):
        """`branch` maps the files the PR branch changes to their content there, None when there is no branch."""
        repo = Repo('Org', 'App', 'main', 'abc', False)
        calls, commits = [], []

        def api(path, method='GET', body=None, paginate=False):
            calls.append((method, path.removeprefix('repos/Org/App/'), body.get('sha') if body else None))
            if '/pulls?' in path:
                return [{'number': 7, 'html_url': 'old-pr'}] if pr else []
            if method == 'GET' and '/git/ref/heads/' in path:
                if path.endswith('-staging') or branch is None:
                    raise gh.GhError(404, 'Not Found')
                return {'object': {'sha': 'branch-head'}}
            if '/compare/' in path:
                return {'behind_by': behind, 'files': [{'filename': name} for name in branch]}
            if method == 'PATCH' and '/git/refs/' in path and not force_allowed:
                raise gh.GhError(422, 'Cannot force-push to this branch')
            return {'html_url': 'new-pr'}

        def commit(repo, name, head, files, title, body):
            commits.append((name, head, files))
            return {'oid': 'new-commit', 'url': 'commit-url'}

        with mock.patch.object(gh, 'api', api), mock.patch.object(apply, '_commit', commit), \
                mock.patch.object(apply, 'read_at', lambda slug, path, ref: (branch or {}).get(path)):
            line = apply.deliver_files(repo, self.FILES, 'body', direct=False)
        writes = [(method, path, sha) for method, path, sha in calls if method != 'GET']
        return line, commits, writes

    def test_first_run_opens_a_pr(self):
        line, commits, writes = self.deliver(None, pr=False)
        self.assertEqual(commits, [(apply.STAGING, 'abc', self.FILES)])
        self.assertEqual(writes, [
            ('POST', 'git/refs', 'abc'),
            ('POST', 'git/refs', 'new-commit'),
            ('DELETE', 'git/refs/heads/chore/org-sync-staging', None),
            ('POST', 'pulls', None),
        ])
        self.assertEqual(line, 'opened new-pr')

    def test_up_to_date_pr_is_left_alone(self):
        line, commits, writes = self.deliver({'CODEOWNERS': 'owners'})
        self.assertEqual((line, commits, writes), ('already proposed in old-pr', [], []))

    def test_pr_is_rebuilt_when_it_proposes_something_else_or_fell_behind(self):
        for branch, behind in (({'CODEOWNERS': 'owners', 'SECURITY.md': 'stub'}, 0), ({'CODEOWNERS': 'old'}, 0), ({'CODEOWNERS': 'owners'}, 2)):
            line, commits, writes = self.deliver(branch, behind=behind)
            # One commit on top of the default branch, and the PR's branch is moved to it.
            self.assertEqual(commits, [(apply.STAGING, 'abc', self.FILES)])
            self.assertEqual(writes, [
                ('POST', 'git/refs', 'abc'),
                ('PATCH', 'git/refs/heads/chore/org-sync', 'new-commit'),
                ('DELETE', 'git/refs/heads/chore/org-sync-staging', None),
                ('PATCH', 'pulls/7', None),
            ])
            self.assertEqual(line, 'updated old-pr')

    def test_branch_is_replaced_where_force_pushes_are_forbidden(self):
        line, _, writes = self.deliver({'CODEOWNERS': 'old'}, force_allowed=False)
        self.assertEqual(writes[2:], [
            ('DELETE', 'git/refs/heads/chore/org-sync', None),
            ('POST', 'git/refs', 'new-commit'),
            ('DELETE', 'git/refs/heads/chore/org-sync-staging', None),
            ('POST', 'pulls', None),
        ])
        self.assertEqual(line, 'opened new-pr')

    def test_leftover_branch_without_a_pr_is_replaced(self):
        line, _, writes = self.deliver({'CODEOWNERS': 'old'}, pr=False)
        self.assertEqual([w[:2] for w in writes][1:3], [('DELETE', 'git/refs/heads/chore/org-sync'), ('POST', 'git/refs')])
        self.assertEqual(line, 'opened new-pr')


class Delivery(unittest.TestCase):

    def deliver(self, direct):
        repo = Repo('Org', 'App', 'main', 'abc', False)
        results = [(BY_NAME['files'], Result(files={'CODEOWNERS': 'x'})), (BY_NAME['renovate'], Result(files={'renovate.json': '{}'}))]
        calls = []
        with mock.patch.object(apply, 'deliver_files', lambda repo, files, body, as_commit: calls.append((sorted(files), as_commit)) or 'ok'):
            apply.apply(repo, results, direct)
        return calls

    def test_renovate_is_committed_directly_and_the_rest_is_proposed(self):
        self.assertEqual(self.deliver(None), [(['renovate.json'], True), (['CODEOWNERS'], False)])

    def test_flags_decide_for_every_check(self):
        self.assertEqual(self.deliver(True), [(['CODEOWNERS', 'renovate.json'], True)])
        self.assertEqual(self.deliver(False), [(['CODEOWNERS', 'renovate.json'], False)])


    def test_api_changes_come_before_the_direct_commit(self):
        from orgsync.model import ApiChange
        repo = Repo('Org', 'App', 'main', 'abc', False)
        results = [(BY_NAME['renovate'], Result(files={'renovate.json': '{}'})),
                   (BY_NAME['rulesets'], Result(api=[ApiChange('update ruleset', 'PUT', 'repos/Org/App/rulesets/1', {})]))]
        calls = []
        with mock.patch.object(apply, 'deliver_files', lambda repo, files, body, as_commit: calls.append('commit') or 'ok'), \
                mock.patch.object(gh, 'api', lambda *a, **k: calls.append('api')):
            apply.apply(repo, results)
        self.assertEqual(calls, ['api', 'commit'])


class Login(unittest.TestCase):

    def login(self, message):
        def fail(*a, **k):
            raise gh.GhError(403, message)
        with mock.patch.object(gh, 'api', fail):
            return gh.current_login()

    def test_only_an_installation_token_counts_as_the_app(self):
        self.assertIsNone(self.login('Resource not accessible by integration (HTTP 403)'))
        with self.assertRaises(gh.GhError):
            self.login('You have exceeded a secondary rate limit (HTTP 403)')

class Merge(unittest.TestCase):

    def test_one_change_set_per_repo(self):
        from orgsync.model import Result
        files, body = apply.merge([
            (BY_NAME['files'], Result(files={'SECURITY.md': 'x'}, details=['add `SECURITY.md`'])),
            (BY_NAME['rulesets'], Result(details=['ignored, no files'])),
            (BY_NAME['community'], Result(files={'CODE_OF_CONDUCT.md': None}, details=['remove it'])),
        ])
        self.assertEqual(files, {'SECURITY.md': 'x', 'CODE_OF_CONDUCT.md': None})
        self.assertEqual(body, '### files\n- add `SECURITY.md`\n\n### community\n- remove it')


class Community(unittest.TestCase):

    def test_snippets_ignore_line_wrapping(self):
        text = 'We acknowledge reports within 3 working\ndays (7 days at most), promise.'
        self.assertEqual(community.missing_snippets(text, ['within 3 working days (7 days at most)', 'nope']), ['nope'])

    def test_security_contact_link(self):
        good = 'blank_issues_enabled: false\ncontact_links:\n  - name: x\n    url: https://github.com/O/R/security/advisories/new\n'
        self.assertTrue(community.has_security_contact(good))
        self.assertTrue(community.has_security_contact(community.CONTACT_LINK))
        self.assertFalse(community.has_security_contact('contact_links:\n  - name: x\n    url: https://discord.gg/x\n'))
        self.assertFalse(community.has_security_contact('blank_issues_enabled: false\n'))


class ReadmeSections(unittest.TestCase):
    SECURITY = ('## Security\n\nReport it privately.\n', [])
    SPONSOR = ('## Sponsor\n\nSponsor us.\n', ['Support', 'Support development!'])
    END = '## Security\n\nReport it privately.\n\n## Sponsor\n\nSponsor us.\n'

    def end(self, text):
        return community.with_sections(text, [self.SECURITY, self.SPONSOR])

    def test_appended_when_missing(self):
        self.assertEqual(self.end('# App\n\nText.\n\n'), '# App\n\nText.\n\n' + self.END)

    def test_existing_ones_are_replaced_and_moved_to_the_end(self):
        text = ('# App\n\n## Support development!\n\nOld.\n\n## Security\n\nOld words.\n\n### Details\n\nmore\n\n'
                '## Supported devices\n\nA list.\n')
        self.assertEqual(self.end(text), '# App\n\n## Supported devices\n\nA list.\n\n' + self.END)

    def test_heading_match_ignores_case_and_code_fences(self):
        text = '# App\n\n```md\n## Security\n```\n\n## SECURITY\n\nOld.\n'
        self.assertEqual(self.end(text), '# App\n\n```md\n## Security\n```\n\n' + self.END)

    def test_already_in_place_is_unchanged(self):
        text = ('# App\n\n' + self.END).replace('\n', '\r\n')
        self.assertEqual(self.end(text), text)

    def test_policy_link_is_the_repo_own_file_where_it_has_one(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = make_config(pathlib.Path(tmp.name), '[[community.readme_sections]]\nsections = [{ template = "t.md" }]\n', {})
        (cfg.root / 't.md').write_text('## Security\n\nSee the [{policy_name}]({policy}).\n', encoding='utf-8')
        org = '[OpenShock security policy](https://github.com/Org/.github/blob/master/SECURITY.md)'
        for tree, path, link in ((['README.md'], 'README.md', org),
                                 (['README.md', 'SECURITY.md'], 'README.md', '[security policy](SECURITY.md)'),
                                 (['profile/README.md', 'SECURITY.md'], 'profile/README.md', org)):
            repo = Repo('Org', 'App', 'main', 'abc', False)
            repo.tree, repo._files = tree, {path: '# App\n'}
            self.assertIn(link, community.check(repo, cfg).files[path])


class CommunityRules(unittest.TestCase):

    def test_removed_files_are_not_checked_for_content(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        cfg = make_config(pathlib.Path(tmp.name), '''
[[community.forbidden_files]]
reason = "inherited"
exclude = ["Own"]
files = ["SECURITY\\\\.md"]
delete = true
[[community.must_not_contain]]
reason = "wrong contact"
files = ["SECURITY\\\\.md"]
pattern = "admin@"
''', {})
        for name, files, notes in (('Plain', {'SECURITY.md': None}, []), ('Own', {}, ['SECURITY.md line 1: wrong contact'])):
            repo = Repo('Org', name, 'main', 'abc', False)
            repo.tree, repo._files = ['SECURITY.md'], {'SECURITY.md': 'mail admin@example.org'}
            result = community.check(repo, cfg)
            self.assertEqual((result.files, result.notes), (files, notes))


class Branches(unittest.TestCase):

    def branch(self, **kw):
        base = {'name': 'feat/x', 'oid': 'a' * 40, 'date': NOW - datetime.timedelta(days=200), 'unmerged': 3, 'prs': []}
        return base | kw

    def verdict(self, section=None, **kw):
        return branches.classify(self.branch(**kw), section or {}, NOW)[0]

    def test_open_pr_is_kept(self):
        self.assertEqual(self.verdict(prs=[{'number': 1, 'state': 'OPEN', 'headRefOid': 'a' * 40}]), 'keep')

    def test_merged_pr_is_deleted(self):
        self.assertEqual(self.verdict(prs=[{'number': 1, 'state': 'MERGED', 'headRefOid': 'a' * 40}]), 'delete')

    def test_commits_after_merge_are_only_reported(self):
        self.assertEqual(self.verdict(prs=[{'number': 1, 'state': 'MERGED', 'headRefOid': 'b' * 40}]), 'report')

    def test_fully_merged_is_deleted(self):
        self.assertEqual(self.verdict(unmerged=0), 'delete')

    def test_stale_unmerged_is_reported_unless_opted_in(self):
        self.assertEqual(self.verdict(), 'report')
        self.assertEqual(self.verdict({'delete_stale_unmerged': True}), 'delete')

    def test_recent_unmerged_is_kept(self):
        self.assertEqual(self.verdict(date=NOW - datetime.timedelta(days=5)), 'keep')


if __name__ == '__main__':
    unittest.main()
