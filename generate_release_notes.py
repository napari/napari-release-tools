"""Generate the release notes automatically from GitHub pull requests.

We recoment using uv for runing this script.
1. clone the napari/docs repository to read previous contributors and to write the release notes to the correct location.

2. Install the requirements into a virtual environment (PyGitHub and tqdm) with
   ```
   uv sync
   ```
3. Start by creating a GitHub API token. You can do this by going to
GitHub settings -> Developer settings -> Personal access tokens -> Fine-grained tokens.
Create a new token with read-only access to Public repositories;
the token must expire in 365 days or less.

4. Set the token as an environment variable:
On Linux or MacOS:
```
export GH_TOKEN='<your-gh-api-token>'
```
or in Windows cmd:
```
set GH_TOKEN=<your-gh-api-token>
```
or set permanently with Windows PowerShell:
```
[Environment]::SetEnvironmentVariable("GH_TOKEN", "<your-gh-api-token>", "User")
```

5. Run the script:
Then, to include everything set for the a chosen milestone:
```
uv run generate_release_notes.py <milestone> --target-directory=/path/to/docs/release/
```
For example:
```
uv run generate_release_notes.py 0.7.1 --target-directory=../napari-docs/docs/release/
```

The script collects pull requests from all repositories listed in the
`RELEASE_REPOS` whitelist.

To substitute GitHub handles for author names, use the `--correction-file` option:
```
uv run generate_release_notes.py <milestone> --target-directory=/path/to/docs/release/ --correction-file /path/to/name_corrections.yaml
```

The default correction file is `name_corrections.yaml` in the same directory as this script, so the argument is not needed.

By default the script is caching GitHub API requests to speed
up execution and reduce the number of requests to the GitHub API.
It means that if you edit some PR titles or labels, you may not see
the changes in the generated release notes until the cache expires (after 1h by default).

Cache is used to avoid hitting GitHub API rate limits, which can be a
problem when generating release notes for a large number of pull requests.

Script can be run with the `--no-cache` option to disable caching of GitHub API requests.

To clean the cache, you can delete the `github_cache` directory in the current working directory.

There is a known problem with using cache on conda environments, because
we use threads to speed up the execution, and
access to sqlite database used by cache is not thread-safe.
Even if we use `filesystem` backend for cache, it still uses sqlite database under the hood.

Hoever, when using `uv` it works and speeds up the execution significantly, so we recommend using `uv` for running this script.


References:
- https://github.com/scikit-image/scikit-image/blob/main/tools/generate_release_notes.py
- https://github.com/scikit-image/scikit-image/issues/3404
- https://github.com/scikit-image/scikit-image/issues/3405
"""

import argparse
import functools
import re
import sys
from concurrent.futures import ThreadPoolExecutor
from enum import StrEnum
from pathlib import Path
from typing import NamedTuple

from github.PullRequest import PullRequest
from packaging.version import InvalidVersion
from packaging.version import parse as parse_version
from tqdm import tqdm

from release_utils import (
    BOT_LIST,
    GH,
    GH_USER,
    REPO_DIR_NAME,
    get_correction_dict,
    get_corrections_from_citation_cff,
    get_milestone,
    get_repo,
    iter_pull_request,
    setup_cache,
)

LOCAL_DIR = Path(__file__).parent

# repos in the napari org included in the release notes
MAIN_REPO = 'napari'
RELEASE_REPOS = (
    MAIN_REPO,
    'docs',
    'packaging',
    'npe2',
    'bermuda',
    'napari-resources',
)
OTHER_SECTION = 'Other Pull Requests'
AUTOMATED_SECTION = 'Automated'

PR_REGEXP = re.compile(r'(?P<user>[\w-]+)/(?P<repo>[\w-]+)#(?P<pr>\d+)')


class PRInfo(NamedTuple):
    user: str
    repo: str
    pr: int

    def to_str(self):
        return f'{self.user}/{self.repo}#{self.pr}'


