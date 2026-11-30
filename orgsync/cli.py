"""Command line entry point: `plan` shows drift, `apply` fixes it."""

import argparse
import difflib
import pathlib
import sys
from concurrent.futures import ThreadPoolExecutor

from . import gh
from .apply import apply
from .checks import BY_NAME, CHECKS, Check, run
from .checks.rulesets import import_missing
from .config import Config, ConfigError
from .model import Repo, Result, list_repos, load_tree

# A full plan needs a few hundred requests, do not start one that cannot finish.
MIN_BUDGET = 1000

Plan = list[tuple[Repo, list[tuple[Check, Result]]]]


def _describe(error: Exception) -> str:
    return error.message if isinstance(error, gh.GhError) else f'{type(error).__name__}: {error}'


def build_plan(cfg: Config, checks: list[Check], only: list[str], skip: list[str], jobs: int) -> Plan:
    everything = list_repos(cfg.org)
    unknown = cfg.unknown_repos([r.name for r in everything])
    if unknown:
        raise ConfigError('these name no active repo in the org: ' + ', '.join(unknown))
    repos = [r for r in everything if r.name.lower() not in cfg.exclude]
    if only:
        wanted = {r.lower() for r in only}
        repos = [r for r in repos if r.name.lower() in wanted]
    skipped = {r.lower() for r in skip}
    repos = [r for r in repos if r.name.lower() not in skipped]

    def examine(repo: Repo) -> list[tuple[Check, Result]]:
        # One repo that cannot be read or checked must not take the whole run down with it.
        try:
            load_tree(repo)
        except Exception as e:
            return [(checks[0], Result(notes=[f'could not read the file tree, nothing was checked: {_describe(e)}']))]
        results = []
        for check in checks:
            try:
                result = run(check.name, repo, cfg)
            except Exception as e:
                result = Result(notes=[f'check failed: {_describe(e)}'])
            if repo.truncated:
                result.notes.append('file tree was truncated by GitHub, results may be incomplete')
            results.append((check, result))
        return results

    with ThreadPoolExecutor(max_workers=jobs) as pool:
        return list(zip(repos, pool.map(examine, repos)))


def import_rulesets(cfg: Config, only: list[str], skip: list[str]) -> int:
    """Copies rulesets that only exist on GitHub into rulesets/repos/, changing nothing on GitHub."""
    wanted, skipped = {r.lower() for r in only}, {r.lower() for r in skip}
    count = 0
    for repo in list_repos(cfg.org):
        name = repo.name.lower()
        if name in cfg.exclude or name in skipped or (wanted and name not in wanted) or repo.private:
            continue
        for path in import_missing(repo, cfg):
            print(f'wrote {path}')
            count += 1
    print(f'{count} ruleset(s) imported')
    return 0


def print_plan(plan: Plan, show_diff: bool) -> tuple[int, int]:
    changes = notes = 0
    for repo, results in plan:
        lines = []
        for check, result in results:
            for path, content in result.files.items():
                lines.append(f'  [{check.name}] {"delete" if content is None else "write"} {path}')
                if show_diff:
                    before = (repo.read(path) or '').splitlines()
                    after = (content or '').splitlines()
                    lines += [f'      {d}' for d in difflib.unified_diff(before, after, 'current', 'desired', lineterm='', n=2)]
            lines += [f'  [{check.name}]   {d}' for d in result.details]
            lines += [f'  [{check.name}] {c.summary}' for c in result.api]
            lines += [f'  [{check.name}] ! {n}' for n in result.notes]
            changes += len(result.files) + len(result.api)
            notes += len(result.notes)
        if lines:
            print(f'\n== {repo.name}{" (private)" if repo.private else ""}')
            print('\n'.join(lines))
    print(f'\n{changes} change(s) to apply, {notes} note(s) needing a human, {len(plan)} repo(s) checked')
    return changes, notes


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog='orgsync', description='Keep every repo in a GitHub org in the same state.')
    parser.add_argument('command', choices=['plan', 'apply', 'import-rulesets'])
    parser.add_argument('--config', default='org.toml', type=pathlib.Path)
    parser.add_argument('--only', nargs='+', default=[], metavar='REPO', help='limit to these repos')
    parser.add_argument('--skip', nargs='+', default=[], metavar='REPO', help='leave these repos out')
    parser.add_argument('--check', nargs='+', default=[], choices=list(BY_NAME), help='run only these checks')
    parser.add_argument('--diff', action='store_true', help='show file diffs in the plan')
    how = parser.add_mutually_exclusive_group()
    how.add_argument('--direct', action='store_true', help='commit every file change to the default branch')
    how.add_argument('--pr', action='store_true', help='open a pull request for every file change, also those committed directly by default')
    parser.add_argument('--yes', action='store_true', help='apply without asking')
    parser.add_argument('--jobs', type=int, default=8)
    args = parser.parse_args(argv)

    cfg = Config(args.config)
    if args.check:
        checks = [c for c in CHECKS if c.name in args.check]
    else:
        # Destructive checks are still planned, so their findings stay visible.
        checks = list(CHECKS)

    if args.command == 'import-rulesets':
        return import_rulesets(cfg, args.only, args.skip)

    before = gh.rate_limits()
    low = [f'{name} {before[name]["remaining"]}' for name in ('core', 'graphql') if before[name]['remaining'] < MIN_BUDGET]
    if low:
        print(f'not enough API budget left this hour ({", ".join(low)}), try again later')
        return 2
    try:
        plan = build_plan(cfg, checks, args.only, args.skip, args.jobs)
    except ConfigError as e:
        print(f'refusing to run, {e}')
        return 2
    print_plan(plan, args.diff)
    after = gh.rate_limits()
    print('API budget: ' + ', '.join(
        f'{name} used {max(0, before[name]["remaining"] - after[name]["remaining"])}, {after[name]["remaining"]} of {after[name]["limit"]} left'
        for name in ('core', 'graphql')))
    # Destructive checks only count, and are only applied, when named with --check.
    held_back = [c.name for c in checks if c.destructive and c.name not in args.check]
    todo = [(repo, [(c, r) for c, r in results if r.drift and c.name not in held_back]) for repo, results in plan]
    todo = [(repo, results) for repo, results in todo if results]
    if args.command == 'plan':
        return 1 if todo else 0

    if held_back:
        print(f'not applying {", ".join(held_back)}: destructive, name it with --check to apply')
    login = gh.current_login()
    if login is None and cfg.bot_app:
        login = 'the GitHub App'
    elif cfg.bot_account and login != cfg.bot_account:
        print(f'gh is logged in as {login}, expected {cfg.bot_account}: run `gh auth switch -u {cfg.bot_account}` first')
        return 2
    if not args.yes:
        straight = ', '.join(c.name for c in checks if c.direct)
        mode = ('one direct commit per repo' if args.direct else 'one pull request per repo' if args.pr or not straight
                else f'{straight} committed to the default branch, the rest as one pull request per repo')
        try:
            answer = input(f'apply to {len(todo)} repo(s) as {login}, file changes as {mode}? [y/N] ')
        except EOFError:
            print('\nnothing to answer the question, pass --yes to apply without asking')
            return 2
        if answer.strip().lower() != 'y':
            print('aborted')
            return 1

    failed = False
    for repo, results in todo:
        for line in apply(repo, results, True if args.direct else False if args.pr else None):
            failed |= line.startswith('FAILED')
            print(f'{repo.name}: {line}')
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
