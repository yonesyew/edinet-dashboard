#!/usr/bin/env bash
# Saves new filings and the sent-alert list back to the repo so the next run continues from here.
set -e
git add data
if git diff --cached --quiet; then echo "no data changes"; exit 0; fi
git commit -q -m "$1"
for i in 1 2 3 4; do
  if git pull -q --rebase && git push -q; then exit 0; fi
  sleep $((i * 5))
done
exit 1