class ReleaseType(StrEnum):
    MACRO = 'major'
    MESO = 'meso'
    MICRO = 'micro'
    BUGFIX = 'bugfix'


def parse_pr_num(pr_num):
    if match := PR_REGEXP.match(pr_num):
        return PRInfo(
            match.group('user'), match.group('repo'), int(match.group('pr'))
        )
    try:
        return int(pr_num)
    except ValueError:
        raise argparse.ArgumentTypeError(f'{pr_num} is not a valid PR number.')


parser = argparse.ArgumentParser(usage=__doc__)
parser.add_argument('tag', help='The tag that will be released, e.g. 0.6.2')
parser.add_argument('--target-directory', type=Path, default=None)
parser.add_argument(
    '--correction-file',
    help='The file with the corrections',
    default=LOCAL_DIR / 'name_corrections.yaml',
)
parser.add_argument(
    '--with-pr',
    help='Include PR numbers for not merged PRs',
    type=parse_pr_num,
    default=None,
    nargs='+',
)
parser.add_argument(
    '--only-merged',
    help='Only include merged PRs, excluding open ones.',
    action='store_const',
    const='is:merged',
    default='',
    dest='merged',
)
parser.add_argument(
    '--no-cache',
    help='Disable caching of GitHub API requests. This may lead to slower execution and more requests to the GitHub API, but ensures that you are getting the most up-to-date information.',
    action='store_true',
)

parser.add_argument(
    '--release-type',
    help='The type of the release (e.g., major, minor, patch)',
    default=None,
    type=ReleaseType,
)

args = parser.parse_args()


VERSION = parse_version(args.tag)

args.milestone = VERSION.base_version

if not args.no_cache:
    setup_cache()
repo = get_repo()
correction_dict = get_correction_dict(
    args.correction_file
) | get_corrections_from_citation_cff(
    LOCAL_DIR / REPO_DIR_NAME / 'CITATION.cff'
)


def add_to_users(users_dkt, new_user):
    if new_user.login in users_dkt:
        # reduce obsolete requests to GitHub API
        return
    if new_user.login in correction_dict:
        users_dkt[new_user.login] = correction_dict[new_user.login]
    elif new_user.name is None:
        users_dkt[new_user.login] = new_user.login
    else:
        users_dkt[new_user.login] = new_user.name


contributors: dict[str, dict[str, set[str]]] = {
    repo: {'authors': set(), 'committers': set(), 'reviewers': set()}
    for repo in RELEASE_REPOS
}

users = {}

non_merged_pr = []

highlights: dict[str, dict[PRInfo, dict[str, str]]] = {
    'Highlights': {},
    'Breaking Changes': {},
    'New Features': {},
    'Improvements': {},
    'Examples': {},
    'Performance': {},
    'Bug Fixes': {},
    'API Changes': {},
    'Deprecations': {},
    'Build Tools': {},
    'Documentation': {},
    OTHER_SECTION: {},
    AUTOMATED_SECTION: {},
}

label_to_section = {
    'bug': 'Bug Fixes',
    'bugfix': 'Bug Fixes',
    'feature': 'New Features',
    'api': 'API Changes',
    'highlight': 'Highlights',
    'performance': 'Performance',
    'enhancement': 'Improvements',
    'deprecation': 'Deprecations',
    'dependencies': 'Build Tools',
    'documentation': 'Documentation',
    'example': 'Examples',
    'release:breaking change': 'Breaking Changes',
}

section_to_label: dict[str, list[str]] = {}
for label, section in label_to_section.items():
    section_to_label.setdefault(section, []).append(label)


# label -> section mapping for PRs of each repo. The 'None' key is the
# fallback section for PRs without any of the listed labels.
default_label_to_section = {
    **label_to_section,
    None: OTHER_SECTION,
}
repo_label_to_section = {
    repo: default_label_to_section for repo in RELEASE_REPOS
}
repo_label_to_section['docs'] = {
    'highlight': 'Highlights',
    'maintenance': OTHER_SECTION,
    None: 'Documentation',
}


