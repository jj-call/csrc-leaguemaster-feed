# CSRC LeagueMaster Feed

Low-frequency public-data feed for the Cardiff Squash & Racketball Club league dashboard.

## What it does

- Reads Cardiff A-H fixtures and results from the public Squash Wales LeagueMaster site.
- Reads public Cardiff nomination/seed information.
- Reads player rubber results from completed public match pages.
- Writes one stable feed at `data/cardiff-league.json`.
- Runs automatically once per day at 05:30 UTC.
- Can also be run manually from **Actions → Refresh Cardiff LeagueMaster feed → Run workflow**.
- Preserves the last successful JSON feed if LeagueMaster returns an error.

## Access policy

The collector is deliberately conservative:

- public pages only;
- no login;
- no CAPTCHA/session bypass;
- no proxy rotation;
- no retrying around HTTP 403 or 429;
- no contact-details collection;
- approximately one scheduled collection per day.

If LeagueMaster blocks the GitHub runner, the job fails and leaves the previous feed untouched.

## Google Sheet integration

The CSRC Google Sheet should read:

`https://raw.githubusercontent.com/jj-call/csrc-leaguemaster-feed/main/data/cardiff-league.json`

The Google Sheet remains the dashboard/front end. GitHub only prepares the public LeagueMaster data.

## 2026/27 season

The feed knows the current Winter 2026 competition IDs and will attempt to discover the Spring 2027 Premier and South East competitions when LeagueMaster publishes them.
