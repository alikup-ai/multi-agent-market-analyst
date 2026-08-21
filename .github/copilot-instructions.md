# Project Guidelines

## Architecture
- This repository is a Python crypto trading system with orchestration in `main.py` and most domain logic under `agents/`.
- Use `start.py` to run the trading loop and Telegram bot together. Use `main.py` for trading-only work, and `watcher.py` for watchdog behavior.
- Keep responsibilities separated: data collection and external feeds in `agents/data_collector.py`, `agents/smart_money.py`, `agents/orderflow.py`, and `agents/news_sentiment.py`; trade qualification in `agents/pre_filter.py`, `agents/analyst.py`, and `agents/scoring.py`; persistence in `agents/logger.py`; notifications and operator commands in `agents/telegram_notifier.py` and `agents/telegram_bot.py`.

## Build And Test
- Create a Python virtual environment and install dependencies with `pip install -r requirements.txt`.
- Secrets are loaded from `.env` by `config.py`. Use `.env.example` as the source of required variables rather than hardcoding credentials.
- Prefer short, non-destructive validation commands during agent work:
  - `python main.py once` for a single trading cycle
  - `python watcher.py --check` for a watchdog health check
  - `python test_rss.py` for RSS feed connectivity
  - `python analyze_dataset.py` for dataset analysis utilities
- Do not start long-running loops such as `python main.py`, `python start.py`, or `python watcher.py` unless the user explicitly asks for it.
- There is no formal pytest suite in the repo today; use targeted script-level checks that match the files you changed.

## Conventions
- Treat `config.py` as the single source of truth for thresholds, API settings, symbol lists, and feature flags. Add new tunables there instead of scattering constants across modules.
- Treat files under `logs/` and `data/` as live application state. Prefer existing helpers in `agents/logger.py` over ad hoc writes, and avoid overwriting JSON logs directly.
- Preserve UTC-based timestamps and existing log formats when changing persistence or monitoring code.
- Keep external API calls defensive: follow the current pattern of exception handling, fallbacks, and degraded behavior instead of letting one feed failure stop the full cycle.
- Preserve the current token-budgeting and caching intent. Changes that increase LLM calls, trigger frequency, or feed refresh rate should be explicit and justified.

## Risk-Sensitive Areas
- Be careful when editing the scoring, pre-filter, and orchestration path in `main.py`, `agents/pre_filter.py`, and `agents/scoring.py`. Thresholds, hard blocks, and cooldowns are part of the trading logic, not just formatting.
- Do not casually change portfolio risk controls such as `SECTOR_MAP`, `BETA_MAP`, max-position logic, duplicate-signal cooldowns, or chase/staleness filters.
- Position lifecycle code in `agents/position_monitor.py` and `agents/logger.py` is stateful. Avoid duplicate closes, outcome rewrites, or log schema drift.

## Existing Docs
- See `README.md` for operator-oriented startup notes.
- See `.env.example` for the expected environment variables.