def _check_if_closed_but_not_merged(pull: PullRequest) -> bool:
    """This check is performed on non merged PRs to see if they are closed but not merged.

    If so, a warning is printed to stderr."""
    is_merged = pull.raw_data.get('merged')
    if is_merged is None:
        is_merged = pull.merged

    if is_merged:
        return False

    if pull.raw_data.get('state') == 'closed':
        print(
            f'Warning: PR {pull.number} in {pull.base.repo.full_name} is closed but not merged. It will be ignored in the release notes.',
            file=sys.stderr,
        )
        return True

    non_merged_pr.append(pull)
    return False


def parse_pull(repo_name: str, pull: PullRequest) -> None:
    repo_contributors = contributors.setdefault(
        repo_name,
        {'authors': set(), 'committers': set(), 'reviewers': set()},
    )

    if _check_if_closed_but_not_merged(pull):
        return

    if pull.user is None or pull.user.login in BOT_LIST:
        # pull requests opened by bots are hidden in a collapsed section.
        highlights[AUTOMATED_SECTION][
            PRInfo(user=GH_USER, repo=repo_name, pr=pull.number)
        ] = {'summary': pull.title, 'repo': repo_name}
        return

    if pull.merged_by is not None:
        add_to_users(users, pull.merged_by)
        repo_contributors['committers'].add(pull.merged_by.login)
    if pull.user is not None:
        add_to_users(users, pull.user)
        repo_contributors['authors'].add(pull.user.login)

    for review in pull.get_reviews():
        if review.user is not None:
            add_to_users(users, review.user)
            repo_contributors['reviewers'].add(review.user.login)

    # put the PR in the correct section based on label
    pr_labels = {label.name.lower() for label in pull.labels}
    label_map = repo_label_to_section.get(repo_name, default_label_to_section)
    sections = {
        section for label, section in label_map.items() if label in pr_labels
    }
    if not sections:
        sections.add(label_map[None])

    for section in sections:
        highlights.setdefault(section, {})[
            PRInfo(user=GH_USER, repo=repo_name, pr=pull.number)
        ] = {'summary': pull.title, 'repo': repo_name}


def check_milestones() -> None:
    """Warn about PRs milestoned for a version later than the released one."""
    later_merged = []
    later_closed = []
    for repo in RELEASE_REPOS:
        for milestone in get_repo(GH_USER, repo).get_milestones(state='all'):
            try:
                milestone_version = parse_version(milestone.title).release
            except InvalidVersion:
                continue
            if milestone_version <= VERSION.release:
                continue

            for pull in iter_pull_request(
                f'milestone:"{milestone.title}" is:merged', repo=repo
            ):
                later_merged.append(
                    f'{GH_USER}/{repo}#{pull.number} - {pull.title} '
                    f'{pull.html_url} (milestone: {milestone.title})'
                )
            for pull in iter_pull_request(
                f'milestone:"{milestone.title}" is:closed is:unmerged',
                repo=repo,
            ):
                later_closed.append(
                    f'{GH_USER}/{repo}#{pull.number} - {pull.title} '
                    f'{pull.html_url} (milestone: {milestone.title})'
                )

    if later_merged:
        print('#' * 50, file=sys.stderr)
        print(
            f'There are {len(later_merged)} PRs already merged with a milestone '
            f'later than {args.milestone}:',
            file=sys.stderr,
        )
        print('\n'.join(later_merged), file=sys.stderr)
    if later_closed:
        print('#' * 50, file=sys.stderr)
        print(
            f'There are {len(later_closed)} closed (not merged) PRs with a '
            f'milestone later than {args.milestone}:',
            file=sys.stderr,
        )
        print('\n'.join(later_closed), file=sys.stderr)


