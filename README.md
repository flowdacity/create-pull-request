# Create pull request

[![CI](https://github.com/flowdacity/create-pull-request/actions/workflows/ci.yml/badge.svg)](https://github.com/flowdacity/create-pull-request/actions/workflows/ci.yml)

A composite GitHub Action that commits the changes in the working tree to one
fixed branch and keeps a single pull request for it up to date, instead of
opening a new pull request for every change. It uses only `bash`, `git`, `jq` and
the `gh` CLI, which are preinstalled on GitHub-hosted runners.

## Usage

```yaml
name: Bump something

on:
  schedule:
    - cron: "0 6 * * 1"
  workflow_dispatch:

permissions: {}

# Two runs must not work on the same branch at the same time
concurrency:
  group: ${{ github.workflow }}

jobs:
  bump:
    runs-on: ubuntu-latest
    permissions:
      contents: write
      pull-requests: write
    steps:
      - uses: actions/checkout@v7
        with:
          persist-credentials: false

      - name: Change a file
        run: echo "2.0.0" > VERSION

      - name: Create pull request
        id: pr
        uses: flowdacity/create-pull-request@v1 # better: pin a commit SHA
        with:
          github-token: ${{ secrets.GITHUB_TOKEN }}
          branch: bot/bump-version
          title: "Bump to 2.0.0"
          body: "Bumps the version to 2.0.0."
          labels: dependencies

      - name: Show result
        env:
          RESULT: ${{ steps.pr.outputs.result }}
          URL: ${{ steps.pr.outputs.pull-request-url }}
        run: echo "${RESULT} ${URL}"
```

Run the action on every check, not only when something has changed. That is how
it closes a pull request that is no longer needed.

### Requirements

- The job has checked out the base branch at the root of the workspace. A shallow
  checkout is enough.
- The token has `contents: write` and `pull-requests: write`.
- For the default `GITHUB_TOKEN`, the repository setting **Settings → Actions →
  General → Allow GitHub Actions to create and approve pull requests** is enabled.
- One call per job. Afterwards the workspace may be on the branch of the pull
  request, so use a matrix for several pull requests.

### Which token to use

Pull requests opened with the default `GITHUB_TOKEN` do not trigger other
workflows, so CI does not run on them. Pass a GitHub App token (preferred) or a
personal access token if it has to.

For a GitHub App token, set `commit-user-name` to `<app-slug>[bot]`. The action
needs it to recognise its own pull requests, because such a token cannot tell
which account it belongs to:

```yaml
      - uses: actions/create-github-app-token@v3
        id: app-token
        with:
          client-id: ${{ vars.APP_CLIENT_ID }}
          private-key: ${{ secrets.APP_PRIVATE_KEY }}

      - uses: flowdacity/create-pull-request@v1
        with:
          github-token: ${{ steps.app-token.outputs.token }}
          commit-user-name: ${{ steps.app-token.outputs.app-slug }}[bot]
          branch: bot/bump-version
          title: "Bump to 2.0.0"
```

## Inputs

| Input | Required | Default | Description |
|---|---|---|---|
| `github-token` | yes | | Token that can push the branch and create, edit and close pull requests in this repository. |
| `branch` | yes | | The one branch the pull request is made from; the same on every run, so do not put a version in it. Overwritten on every change. It must not be a prefix of other branches (`a/b` cannot exist next to `a/b/c`). |
| `title` | yes | | Title of the pull request. Updated on every change. |
| `body` | no | `""` | Body of the pull request. The changed lines of each file are appended. Updated on every change. |
| `files` | no | all tracked changes | Files to commit, one per line. Only these are committed. New files have to be listed here or staged with `git add`. |
| `commit-message` | no | the title | Commit message. |
| `base-branch` | no | `github.ref_name` | Branch the pull request targets. |
| `labels` | no | `""` | Comma-separated labels added when the pull request is created. GitHub creates labels that do not exist, if the token may do that. |
| `commit-user-name` | no | `github-actions[bot]` | Login of the account the commit is attributed to. Should be the account the token belongs to. |
| `commit-user-id` | no | looked up | Numeric user ID of that account, used for the commit email `<id>+<login>@users.noreply.github.com`, which links the commit to the account. |

## Outputs

| Output | Description |
|---|---|
| `result` | What the run did, see below. |
| `created` | `true` if this run created a pull request, otherwise `false`. |
| `pull-request-url` | URL of the pull request that was created, updated, closed or left as it is (empty if there is none, or if the result was declined). |

| `result` | Meaning |
|---|---|
| `created` | A pull request was opened. |
| `updated` | The open pull request was updated. |
| `unchanged` | The open pull request already has this result. |
| `declined` | Somebody closed the last pull request with this result without merging it. |
| `closed` | There is nothing to change any more, so the open pull request was closed. |
| `up-to-date` | There is nothing to change, and nothing to close. |

`result` is empty if the action failed.

## Behaviour

- **One pull request per branch.** When the result changes, the branch is
  force-pushed and the title and body of the open pull request are updated.
- **No needless pushes.** Nothing is pushed if the open pull request already has
  the result, so CI does not run again on every scheduled run. If the base branch
  has changed the same files, the branch is rebuilt so that it does not conflict.
  Your edits of the title and body stay until the result changes.
- **Obsolete pull requests are closed** with a comment, and their branch is
  deleted, once the working tree has no changes. Just before pushing, the newest
  commit of the base branch is checked too, in case it got the result while the
  run was working.
- **Declined results are not offered again.** If somebody else closed the last
  pull request without merging it, the same change is not proposed again, also
  if the files have changed elsewhere in the meantime. A different change opens a
  new pull request. To get a declined change after all, reopen its pull request.
- **Commits by others are never overwritten.** If the branch has a commit by
  somebody other than the commit user, the action fails instead of pushing.
  An obsolete pull request with such commits is left open with a warning. Merge
  commits (the "Update branch" button) do not count, so conflicts that somebody
  resolved in one are resolved again by rebuilding the branch. Every push uses
  `--force-with-lease` against the commit the run has seen.
- **Pull requests by others are not touched.** The action fails if the open pull
  request of the branch belongs to another account. Those of forks are ignored.
- **The token stays secret.** git reads it from the environment through a
  credential helper. It never appears in a command line, a URL or the log. It is
  also used if the checkout has persisted other credentials.
- **Long results are shortened.** If the changed lines do not fit into the pull
  request (GitHub allows 65536 characters), the files are only named there.

With a personal access token, close the pull requests you do not want from another
account: the action cannot tell what you closed from what it closed itself.

## Development

The tests run the script with the real `git` and `gh` against a local repository
and a small fake of the GitHub API. They need Python 3.10 or newer and no
packages:

```bash
python3 -m unittest discover -s tests
```

## Credits

This action is based on
[Quantum-Electronic-Devices/create-pull-request](https://github.com/Quantum-Electronic-Devices/create-pull-request)
v2.1.2 by Patrick Baus. It has the same inputs, outputs and results. These parts
behave differently:

- Commits by others are also protected on a branch without a pull request and
  when an obsolete pull request is closed.
- A declined change stays declined when the base branch changes the same file
  elsewhere, or when the branch was updated before the pull request was closed.
- An update that fails after the push is completed by the next run.
- File mode changes, renames and file names with special characters work.
- Changed lines that start with `-` or `+`, such as Markdown list items, are shown.
- `files` commits only the given files, even if others are staged.
- A changed `base-branch` is applied to the open pull request.
- `commit-user-id` is optional for every account.
- Results that are too long for a pull request are shortened instead of failing.

## License

MIT, see [LICENSE](LICENSE).
