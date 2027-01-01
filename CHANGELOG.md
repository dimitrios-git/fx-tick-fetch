# Changelog

All notable changes to this project are documented here. The format is based on
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and the project follows
[Semantic Versioning](https://semver.org/spec/v2.0.0.html). Before 1.0.0 the command line
and the columns of the exported CSV may still change; such changes are listed under
"Changed". The store's format (`docs/store.md`) stays readable.

## [Unreleased]

### Added

- `verify --refetch` fetches again every file it finds changed in the bucket, damaged or
  missing on disk, under the same `--max-mb` cap as a fetch. A version that changed is kept in
  the store's `.replaced/` folder, and the run says how many of those files hold other records
  and how many only differ in their packing. Until now a changed file had to be deleted by
  hand.

### Fixed

- The documentation said, or took for granted, that the bucket's own start dates (what
  `info` prints) are where an instrument's data starts. Real data lies before several of them:
  a year of ticks for some indices. `docs/coverage.md` now covers fifty instruments, with
  each history read from its files, and `docs/caveats.md` says to ask from earlier.
- The README's Cost section is readable on PyPI again. PyPI typesets the text between two
  dollar signs as math, which ran its sentences together; the amounts are now written
  "USD 0.09".

## [0.1.0] - 2026-12-22

First release.

### Added

- `ticks` and `candles` fetch Dukascopy's published files from the requester-pays bucket with
  your own AWS credentials. Candles come as minute (`--timeframe 1m`), hourly (`1h`) and
  daily (`1d`) bars, BID, ASK or both.
- A download cap, `--max-mb` (default 100), checked against the bucket's listing before a
  single file is downloaded; `--dry-run` shows the number of files, the megabytes and an estimated
  AWS cost and downloads nothing.
- A file is fetched once the last day it covers is 3 days old, because a newer one may still
  change; `--allow-recent` fetches it earlier.
- A second cap, `--max-listings` (default 600): the listings that size a download are
  requests too, and a range that needs more of them is refused before the first is made.
- `--jobs N` downloads files in parallel; the cap is checked on the whole plan first.
- A local store that keeps every file exactly as the bucket has it, read-only, checks size and
  ETag on arrival, and never asks twice for a file it holds or knows to be absent.
- `--refetch-absent` asks again for files recorded as not in the bucket; `--dir` or
  `FX_TICK_FETCH_DIR` names the store folder; `requests.log` in the store records the
  requests the tool makes.
- `export` decodes what the store holds into CSV with exact decimal prices, to a file
  (written whole or not at all) or standard output; `--drop-flat` leaves out records with no
  trading.
- `instruments` lists the bucket's 2,700 or so instrument folders; `info` shows when an
  instrument's data starts and what is newest.
- `verify` checks a sample of the held files (`--all`: every one that is still read) on disk
  (size, hash) and against the bucket's current listing;
  `gaps` shows which files of a range are held, known absent or not held.
- `stats`, `ping`, a documented exit code for each kind of failure, and
  [docs/data-format.md](https://github.com/dimitrios-git/fx-tick-fetch/blob/main/docs/data-format.md), which records what was found out about the
  bucket's undocumented file layouts and how certain each statement is.

### Notes

- `gaps` and `export` call a file "too new to fetch" when `ticks` and `candles` would refuse
  it; such files do not make `gaps` exit 1.
- Daily candles of a year that ended more than a month ago are one file per year. A newer
  year comes from the month files of its finished months, and so does a year the bucket has
  no year file for. Hourly and daily files exist only for finished months.
- A price's scale is not stored in the bucket. `instruments.json` holds the scales of 18
  common instruments; for any other pass `--scale` to `export`.
- The bucket's folder names are case-sensitive. A name typed in one case is upper-cased; one
  typed in mixed case is taken as written, for the few folders with lowercase letters.
- Some old daily candles have an open or close outside low..high. `export` writes them as
  the bucket has them and says how many rows are affected.
- A few files hold volumes below zero (USD/JPY ticks on three days of early 2008, and one
  minute candle of the first of them). `export` writes them as the bucket has them too, and
  says how many rows are affected.
- The bucket's month files written since August 2026 end with a flat record for the month's
  last day (daily candles) or last hour (hourly candles), whatever was traded. `export` says
  so when a file it reads ends that way.

[Unreleased]: https://github.com/dimitrios-git/fx-tick-fetch/compare/v0.1.0...HEAD
[0.1.0]: https://github.com/dimitrios-git/fx-tick-fetch/releases/tag/v0.1.0
