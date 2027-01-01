# market-data-pipeline

`mdp` downloads OHLCV bars for US equities, imports futures exports from CSV, checks their quality and
stores them as Parquet files that DuckDB can query.

It addresses problems that quietly damage research data:

- A download stops half way, and the next run leaves a gap or stores rows twice.
- Prices with different split adjustments end up in one series.
- An export has local times labelled as UTC, or is missing sessions, and nobody notices.
- Futures contracts are joined with a price jump at every roll, or with a roll date chosen in hindsight.

This is research tooling, not financial advice. It contains no trading code.

## Quick start

You need [uv](https://docs.astral.sh/uv/). It installs Python 3.12 or later if necessary.

```bash
uv sync
uv run mdp demo
```

The demo is offline and uses invented prices. It runs each command below on a small data set and
writes the results to `demo_output/`.

## Example output

From `uv run mdp demo`, shortened. The same update twice, then a forced second download:

```
$ mdp update --provider synthetic --symbols SYNA,SYNB --start 2024-01-01 --end 2024-07-01
synthetic/1Day/SYNA: 1 pages, 124 new, 0 changed, 0 unchanged
$ mdp update --provider synthetic --symbols SYNA,SYNB --start 2024-01-01 --end 2024-07-01
synthetic/1Day/SYNA: 0 pages, 0 new, 0 changed, 0 unchanged
$ mdp update --provider synthetic --symbols SYNA,SYNB --start 2024-01-01 --end 2024-07-01 --refresh
synthetic/1Day/SYNA: 1 pages, 0 new, 0 changed, 124 unchanged
```

A quality check of an export with planted defects:

```
csv-file/1Day/SYNX: 81 bars, error
  error   duplicates: 1 surplus bars (first 2024-01-31T05:00Z)
  error   ohlc: 1 inconsistent bars (first 2024-01-17T05:00Z)
  error   missing_sessions: 4 sessions without any bar (first 2024-02-14)
  error   off_calendar: 1 bars on days without a XNYS session (first 2024-03-30 Sat)
  warning outliers: 2 bars with a move above 15.7%; a bad print, a real event, or a split in unadjusted data (first 2024-03-14T04:00Z)
```

A continuous futures series:

```
futures-volume-difference/1Day/ZZ.CONT: 173 bars, 2 rolls
  2024-03-05 ZZH24 -> ZZM24: volume higher for 1 session(s), adjustment 40
  2024-06-12 ZZM24 -> ZZU24: volume higher for 1 session(s), adjustment 40
```

## How it works

```mermaid
flowchart LR
    alpaca[Alpaca REST] --> update
    csv[CSV exports] --> update
    synth[Synthetic] --> update
    update[update: fetch only missing ranges] -->|1. bars| parquet[(Parquet by series and year)]
    update -->|2. then coverage| state[(Checkpoint JSON)]
    state --> update
    parquet --> check[check] --> report[HTML and JSON report]
    parquet --> continuous[continuous] --> parquet
    parquet --> duck[DuckDB] --> query[query: table or Bars file]
```

## Usage

### Download US equities

Copy `.env.example` to `.env` and add your Alpaca keys. Paper account keys are enough.

```bash
uv run mdp update --provider alpaca --symbols AAPL,MSFT --timeframe 1Day --start 2024-01-01
uv run mdp update --provider alpaca --symbols AAPL --timeframe 1Min --start 2024-06-01 --feed iex
```

Run the same command again at any time. It requests only what is missing, also after Ctrl+C, a crash
or a lost connection. `--refresh` reads the range again to pick up corrections.

Times without an offset are UTC, `--start` is inclusive and `--end` exclusive. Bars that are not
closed yet are never stored.

### Import futures from CSV

One file per contract, named after it, for example `ESH24.csv`:

```bash
uv run mdp update --provider csv --path exports/ --dataset cme --tz America/Chicago
uv run mdp continuous --dataset cme --contracts contracts.csv --root ES --rule volume --adjust difference
```

Usual column names are recognised; others are mapped with `--column close=Settle`. `--tz` is required,
because a wrong guess would not be visible. `--label close` is for 1Min exports that stamp a bar with
its end.

Roll rules:

| Rule | The next contract becomes active |
|---|---|
| `volume` | in the session after its volume was higher for `--confirm-days` sessions, at the latest after expiry |
| `calendar` | `--days-before-expiry` sessions before expiry |

Adjustments: `difference` shifts older prices, `ratio` scales them, `none` leaves the jumps in.

### Check quality

```bash
uv run mdp check --dataset alpaca-sip-raw
uv run mdp check --dataset cme --calendar CMES
uv run mdp check --csv exports/ESH24.csv --tz America/Chicago --calendar CMES
```

| Check | Severity | Finds |
|---|---|---|
| `duplicates` | error | several bars for one time |
| `ohlc` | error | high or low contradicting other prices, negative volume |
| `missing_sessions` | error | sessions of the exchange calendar without bars |
| `timezone` | error | stamps shifted against exchange hours |
| `off_calendar` | error (1Day), warning (1Min) | bars where the exchange was closed |
| `missing_minutes` | warning | gaps inside a regular session |
| `outliers` | warning | moves above 10 robust standard deviations and 5% |
| `non_positive_price` | warning | prices of zero or less |

The exit code is 1 if there are errors, so the command can guard a scheduled job.

### Query and export

```bash
uv run mdp query --sql "SELECT symbol, avg(volume) FROM bars WHERE timeframe = '1Day' GROUP BY symbol"
uv run mdp query --dataset alpaca-sip-raw --symbols AAPL --out aapl.parquet
```

[docs/schema.md](docs/schema.md) describes the export format and the files on disk.

## Design decisions

- **Resume by time, not by page token.** The checkpoint stores which time ranges are complete. It stays
  valid however long the interruption lasts.
- **Data first, checkpoint second.** A crash between the two repeats one page, and merging by
  (`symbol`, `ts`) makes that harmless. Tests kill a real process at this point.
- **Feed and adjustment are part of the dataset name**, so they cannot be mixed by accident.
- **Checks report and never repair.** A repair would hide the problem from the person who uses the data.

[ARCHITECTURE.md](ARCHITECTURE.md) has the reasoning and the alternatives.

## Tests

```bash
uv run pytest
uv run ruff check . && uv run ruff format --check . && uv run mypy
```

The suite runs without keys and blocks connections to other machines. The Alpaca responses in
`tests/fixtures/alpaca` are synthetic: written by hand from the documented schema, not recorded.

`uv run python scripts/live_check.py` is a separate, opt-in check against the real API. It needs keys,
prints row counts only and deletes what it downloaded.

## Known limitations

- Two timeframes (1Day, 1Min), and continuous futures from daily bars only.
- Raw prices contain splits, which appear as outliers. Adjusted Alpaca datasets are downloaded in full
  on every update, because a split changes all earlier prices.
- Each page rewrites the affected year file. That is fine for minute bars, not for tick data.
- The timezone check finds whole-hour shifts. It cannot see a shift if the data include enough
  extended-hours bars to cover the regular session anyway.
- Exchange calendars come from `exchange-calendars`. Its `CMES` calendar covers CME equity index
  futures; other products can differ.
- The volume rule compares the current contract only with the next one in the contracts file, so
  months that hardly trade should be left out of the file.
- Free futures data is scarce, and this project does not scrape any. A paid source such as Databento or
  a broker such as IBKR can be added as a provider; see ARCHITECTURE.md. Neither is implemented.
- Your data licence applies to everything you download. Market data is not part of this repository.

## License

MIT