pulls_to_parse = list(
    iter_pull_request(
        f'milestone:{args.milestone} {args.merged}', repo=MAIN_REPO
    )
)


pulls_by_repo: dict[str, list[PullRequest]] = {MAIN_REPO: pulls_to_parse}
for repo in RELEASE_REPOS[1:]:
    pulls_by_repo[repo] = list(
        iter_pull_request(
            f'milestone:{args.milestone} {args.merged}', repo=repo
        )
    )

if args.with_pr is not None:
    for pr_num in args.with_pr:
        if isinstance(pr_num, int):
            repo_name, pr_number = MAIN_REPO, pr_num
        else:
            repo_name, pr_number = pr_num.repo, pr_num.pr
        pulls_by_repo.setdefault(repo_name, []).append(
            get_repo(GH_USER, repo_name).get_pull(pr_number)
        )

for repo_name, pulls in pulls_by_repo.items():
    with ThreadPoolExecutor(max_workers=10) as executor:
        list(
            tqdm(
                executor.map(functools.partial(parse_pull, repo_name), pulls),
                desc=f'{GH_USER}/{repo_name} parse',
                total=len(pulls),
            )
        )

check_milestones()


# remove these bots.
for repo_contributors in contributors.values():
    for members in repo_contributors.values():
        members -= BOT_LIST

GITHUB_PR_LINK_PATTERN = re.compile(
    GH + r'/(?P<owner>[\w-]+)/(?P<repo>[\w-]+)/pull/(?P<number>\d+)'
)  # pattern for GitHub PR link
USER_NAME_PATTERN = re.compile(r'@([\w-]+)')
AUTHOR_SECTION_RE = re.compile(
    r'^##\s+\d+\s+authors added to this release \(alphabetical\)\s*\n(?P<body>.*?)(?=^##\s+|\Z)',
    re.M | re.S | re.I,
)
REVIEWER_SECTION_RE = re.compile(
    r'^##\s+\d+\s+reviewers added to this release \(alphabetical\)\s*\n(?P<body>.*?)(?=^##\s+|\Z)',
    re.M | re.S | re.I,
)
AUTHOR_LINE_RE = re.compile(r'- .*? - @([\w-]+)')

old_contributors = set()
old_reviewers = set()
if args.target_directory is None:
    file_handle = sys.stdout
else:
    res_file_name = f'release_{args.milestone.replace(".", "_")}.md'
    file_handle = open(
        args.target_directory / res_file_name, 'w', encoding='utf-8'
    )

    for file_path in args.target_directory.glob('release_*.md'):
        if file_path.name == res_file_name:
            continue

        text = file_path.read_text(encoding='utf-8')
        match = AUTHOR_SECTION_RE.search(text)
        if match:
            section_text = match.group('body')
            old_contributors.update(AUTHOR_LINE_RE.findall(section_text))

        match = REVIEWER_SECTION_RE.search(text)
        if match:
            section_text = match.group('body')
            old_reviewers.update(AUTHOR_LINE_RE.findall(section_text))

# Now generate the release notes
title = f'# napari {args.milestone}'
print(title, file=file_handle)

notes_dir = LOCAL_DIR / 'additional_notes' / args.milestone
if not notes_dir.glob('*.md'):
    print(
        'There is no prepared sections in the additional_notes directory.',
        file=sys.stderr,
    )

milestone_obj = get_milestone(args.milestone)

# prerelease includes alpha and rc versions
if VERSION.is_prerelease:
    print(
        f'⚠️ *Note: these release notes are still in draft while {VERSION} is in prerelease testing.* ⚠️',
        file=file_handle,
    )
print('', file=file_handle)
print(f'*{milestone_obj.due_on.strftime("%a, %b %d, %Y")}*', file=file_handle)
print('', file=file_handle)

if (fn := notes_dir / 'header.md').exists():
    intro = fn.open(encoding='utf-8').read()
