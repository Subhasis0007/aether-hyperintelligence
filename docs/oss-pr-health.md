# OSS PR health report

An independent read-only command for reviewing contributions. It intentionally
does not use the DSPy optimizer's PR creation path and never creates, updates,
comments on, approves, or merges a pull request.

## Run offline

Requires Python 3.10+; no third-party Python packages, GitHub account or network
is needed. The fixture contains **synthetic examples**, not real contributions.

```sh
python scripts/oss_pr_health.py --fixture scripts/fixtures/oss_pr_health.json
python -m unittest discover -s scripts -p 'test_oss_pr_health.py' -v
```

## Inspect real public PRs

With GitHub CLI (`gh`) already installed and authenticated locally:

```sh
python scripts/oss_pr_health.py --author YOUR_LOGIN
python scripts/oss_pr_health.py --author YOUR_LOGIN --exclude-owner YOUR_ORG
python scripts/oss_pr_health.py --author YOUR_LOGIN --created-from 2026-01-01 --created-to 2026-06-30
```

The command uses the existing GitHub CLI authentication, not a separate token,
and explicitly issues GET requests. Output is JSON on stdout; redirect it
locally if desired.

If GitHub CLI authentication is not available, use the explicitly selected
unauthenticated public REST transport:

```sh
python scripts/oss_pr_health.py --public --author YOUR_LOGIN --repo OWNER/REPO
python scripts/oss_pr_health.py --public --author YOUR_LOGIN --created-from 2026-01-01 --created-to 2026-01-31
```

Public mode requires a repository or a creation window of at most 31 days.
It makes GET requests only to `https://api.github.com`, validates pagination
links, disallows redirects, sends no authorization header, and stops on any
access/rate-limit error. It also stops after 30 requests per invocation or
when GitHub reports zero remaining API requests. Narrow the window if needed.
No token is read or stored; GitHub's public quota is typically much smaller
than authenticated quota, and may be shared with other users. Do not rerun
repeatedly on quota errors.

An optional `--repo OWNER/REPO` filter also works in authenticated mode.

The search covers public PRs authored by the requested login, excluding
self-owned repositories. It then inspects PR details and filters out fork and
private base repositories. Pass additional `--exclude-owner` values for
organizations you control. An external public repository is only a proxy for
an upstream contribution; the report cannot establish independent ownership
or the value of a contribution.

For an open PR it retrieves check runs and commit statuses for the **exact head
SHA**, plus reviews and outstanding review requests. Duplicate status contexts
retain their latest result. Decisive reviews for an older commit are identified
separately, not counted as current-head approvals. A changed head/state while
reading causes the report to stop and request a rerun.

## Interpret results conservatively

- Merges are counted only when GitHub's PR details contain `merged_at`.
  Closed without merging and open PRs are different buckets.
- Failure names indicate checks that need investigation; a failed check is
  not proof that contributor code caused it.
- `action_required` indicates authorization/attention, which could require
  maintainer intervention; it is not a contributor-code failure classification.
- No checks, pending checks, cancelled checks, and older-head reviews are not
  evidence of readiness. An approval does not establish maintainer membership.
- Mergeability is GitHub's reported value and can be null. Branch protection,
  required checks, review policies, merge queues and maintainer decisions are
  not fully represented by this report. It does not predict merge timing.

The CLI follows pagination through `gh api --paginate`, decoding consecutive JSON
pages without requiring the newer `--slurp` option. GitHub's search
endpoint is capped at 1,000 results and sometimes returns incomplete results.
Use inclusive UTC creation-date bounds (`--created-from`, `--created-to`, both
optional, YYYY-MM-DD) to define a smaller window. The output records the bounds.
Reports for different non-overlapping windows can be combined independently;
the bounds are not the date a PR was merged.
The command fails without a partial live report if it sees incomplete search,
cap overflow, a GET failure (including rate limits/permissions), or a changed
PR head. Check limits with `gh api rate_limit` when necessary; wait for the
service's reset rather than repeatedly retrying. This is an on-demand report,
not a poller. Live API access has not been exercised in the automated offline
test suite; its request sequence is mocked.

## Fixture format

The fixture is a JSON object with the author, a boolean `complete`, and
`records`. Each record contains a REST PR-detail object (`pr`) and arrays of
REST check runs (`check_runs`), newest-first commit statuses (`statuses`), and
pull request reviews (`reviews`). Statuses are expected to come from the exact
PR-head commit endpoint. A partial snapshot must set `complete: false` and will
produce a marked-incomplete report with exit code 2. Do not place private or
credential-bearing material in fixtures.

Official references: [GitHub Search API](https://docs.github.com/rest/search/search#search-issues-and-pull-requests),
[PR API](https://docs.github.com/rest/pulls/pulls#get-a-pull-request),
[check runs](https://docs.github.com/rest/checks/runs#list-check-runs-for-a-git-reference),
[commit statuses](https://docs.github.com/rest/commits/statuses#list-commit-statuses-for-a-reference),
[PR reviews](https://docs.github.com/rest/pulls/reviews#list-reviews-for-a-pull-request),
and [REST rate limits](https://docs.github.com/rest/using-the-rest-api/rate-limits-for-the-rest-api).
