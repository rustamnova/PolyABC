# PolyABC

PolyABC is a Python research bot for Polymarket temperature markets. It combines station-aware weather forecasts, monitors markets, records signals and paper trades, and reports through Telegram. The code includes optional integrations for live execution and redemption. The default configuration is for paper trading.

## Requirements

- Python 3.12 and PostgreSQL.
- A Telegram bot token for your own bot and the numeric Telegram IDs of the people you want to grant access to.
- Internet access to Polymarket market data and the weather providers. WeatherAPI and LLM credentials are optional. Missing providers can reduce forecast coverage.

## Run locally

1. Create a PostgreSQL database and a dedicated role with permission to initialize and write to that database. Set `DATABASE_URL` to your own PostgreSQL connection URI.
2. Create and activate a virtual environment, then install the dependencies.

   ```text
   python -m venv .venv
   # Linux or macOS: source .venv/bin/activate
   # Windows PowerShell: .\.venv\Scripts\Activate.ps1
   python -m pip install -r requirements.txt
   ```

3. Copy `.env.example` to `.env`. Set `BOT_TOKEN`, `DATABASE_URL` and `ALLOWED_USER_IDS`. To enable administrator controls, include your ID in both `ADMIN_IDS` and `ALLOWED_USER_IDS`. Keep `REAL_TRADING_ENABLED`, `RELAYER_ENABLED` and `AUTO_REDEEM_ENABLED` set to `false` for paper evaluation.
4. Run `python main.py` from the repository root and send `/start` to your own Telegram bot. Startup initializes the schema in the database you configured.

Keep `.env` and generated runtime state local. To enable MET Norway forecasts, set `MET_NO_CONTACT` to an operator contact email or website as required by the [MET Weather API terms](https://api.met.no/doc/TermsOfService). MET Norway supplies the forecast data used by this optional provider. PolyABC combines those forecasts with other sources.

Public exchange and weather endpoints are configured in `config.py`. The read-only observer is a separate optional utility for existing deployments running under systemd.

## Code map

- `analysis/` and `data/` collect market and weather data and estimate probabilities.
- `services/` and `trading/` contain settlement, portfolio, reporting and optional execution logic.
- `bot/` contains the Telegram interface. `db/` owns the PostgreSQL schema and repositories.
- `scheduler/` and `scripts/` contain scheduled and operator entry points.

Weather signals and paper results are research outputs. They do not establish profitability or predict the result of live trading.

## Offline tests

```text
python -m pip install pytest
python -m pytest -q
```

## License and attribution

PolyABC is distributed under [Apache License 2.0](LICENSE). Keep the required notices when redistributing the code or derivative works. The [NOTICE](NOTICE) credits the original PolyABC repository and includes its URL.