else:
    intro = f"""We're happy to announce the release of napari {args.milestone}!
napari is a fast, interactive, multi-dimensional image viewer for Python.
It's designed for browsing, annotating, and analyzing large multi-dimensional
images. It's built on top of Qt (for the GUI), vispy (for performant GPU-based
rendering), and the scientific Python stack (numpy, scipy).

For more information, examples, and documentation, please visit our website,
https://napari.org.
"""

print(intro, file=file_handle)


def detect_effver_type(milestone, release_type=None) -> ReleaseType:
    """Detect if this is a MACRO, MESO, or MICRO release based on version number."""
    # Remove any pre-release suffixes (like 0.6.0rc1 -> 0.6.0)
    if release_type is not None:
        return release_type

    clean_version = milestone.split('rc')[0].split('a')[0].split('b')[0]
    parts = clean_version.split('.')
    vinfo = int(parts[0]), int(parts[1]), int(parts[2])
    match vinfo:
        case 0, _, 0:
            return ReleaseType.MACRO
        case 0, _, _:
            return ReleaseType.MESO
        case _, 0, 0:
            return ReleaseType.MACRO
        case _, _, 0:
            return ReleaseType.MESO
        case _:
            return ReleaseType.MICRO


effver_type = detect_effver_type(
    args.milestone, release_type=args.release_type
)

effver_info = {
    ReleaseType.MACRO: 'this is a **Macro** release containing awesome new features, but may require dedication of some significant time when upgrading projects to use this version.',
    ReleaseType.MESO: 'this is a **Meso** release containing awesome new features, but some effort may be needed when updating previous projects to use this version.',
    ReleaseType.MICRO: 'this is a **Micro** release containing awesome new features that are expected to be adoptable with no additional effort.',
    ReleaseType.BUGFIX: 'this is a **Micro** release containing bug fixes, so we encourage upgrading.',
}
effver_info = f"""napari follows [EffVer (Intended Effort Versioning)](https://effver.org/); {effver_info.get(effver_type)}
"""

mentioned_pr_outside_sections = []

automated_prs = highlights.pop(AUTOMATED_SECTION, {})

print(effver_info, file=file_handle)

for section, pull_request_dicts in highlights.items():
    section_path = (
        LOCAL_DIR
        / 'additional_notes'
        / args.milestone
        / f'{section.lower().replace(" ", "_")}.md'
    )

    if not section_path.exists() and not pull_request_dicts:
        continue

    print(f'## {section}\n', file=file_handle)

    mentioned_pr = set()
    if section_path.exists():
        with section_path.open(encoding='utf-8') as f:
            text = f.read()
        for owner, repo, pr_number in GITHUB_PR_LINK_PATTERN.findall(text):
            pr_info = PRInfo(user=owner, repo=repo, pr=int(pr_number))
            if pr_info not in pull_request_dicts:
                # raise ValueError(
                #     f'PR {pr_info} in {section_path} is not in the list of pull requests for this release.'
                # )
                mentioned_pr_outside_sections.append((pr_info, section))

            mentioned_pr.add(pr_info)
        print(text, file=file_handle)
        print('', file=file_handle)

    for pr_info, pull_request_info in sorted(
        pull_request_dicts.items(), key=lambda x: x[0]
    ):
        if (
            PRInfo(user=GH_USER, repo=pull_request_info['repo'], pr=pr_info.pr)
            in mentioned_pr
        ):
            continue
        repo_str = pull_request_info['repo']
        repo_prefix = repo_str if repo_str != MAIN_REPO else ''
        print(
            f'- {pull_request_info["summary"]} ([{repo_prefix}#{pr_info.pr}]'
            f'(https://{GH}/{GH_USER}/{repo_str}/pull/{pr_info.pr}))',
            file=file_handle,
        )
    print('', file=file_handle)

