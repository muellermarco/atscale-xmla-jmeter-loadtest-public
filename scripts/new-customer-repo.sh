#!/usr/bin/env bash
# Create a private customer copy of this load-test repository.
#
# Purpose: start a customer repo from the clean tooling, with this repo as
#          the `upstream` remote, so tooling updates merge in later.
# Inputs:  $1 customer slug (lowercase letters, digits, hyphens), e.g. acme
#          GH_OWNER   GitHub owner for the new repo (default: owner of upstream)
#          TARGET_DIR local folder (default: ../<this repo>-<slug>)
# Output:  local clone + private GitHub repo <repo>-<slug> with one commit
#          that sets up .gitignore and .gitattributes for customer data.
# Run:     scripts/new-customer-repo.sh acme
set -euo pipefail

for tool in git gh; do
  command -v "$tool" >/dev/null || { echo "error: $tool not found" >&2; exit 1; }
done

slug="${1:-}"
if [[ ! "$slug" =~ ^[a-z0-9][a-z0-9-]{0,38}$ ]]; then
  echo "usage: $0 <customer-slug>   (lowercase letters, digits, hyphens)" >&2
  exit 1
fi

repo_root="$(git -C "$(dirname "$0")/.." rev-parse --show-toplevel)"
upstream_url="$(git -C "$repo_root" remote get-url origin)"
upstream_name="$(basename "$upstream_url" .git)"
upstream_owner="$(sed -E 's#^(git@github\.com:|https://github\.com/)([^/]+)/.*#\2#' <<<"$upstream_url")"
owner="${GH_OWNER:-$upstream_owner}"
name="${upstream_name%-public}-${slug}"
target="${TARGET_DIR:-$(dirname "$repo_root")/$name}"

if [ -e "$target" ]; then
  echo "error: $target already exists" >&2
  exit 1
fi
if gh repo view "$owner/$name" >/dev/null 2>&1; then
  echo "error: GitHub repo $owner/$name already exists" >&2
  exit 1
fi

git clone --branch master "$upstream_url" "$target"
cd "$target"
git remote rename origin upstream
git remote set-url --push upstream DISABLED
git remote add origin "git@github.com:$owner/$name.git"

cat >> .gitignore <<EOF

# --- Customer repo ($slug): commit the customer query set, plans and results ---
!queries/1-extracted/*
!queries/3-ready/jmeter/*/
!queries/3-ready/postman/*/
!results-archive/*.zip
EOF

cat > .gitattributes <<'EOF'
# Customer repo: keep customer lines and upstream lines when both append to these files
.gitignore merge=union
config/stages/*.csv merge=union
EOF

git add .gitignore .gitattributes
git commit -m "Set up customer repo for $slug"

gh repo create "$owner/$name" --private --description "Customer copy ($slug) of $upstream_name"
git push -u origin master

echo "Done: $target -> https://github.com/$owner/$name"
echo "Next: export the queries into queries/1-extracted/<set>/ (or copy a delivered export there), set QUERY_SET in config/.env, then follow README.md steps 0 and 1."
