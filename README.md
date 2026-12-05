# WeekEndFlightScanner

Configurable, automated weekend flight discovery engine (Python 3.12+, Option B JSON history / Option A stateless, Telegram + Markdown reporting, free GitHub Actions daily schedule).

## Quickstart

```bash
python3.12 -m venv .venv
.venv/bin/pip install -e ".[dev]"
.venv/bin/pytest
.venv/bin/flight-engine run --config config/tlv_europe.toml --max-weekends 2 --no-telegram
```

## Daily Cloud Run (GitHub Actions + Telegram)

Add two repository secrets in **Settings → Secrets and variables → Actions**:
- `TELEGRAM_BOT_TOKEN`
- `TELEGRAM_CHAT_ID`

The workflow in `.github/workflows/daily_flights.yml` runs daily at `05:00 UTC` and can also be triggered manually from the **Actions** tab.