if automated_prs:
    print(f'## {AUTOMATED_SECTION}\n', file=file_handle)
    summary = (
        f'{len(automated_prs)} automated pull requests'
        if len(automated_prs) > 1
        else 'one automated pull request'
    )
    print(
        f'<details>\n<summary>{summary}</summary>\n',
        file=file_handle,
    )
    for pr_info, pull_request_info in sorted(
        automated_prs.items(), key=lambda x: x[0]
    ):
        repo_str = pull_request_info['repo']
        repo_prefix = repo_str if repo_str != MAIN_REPO else ''
        print(
            f'- {pull_request_info["summary"]} ([{repo_prefix}#{pr_info.pr}]'
            f'(https://{GH}/{GH_USER}/{repo_str}/pull/{pr_info.pr}))',
            file=file_handle,
        )
    print('\n</details>\n', file=file_handle)


for section_name, old_contributor_set in (
    ('authors', old_contributors),
    ('reviewers', old_reviewers),
):
    print('', file=file_handle)
    contributor_set = set()
    for repo in RELEASE_REPOS:
        contributor_set |= contributors[repo][section_name]
    if None in contributor_set:
        contributor_set.remove(None)
    committer_str = (
        f'## {len(contributor_set)} {section_name} added to this '
        'release (alphabetical)'
    )
    print(committer_str, file=file_handle)
    print('', file=file_handle)
    print('(+) denotes first-time contributors 🥳', file=file_handle)
    print('', file=file_handle)

    for c in sorted(contributor_set, key=lambda x: users[x].lower()):
        contributed_to = [
            repo
            for repo in RELEASE_REPOS
            if c in contributors[repo][section_name]
        ]
        first_repo_name = contributed_to[0]
        other_repo_links = ''.join(
            f' ([{repo.removeprefix("napari-")}]'
            f'(https://{GH}/{GH_USER}/{repo}/commits?author={c}))'
            for repo in contributed_to[1:]
        )

        first = ' +' if c not in old_contributor_set else ''
        commit_link = (
            f'https://{GH}/{GH_USER}/{first_repo_name}/commits?author={c}'
        )
        print(
            f'- [{users[c]}]({commit_link}){other_repo_links} - @{c}{first}',
            file=file_handle,
        )

if args.target_directory:
    toc_path = args.target_directory.parent / '_toc.yml'
    with open(toc_path) as f:
        toc = f.read()
    # add new notes to release
    new_version = args.milestone.replace('.', '_')
    if not re.search(rf'release_{new_version}', toc):
        toc = re.sub(
            r'(\s+- file: release/release)(.*)',
            rf'\1_{new_version}\1\2',
            toc,
            count=1,
        )
        with open(toc_path, 'w') as f:
            toc = f.write(toc)

if non_merged_pr:
    if len(non_merged_pr) == 1:
        pr = non_merged_pr[0]
        print(
            f"There is on unmerged PR ({pr.number} {pr.title} - {pr.html_url}). If it is release notes PR it's fine.",
            file=sys.stderr,
        )

    else:
        pr_info = [
            f'{pr.base.repo.full_name}#{pr.number} - {pr.title} {pr.html_url}'
            for pr in non_merged_pr
        ]
        print('#' * 50, file=sys.stderr)
        print(f'There are {len(non_merged_pr)} unmerged PRs:', file=sys.stderr)
        print('\n'.join(pr_info), file=sys.stderr)

if mentioned_pr_outside_sections:
    print(
        f'There are {len(mentioned_pr_outside_sections)} PRs mentioned in the release notes that do not have labels matching the sections:',
        file=sys.stderr,
    )
    for pr_info, section in mentioned_pr_outside_sections:
        section_labels = ', '.join(section_to_label[section])
        if len(section_to_label[section]) > 1:
            section_labels = f'one of the labels: {section_labels}'
        else:
            section_labels = f'the label: {section_labels}'

        file_name = f'{section.lower().replace(" ", "_")}.md'
        print(
            f'PR {pr_info.to_str()} in {file_name} does not have {section_labels} so should not be in this section. Please check its labels.',
            file=sys.stderr,
        )
