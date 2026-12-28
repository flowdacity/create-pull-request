#!/usr/bin/env bash
# Commits the changes in the working tree to one fixed branch and keeps one pull request for it up to date.
# Run by action.yml; every input arrives as an environment variable (see the step's `env`).
set -euo pipefail

: "${GH_TOKEN:?}" "${GH_REPO:?}" "${SERVER_URL:?}" "${BRANCH:?}" "${BASE_BRANCH:?}" "${TITLE:?}" "${COMMIT_USER_NAME:?}"
: "${FILES=}" "${BODY=}" "${COMMIT_MESSAGE=}" "${LABELS=}" "${COMMIT_USER_ID=}"
: "${GITHUB_OUTPUT:?}"
GITHUB_STEP_SUMMARY="${GITHUB_STEP_SUMMARY:-/dev/null}"
commit_message="${COMMIT_MESSAGE:-${TITLE}}"
max_body=65000 # GitHub rejects pull request bodies above 65536 characters

result=""
pr_url=""
finish() {
  local rc=$?
  trap - EXIT
  {
    echo "result=${result}"
    if [[ "${result}" == "created" ]]; then echo "created=true"; else echo "created=false"; fi
    echo "pull-request-url=${pr_url}"
  } >> "${GITHUB_OUTPUT}"
  exit "${rc}"
}
trap finish EXIT

fail() {
  echo "::error::$1"
  exit 1
}

