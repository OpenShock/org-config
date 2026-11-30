"""Team access: a team named in CODEOWNERS is ignored where it cannot write, so its access is kept up here."""

from .. import gh
from ..config import Config, applies
from ..model import ApiChange, Repo, Result

# GitHub's repository roles, weakest first. Access is only ever raised, never lowered.
RANK = ['pull', 'triage', 'push', 'maintain', 'admin']


def check(repo: Repo, cfg: Config) -> Result:
    result = Result()
    rules = [r for r in cfg.section('teams').get('access', []) if applies(repo, r)]
    if not rules:
        return result
    live = {t['slug'].lower(): t.get('permission', 'pull') for t in gh.api(f'repos/{repo.slug}/teams', paginate=True)}
    for rule in rules:
        team, want = rule['team'], rule['permission']
        have = live.get(team.lower())
        if have is not None and RANK.index(have) >= RANK.index(want):
            continue
        result.api.append(ApiChange(
            f'team {team}: {have or "no access"} -> {want}',
            'PUT', f'orgs/{cfg.org}/teams/{team}/repos/{repo.slug}', {'permission': want},
        ))
    return result
