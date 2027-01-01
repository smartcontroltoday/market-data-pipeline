# Data formats

## Bars contract (export format)

`mdp query --out FILE` writes this format. Other projects read the file and do not need this package.

```bash
uv run mdp query --dataset alpaca-sip-raw --timeframe 1Day --symbols AAPL,MSFT \
  --start 2024-01-01 --end 2025-01-01 --out bars.parquet   # or bars.csv
```

| Column | Parquet type | CSV | Meaning |
|---|---|---|---|
| `ts` | `timestamp[us, tz=UTC]` | `2024-01-02T05:00:00Z` | Start of the bar interval |
| `symbol` | `string` | text | Ticker, `A-Z 0-9 . _ -` |
| `open`, `high`, `low`, `close` | `double` | shortest exact decimal | Prices |
| `volume` | `int64` | integer | Shares or contracts |

Exactly these seven columns, in this order, without nulls. One row per (`symbol`, `ts`), sorted by
`symbol`, then `ts`. The file type follows the suffix. In CSV, read `symbol` as text, because a
ticker can consist of digits.

With `--sql`, any `SELECT` can be exported if its result has the seven columns. Extra columns are
dropped. The export is refused if two rows share `symbol` and `ts`, which happens when a query mixes
datasets or timeframes.

### What `ts` means

- **1Min:** the minute the bar starts. The bar stamped 14:30 covers 14:30:00 to 14:30:59.
- **1Day:** midnight of the session date in the exchange timezone, converted to UTC. For US equities
  that is 05:00Z in winter and 04:00Z in summer, the same as Alpaca delivers.

A daily bar is **not known at its `ts`**. It is known after the session closes. Code that aligns daily
bars with other data by `ts` alone looks into the future. CME sessions also open on the previous
evening, before the midnight in `ts`.

Prices are `double` because this is research data. Order and position accounting needs decimals.

## Stored files

```
data/
  bars/dataset=D/timeframe=T/symbol=S/year=Y/bars.parquet
  state/dataset=D/timeframe=T/S.json
  rolls/D/S.json
  locks/...
```

`year` is the UTC year of `ts`. Parquet files hold the contract columns plus two nullable ones:
`trade_count` (`int64`) and `vwap` (`double`).

The dataset name carries everything that changes the numbers:

| Dataset | Source |
|---|---|
| `alpaca-{feed}-{adjustment}` | Alpaca, e.g. `alpaca-sip-raw`, `alpaca-iex-split` |
| name given with `--dataset` | CSV import |
| `{dataset}-{rule}-{adjust}` | Continuous futures, e.g. `futures-volume-difference` |
| `synthetic` | Invented data for the demo |

Every tool that reads hive-partitioned Parquet can read the store. In DuckDB, declare `symbol` as
`VARCHAR` in `hive_types`, as `src/mdp/query.py` does, or numeric tickers become integers.

## Checkpoints

```json
{"version": 1, "coverage": [["2024-01-01T00:00:00+00:00", "2024-07-01T00:00:00+00:00"]]}
```

Each pair is a half-open UTC range whose bars are all in the store. Deleting a checkpoint is safe:
the range is downloaded again and merged. Deleting Parquet files without the checkpoint leaves a
hole that `update` does not see. Run `update --refresh` in that case.

CSV imports and adjusted Alpaca datasets have no checkpoint; they are read in full every time.

## Contracts file for continuous futures

CSV with the columns `root`, `symbol` and `expiry` (last trading day, `YYYY-MM-DD`). Symbols match the
CSV file names of the import. See `examples/futures/contracts.csv`.

## Roll file

A JSON list, oldest roll first: `effective` (first session of the new contract), `old`, `new`,
`reason`, `anchor` (session where both closes were compared), `old_close`, `new_close` and
`adjustment` (difference, or factor for the ratio method, or 0 without adjustment).

## Quality report

`quality.json` has `report_version`, `generated_at`, `config`, `summary` (series count by status) and
`series`. Each series has `dataset`, `timeframe`, `symbol`, `rows`, `first_ts`, `last_ts`, `status`
and `issues` with `check`, `severity`, `count`, `message` and up to five `samples`.
`quality.html` shows the same content.
