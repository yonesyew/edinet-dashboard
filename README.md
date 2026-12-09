# EDINET 5% dashboard and alerts

Runs on GitHub Actions, no computer needed.

- **Refresh dashboard** (`.github/workflows/refresh.yml`): 3 PM and 6 PM Singapore time daily. Pulls new large-shareholding filings from EDINET, rebuilds the dashboard and publishes it to GitHub Pages: https://yonesyew.github.io/edinet-dashboard/
- **Filing alerts** (`.github/workflows/alerts.yml`): every 15 minutes, 2 to 6 PM Singapore time on weekdays. Emails a card for each important new filing.

## Secrets (Settings → Secrets and variables → Actions)
- `EDINET_KEY`: EDINET API subscription key.
- `GMAIL_APP_PASSWORD`: app password of the sending Gmail account.
- `EMAIL_SETTINGS`: JSON, e.g. `{"from": "sender@gmail.com", "to": ["boss@example.com"]}`. Edit this to add or remove recipients.

## Files
- `edinet_pull.py`: download, parse and classify filings; build the dashboard. Activist fund list is `ACTIVISTS` at the top.
- `edinet_alert.py` / `alert_email.py`: choose which filings alert and build the email card.
- `data/`: cached filings and the list of alerts already sent. Updated by the workflows.