trim() {
  local text="$1"
  text="${text#"${text%%[![:space:]]*}"}"
  printf '%s' "${text%"${text##*[![:space:]]}"}"
}

# --- inputs -----------------------------------------------------------------

if [[ ! "${BRANCH}" =~ ^[A-Za-z0-9][A-Za-z0-9._/+-]*$ ]] || ! git check-ref-format "refs/heads/${BRANCH}"; then
  fail "'branch' is not a valid branch name"
fi
if [[ "${BRANCH}" == "${BASE_BRANCH}" ]]; then
  fail "'branch' must not be the base branch, because it is overwritten"
fi
if [[ ! "${COMMIT_USER_NAME}" =~ ^[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?(\[bot\])?$ ]]; then
  fail "'commit-user-name' is not a valid GitHub login"
fi
if [[ -z "${COMMIT_USER_ID}" ]]; then
  COMMIT_USER_ID="$(gh api "users/${COMMIT_USER_NAME}" --jq .id)" \
    || fail "Could not look up the ID of ${COMMIT_USER_NAME}, set 'commit-user-id'"
fi
if [[ ! "${COMMIT_USER_ID}" =~ ^[0-9]+$ ]]; then
  fail "'commit-user-id' must be a number"
fi
author_email="${COMMIT_USER_ID}+${COMMIT_USER_NAME}@users.noreply.github.com"

files=()
while IFS= read -r file; do
  file="$(trim "${file}")"
  [[ -z "${file}" ]] || files+=("${file}")
done <<< "${FILES}"

# --- git access -------------------------------------------------------------

# git gets the token from a credential helper that reads it from the environment. The token never appears in a command
# line, a URL or the log. The empty values drop the credentials git would use otherwise: other helpers, and the header
# of a checkout with `persist-credentials`, which would push with GITHUB_TOKEN instead of the given token.
export GIT_TERMINAL_PROMPT=0
git_config() {
  local n="${GIT_CONFIG_COUNT:-0}"
  export "GIT_CONFIG_KEY_${n}=$1" "GIT_CONFIG_VALUE_${n}=$2" GIT_CONFIG_COUNT="$((n + 1))"
}
git_config "http.${SERVER_URL}/.extraheader" ""
git_config "credential.${SERVER_URL}.helper" ""
# shellcheck disable=SC2016 # expanded by the helper when git calls it, not here
git_config "credential.${SERVER_URL}.helper" '!f() { echo username=x-access-token; echo "password=${GH_TOKEN}"; }; f'

# Fetches a commit or ref, and its parent, without turning a full clone into a shallow one.
fetch() {
  local depth=()
  [[ "$(git rev-parse --is-shallow-repository)" == "false" ]] || depth=(--depth=2)
  git fetch --quiet --no-tags "${depth[@]}" origin "$1"
}

# Mode and content of the given paths in a commit or tree. A path that does not exist there is left out.
state_of() {
  local tree="$1"
  shift
  git ls-tree -r --full-tree "${tree}" -- "$@"
}

# The difference between two trees without line numbers, so that it can be compared across versions of the base branch.
change_between() {
  git diff --no-ext-diff --no-color --no-renames --binary --unified=0 "$1" "$2" | sed -E '/^index /d; s/^@@ .*$/@@/'
}

# --- pull requests and commits of the branch --------------------------------

# The account the pull requests belong to: the owner of the token if it can be determined (personal access tokens),
# otherwise the commit user (GITHUB_TOKEN, GitHub App tokens).
# GitHub App installation tokens get 403 from /user. On an HTTP error gh prints the error body to stdout, so its
# output is used only if the call succeeded.
if ! me="$(gh api user --jq '.login' 2>/dev/null)" || [[ -z "${me}" ]]; then
  me="${COMMIT_USER_NAME}"
fi

# Pull requests from the branch, newest first, without those of forks. Assigned separately so that an API failure stops
# the run.
pulls="$(gh api -X GET "repos/${GH_REPO}/pulls" \
           -f state=all -f sort=created -f direction=desc -f per_page=100 -f head="${GH_REPO%%/*}:${BRANCH}" \
           --jq '.[] | select((.head.repo.full_name // "" | ascii_downcase) == (env.GH_REPO | ascii_downcase))
                 | [.number, .state, (if .merged_at then "merged" else "unmerged" end), .user.login, .head.sha,
                    .base.ref, .html_url] | @tsv')"
open_number="" open_url="" open_author="" open_base=""
last_closed_number="" last_closed_author="" last_closed_sha=""
closed_shas=()
while IFS=$'\t' read -r number state merged author sha base url; do
  [[ -n "${number}" ]] || continue
  if [[ "${state}" == "open" ]]; then
    [[ -n "${open_number}" ]] \
      || { open_number="${number}"; open_url="${url}"; open_author="${author}"; open_base="${base}"; }
    continue
  fi
  closed_shas+=("${sha}")
  if [[ "${merged}" == "unmerged" && -z "${last_closed_number}" ]]; then
    last_closed_number="${number}"
    last_closed_author="${author}"
    last_closed_sha="${sha}"
  fi
done <<< "${pulls}"

if [[ -n "${open_number}" && "${open_author,,}" != "${me,,}" ]]; then
  fail "Pull request #${open_number} from ${BRANCH} was opened by ${open_author}, not by ${me}; not touching it"
fi

# The tip of the branch as it is now. ls-remote also fails loudly on an authentication problem.
old_sha="$(git ls-remote --heads origin "refs/heads/${BRANCH}" | cut -f1)"

commit_fields='[.sha, (.parents | length), .commit.author.email] | @tsv'
# Reads commits (oldest first) and sets `bot_commit`, the last one of this action, and `foreign`, whether there are any
# by somebody else. Merge commits (the "Update branch" button) are fine.
inspect_commits() {
  local sha parents email
  bot_commit="" foreign=false
  while IFS=$'\t' read -r sha parents email; do
    [[ -n "${sha}" && "${parents}" == "1" ]] || continue
    if [[ "${email}" == "${author_email}" ]]; then bot_commit="${sha}"; else foreign=true; fi
  done <<< "$1"
}

commits=""
if [[ -n "${open_number}" ]]; then
  commits="$(gh api "repos/${GH_REPO}/pulls/${open_number}/commits" --paginate --jq ".[] | ${commit_fields}")"
elif [[ -n "${old_sha}" && " ${closed_shas[*]} " != *" ${old_sha} "* ]]; then
  # A leftover branch. The commits of a closed pull request stay available there, any others would be lost.
  commits="$(gh api "repos/${GH_REPO}/compare/${BASE_BRANCH}...${old_sha}?per_page=100" --paginate \
               --jq ".commits[] | ${commit_fields}")"
fi
inspect_commits "${commits}"
open_commit="${bot_commit}"
has_foreign_commits="${foreign}"

# --- the new result ---------------------------------------------------------

# Only the given files, or else what is staged and every modification of a file that is already tracked (no untracked
# file slips in).
if [[ ${#files[@]} -gt 0 ]]; then
  git reset --quiet
  git add -- "${files[@]}"
else
  git add --update -- .
fi
new_tree="$(git write-tree --missing-ok)"
mapfile -d '' -t changed < <(git diff --cached --no-renames --name-only -z)

# Ends the run when the base branch already has the result.
nothing_to_change() {
  echo "Nothing to change on ${BASE_BRANCH}." >> "${GITHUB_STEP_SUMMARY}"
  pr_url="${open_url}"
  if [[ -z "${open_number}" ]]; then
    result="up-to-date"
    echo "Nothing to change on ${BASE_BRANCH}"
  elif [[ "${has_foreign_commits}" == "true" ]]; then
    result="up-to-date"
    echo "::warning::${open_url} is obsolete, but has commits by somebody else and is left open"
  else
    # E.g. the same change was merged another way: the open pull request is obsolete.
    gh api -X POST "repos/${GH_REPO}/issues/${open_number}/comments" \
      -f body="Closing: there is nothing left to change on \`${BASE_BRANCH}\`." >/dev/null
    gh api -X PATCH "repos/${GH_REPO}/pulls/${open_number}" -f state=closed >/dev/null
    result="closed"
    echo "Closed ${open_url}, there is nothing left to change on ${BASE_BRANCH}"
    # Only delete the exact commit seen above, never one that was pushed in the meantime.
    git push --quiet --force-with-lease="refs/heads/${BRANCH}:${old_sha}" origin ":refs/heads/${BRANCH}" \
      || echo "::warning::Could not delete the branch ${BRANCH}"
  fi
  exit 0
}
if [[ ${#changed[@]} -eq 0 ]]; then
  nothing_to_change
fi

if [[ "${has_foreign_commits}" == "true" ]]; then
  # The branch is overwritten, so never do that to the work of somebody else.
  fail "${BRANCH} has commits by somebody else; not overwriting them. Merge or close ${open_url:-the branch}."
fi

# The changed lines of each file, for the log, the step summary and the pull request. A file whose changes do not fit
# into the pull request is only named there.
if (( ${#BODY} > max_body - 1000 )); then
  echo "::warning::The body is too long for a pull request and was cut"
  BODY="${BODY:0:max_body - 1000}"
fi
summary=""
room=$((max_body - ${#BODY} - 500))
omitted=0
for file in "${changed[@]}"; do
  lines="$(git diff --cached --no-ext-diff --no-color --no-renames --unified=0 -- ":(top,literal)${file}" \
             | awk '/^@@ /{hunk = 1; next} hunk && /^[+-]/' | sed -E 's/[[:space:]]*\\$//')"
  [[ -n "${lines}" ]] || lines="(no changed lines to show)"
  printf '%s\n%s\n' "${file}" "${lines}"
  fence='```'
  while [[ "${lines}" == *"${fence}"* ]]; do fence+='`'; done
  # shellcheck disable=SC2016 # literal backticks of Markdown code
  printf -v section '### `%s`\n\n%sdiff\n%s\n%s\n\n' "${file}" "${fence}" "${lines}" "${fence}"
  if (( ${#summary} + ${#section} > room )); then
    # shellcheck disable=SC2016
    printf -v section '### `%s`\n\nToo many changes to show them here.\n\n' "${file}"
  fi
  if (( ${#summary} + ${#section} > room )); then
    omitted=$((omitted + 1))
  else
    summary+="${section}"
  fi
done
(( omitted == 0 )) || summary+="${omitted} more changed files are not listed here."$'\n\n'
summary="${summary%$'\n'}"
echo "${summary}" >> "${GITHUB_STEP_SUMMARY}"

# The body ends with the commit it describes, see `describes_other_commit`.
write_payload() {
  local body="${BODY%$'\n'}"
  printf '%s## Changes\n\n%s\n<!-- create-pull-request: %s -->\n' "${body:+${body}$'\n\n'}" "${summary}" "$1" \
    | jq -Rs --arg head "${BRANCH}" --arg base "${BASE_BRANCH}" \
        '{title: env.TITLE, body: ., base: $base} + (if env.NEW == "true" then {head: $head} else {} end)'
}
update_pull_request() {
  write_payload "$1" | gh api -X PATCH "repos/${GH_REPO}/pulls/${open_number}" --input - >/dev/null
  pr_url="${open_url}"
  result="updated"
  echo "Updated ${open_url}"
}

# True if a run pushed a commit, but failed before it could update the pull request. A body without the marker was
# edited by somebody and is left alone.
describes_other_commit() {
  local body
  body="$(gh api "repos/${GH_REPO}/pulls/${open_number}" --jq '.body // ""')" || exit 1
  [[ "${body}" == *"<!-- create-pull-request: "* && "${body}" != *"<!-- create-pull-request: $1 -->"* ]]
}

if [[ -n "${open_number}" && -n "${open_commit}" && "${open_base}" == "${BASE_BRANCH}" ]]; then
  # Nothing to push if the last commit of this action has the same result, built on the same version of the files.
  fetch "${open_commit}"
  mapfile -d '' -t paths < <({ printf '%s\0' "${changed[@]}"
                               git diff --no-renames --name-only -z "${open_commit}~1" "${open_commit}"; } | sort -zu)
  if [[ "$(state_of "${open_commit}" "${paths[@]}")" == "$(state_of "${new_tree}" "${paths[@]}")" \
        && "$(state_of "${open_commit}~1" "${paths[@]}")" == "$(state_of HEAD "${paths[@]}")" ]]; then
    if describes_other_commit "${open_commit}"; then
      update_pull_request "${open_commit}"
      exit 0
    fi
    pr_url="${open_url}"
    result="unchanged"
    echo "${open_url} already has this result, nothing to do"
    exit 0
  fi
elif [[ -z "${open_number}" && -n "${last_closed_number}" && "${last_closed_author,,}" == "${me,,}" ]]; then
  # Somebody else closed the last pull request without merging it: do not offer the same result again.
  closed_by="$(gh api "repos/${GH_REPO}/issues/${last_closed_number}" --jq '.closed_by.login // ""')"
  if [[ "${closed_by,,}" != "${me,,}" ]]; then
    commits="$(gh api "repos/${GH_REPO}/pulls/${last_closed_number}/commits" --paginate --jq ".[] | ${commit_fields}")"
    inspect_commits "${commits}"
    declined="${bot_commit:-${last_closed_sha}}"
    fetch "${declined}"
    mapfile -d '' -t paths < <({ printf '%s\0' "${changed[@]}"
                                 git diff --no-renames --name-only -z "${declined}~1" "${declined}"; } | sort -zu)
    # The same content, or the same change to files that have changed elsewhere since then.
    if [[ "$(state_of "${declined}" "${paths[@]}")" == "$(state_of "${new_tree}" "${paths[@]}")" \
          || "$(change_between "${declined}~1" "${declined}")" == "$(change_between HEAD "${new_tree}")" ]]; then
      result="declined"
      echo "This result was declined in pull request #${last_closed_number}, nothing to do"
      exit 0
    fi
  fi
fi

# The base branch may have moved on since the checkout, e.g. the previous pull request of this action was merged while
# this run was working. If its newest commit already has the result, a pull request would change nothing.
fetch "refs/heads/${BASE_BRANCH}"
if [[ "$(state_of FETCH_HEAD "${changed[@]}")" == "$(state_of "${new_tree}" "${changed[@]}")" ]]; then
  nothing_to_change
fi

# --- publishing -------------------------------------------------------------

git checkout --quiet -B "${BRANCH}"
git -c user.name="${COMMIT_USER_NAME}" -c user.email="${author_email}" commit --quiet -m "${commit_message}"
new_sha="$(git rev-parse HEAD)"
# --force-with-lease: only overwrite the exact commit seen above (or, if there was none, only create the branch), so a
# push from somebody else in the meantime is never clobbered.
git push --quiet --force-with-lease="refs/heads/${BRANCH}:${old_sha}" origin "HEAD:refs/heads/${BRANCH}" \
  || fail "Could not push ${BRANCH}. If somebody else pushed to it during this run, the next run looks at it again."

if [[ -n "${open_number}" ]]; then
  update_pull_request "${new_sha}"
  exit 0
fi

created="$(NEW=true write_payload "${new_sha}" \
  | gh api -X POST "repos/${GH_REPO}/pulls" --input - --jq '[.number, .html_url] | @tsv')"
IFS=$'\t' read -r number pr_url <<< "${created}"
result="created"
echo "Created ${pr_url}"

# A missing label must not undo a created pull request.
IFS=',' read -r -a label_list <<< "${LABELS}"
for label in "${label_list[@]}"; do
  label="$(trim "${label}")"
  [[ -n "${label}" ]] || continue
  gh api -X POST "repos/${GH_REPO}/issues/${number}/labels" -f "labels[]=${label}" >/dev/null \
    || echo "::warning::Could not add the '${label}' label"
done
