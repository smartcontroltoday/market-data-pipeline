# Architecture

## Modules

| Module | Responsibility |
|---|---|
| `schema.py` | Column types, timeframes, symbol and dataset names |
| `providers/` | Sources behind one interface: `alpaca`, `csv_files`, `synthetic`; `http.py` paces and retries |
| `update.py` | Which ranges to fetch, and the order of writing and checkpointing |
| `intervals.py` | Coverage as a set of half-open time ranges |
| `storage.py` | Parquet partitions, merge, locks, checkpoint files |
| `quality.py`, `report.py` | Checks; JSON and HTML output |
| `continuous.py` | Roll decisions and back-adjustment |
| `query.py` | DuckDB view and contract export |
| `cli.py`, `demo.py`, `examples.py`, `synthetic.py` | Commands, demo and invented data |

## Incremental update

A provider yields pages. Each page carries `covered_until`, a promise that all bars before that time
have been delivered. For every page, `update` does this:

1. Check that the page is inside the request and does not go back in time.
2. Merge the bars into the Parquet partition and replace the file atomically.
3. Add the covered range to the checkpoint and replace that file atomically.

| Crash point | State afterwards | Next run |
|---|---|---|
| during a request | complete pages stored and recorded | continues after the last page |
| while writing Parquet | old file intact, a temporary file left over | repeats the page, removes the leftover |
| between steps 2 and 3 | page stored, not recorded | repeats the page; the merge adds no row |
| while writing the checkpoint | old checkpoint intact | as above |

`test_kill_and_resume.py` covers the first and third row with `SIGKILL` on a process that downloads from
a local HTTP server. `test_update.py` adds random sequences of interruptions.

**Why ranges and not "last timestamp".** A single high-water mark cannot express that January was asked
for after March, or that a symbol had no bars in a range. With ranges, both are ordinary set
subtraction, and a range without trades is not requested again and again.

**Why no page token in the checkpoint.** The Alpaca documentation does not say how long a token lives.
A time is always valid.

**Why one symbol per request.** Alpaca sorts a multi-symbol response by symbol first, so "covered until"
would differ per symbol within a page. One symbol per request keeps the promise simple and costs more
requests: one per symbol even for a short range.

### Sources that restate history

After a split, every earlier adjusted price changes. Appending new bars to old ones would join two
scales. `restates_history` marks such sources (adjusted Alpaca data and CSV files). They are read in
full from the first stored bar, collected in memory and written at the end. An interrupted run writes
nothing and has to start again, which is the price for a consistent series.

Rows that disappear from such a source stay in the store; only `continuous` replaces a whole series.

### Only closed bars

`available_until` cuts the request at the last bar that is closed and published. For Alpaca that is now
minus 15 minutes, which is also the limit for SIP data on the free plan. A daily bar is taken when its
New York day is over. Without this cut, a half-finished bar would be stored and recorded as complete.

## Storage

Parquet partitions by dataset, timeframe, symbol and year need no server, can be copied, and are read by
DuckDB, pandas, Polars and Spark. The alternatives:

- **A DuckDB database file** would bring transactions, but allows one writing process for everything and
  ties other projects to DuckDB.
- **Append-only files with deduplication on read** would write faster, but every reader would have to
  know about the deduplication.

The cost of this choice: each page rewrites a year of one series. Small daily files are also less compact
than one file for many symbols.

A file lock per series prevents two updates from overwriting each other's merge. The operating system
releases it if the process dies, so there is no stale lock to delete.

## HTTP

Requests are spaced evenly at 180 per minute by default; the free plan allows 200. Even spacing is slower
than a burst but cannot exceed the quota around a minute boundary. Status 429, 5xx and connection errors
are retried with exponential backoff and jitter, up to six attempts; 429 also waits for
`X-RateLimit-Reset`. Other 4xx responses fail at once, because repeating them cannot help.

Request and response details follow <https://docs.alpaca.markets/reference/stockbars>, read on 2027-01-01.

## Quality checks

The store accepts implausible bars, such as a high below the low, and reports them. Rejecting them on
arrival would turn a visible error into a gap. Only values that cannot be represented are refused: missing
prices, infinite numbers, times without a zone.

- **Gaps** compare with the exchange calendar, so holidays and half days are not gaps. The checkpoint
  extends the check past the last bar and finds series that stopped. Missing minutes are warnings:
  Alpaca sends no bar for a minute without trades.
- **Timezone errors** in minute bars are found by moving each session by -14 to +14 hours and comparing how
  many regular minutes have a bar. Sessions are tested separately, because a wrong zone gives a different
  offset in summer and winter. If a shift is found, gaps are counted after undoing it, so that one cause
  is not reported twice.
- **Outliers** use the median absolute deviation. A standard deviation would be inflated by the very
  outlier it should reveal.

The live check exposed a fault in the first version of the timezone check: night trading was mistaken for a
shifted session. `test_extended_hours_from_midnight_utc_are_not_shifted` reproduces it with invented data.

## Continuous futures

The roll decision uses volumes up to the close of a session and takes effect in the next one. A property
test hides all later data and expects the same selection. Expiry dates are an input file, because exchange
rules differ by product and a wrong guess would move rolls.

The adjustment is the price difference, or ratio, between both contracts on the last common session before
the roll. Differences keep the profit and loss of a position in points, but can push old prices below
zero. Ratios keep percentage returns, but not point values. The newest contract always stays unadjusted.
Adjusted history changes with each roll, so the series is rebuilt as a whole. Old adjusted prices are not
prices anyone could trade at.

## Adding a provider

Implement the four members of `Provider` in `providers/base.py` and add the source to `Source` in
`cli.py`. Points to decide for Databento, IBKR or any other source:

- `dataset`: include everything that changes the numbers.
- `available_until`: the publication delay of the subscription.
- `fetch`: ascending pages and a correct `covered_until`. IBKR limits the duration of one request and
  paces historical requests, so a page would be one time slice.
- `restates_history`: true for adjusted or vendor-built continuous series.

A paid provider also needs a cost check before large requests. This repository does not contain either
adapter.
