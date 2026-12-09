#!/usr/bin/env bash
# Writes the secret files the scripts expect. Values come from GitHub secrets, never from the repo.
set -e
printf '%s' "$EDINET_KEY" > edinet_key.txt
if [ -n "$GMAIL_APP_PASSWORD" ] && [ -n "$EMAIL_SETTINGS" ]; then
  printf '%s' "$GMAIL_APP_PASSWORD" > gmail_app_password.txt
  printf '%s' "$EMAIL_SETTINGS" > email_settings.json
fi
git config user.name "github-actions[bot]"
git config user.email "41898282+github-actions[bot]@users.noreply.github.com"
