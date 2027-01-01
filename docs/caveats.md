# What to know before you rely on the data

The bucket's file layouts, each statement marked documented, observed, inferred or unknown,
are in [data-format.md](data-format.md). This page is what follows from them when you use
the data. How the tool itself behaves is in [commands.md](commands.md).

## Prices

A stored price is an integer: price = integer / scale. **The scale is not in the files, nor in
the metadata files this project has read**, so nothing in a file can tell you a wrong one. The built-in table
(`src/fx_tick_fetch/instruments.json`) covers 18 common instruments: the major FX pairs, gold,
silver and four large indices; its scales come from the instrument metadata of
[dukascopy-node](https://github.com/Leo4815162342/dukascopy-node) v1.49.0 (MIT: see
[THIRD_PARTY_NOTICES.md](https://github.com/dimitrios-git/fx-tick-fetch/blob/main/THIRD_PARTY_NOTICES.md)). Any other instrument can be fetched, but
`export` refuses it until you pass `--scale N` (a power of ten: 100000 for EUR/USD, 1000 for
USD/JPY). Compare the first decoded price with one you know: with `--scale`, `export` prints
the first row it wrote so you can. All 18 built-in scales were checked in December 2026
against a daily close of July 2025 (they give prices of the right size; [data-format.md](data-format.md)
says how). The two
stocks tried, `NVDAUSUSD` and `TSLAUSUSD`, give prices of the right size with `--scale 1000`.

**Stock prices are not adjusted for splits**: a split is in the files as a fall in price
(seen for Apple's of August 2020).

## Candles

- **Hourly and daily files exist only for finished months** (and, for daily candles, finished
  years): the current month has only ticks and minute candles. For a year that ended more
  than a month ago the tool fetches one daily file per year; for a newer year, one per
  finished month. Where the bucket has no year file (an instrument that stopped during a year
  has none for it), the tool says so and fetches the month files instead. A year first
  fetched as month files is fetched once more, as its year file, by a fetch made after that
  month: until then `gaps` and `export` read the months and call them complete.
- **A daily bar is Dukascopy's own.** In the files examined for 2020, 2025 and 2026 (13
  instruments: FX, gold, silver, two indices, a stock and BTC/USD) it equals the UTC calendar
  day, with two exceptions: BTC/USD around the weekends of February 2020, and the placeholder
  described below. In the files examined for 2003 and 2012 it does not: for the FX pairs on
  Fridays and Sundays, for gold, silver and an index on most days of February 2012. This tool
  never builds bars from other bars, and does not claim a daily bar can be rebuilt from
  minutes.
- **A period with no trading is a flat record** with no volume: every Saturday in the daily
  files examined from 2012 on, except for BTC/USD, which trades at weekends. `export
  --drop-flat` leaves flat records out. Not every flat record is a closed market: see the next
  point.
- **A month's hourly and daily file ends with a placeholder.** In every month file examined
  that was written since August 2026 (the months July to November 2026), the last day of the
  daily file and the last hour of the hourly file are flat records whatever was traded,
  BTC/USD included; four months later they had not been filled in. The month files examined
  that were last written in July 2026 do not end that way, nor do the year files examined.
  Daily candles of the newest year come from the month files, so they carry such a row at each
  month's end. `export` says so when a file it reads ends that way; `--drop-flat` drops the
  row, which then looks like a closed day. The minute candles of that day have what the
  placeholder lacks.
- **Old daily candles can have an open or close outside low..high.** Some daily records dated
  before an instrument's tick history starts do (seen for gold and silver in 1999 and 2000,
  and three FX pairs in 2003). They are Dukascopy's numbers: `export` writes them unchanged
  and says how many rows are affected.

## The files

- **The checksum is the bucket's ETag.** A downloaded file is kept only if its size and its MD5
  match the listing. S3 gives a file uploaded in parts an ETag that is not an MD5: such a file
  would be checked by size only, and the run says how many there were. None of the files
  fetched while this was written had one.
- **A volume can be below zero.** Some files of early 2008 hold such ticks and minute
  candles: seen in `USDJPY`, `EURJPY` and `EURAUD`. They are Dukascopy's numbers: `export`
  writes them unchanged and says how many rows are affected.
- **The bucket's start dates are not where the data starts.** `info` prints the dates the
  bucket keeps. Real data lies before several of them (a year of index ticks, for one), and
  others are too early. To have a whole history, ask from some years before the date shown;
  see [coverage.md](coverage.md).
- **Published files are written again.** Dukascopy does not say whether files are ever
  corrected, but the bucket's own dates show rewrites: in the listings examined, years of tick
  files were last written in July 2026, and files of early November 2026 were written again
  about a week later. Whether a rewrite changed the content is not known. `verify` compares
  the files you hold with the bucket's checksums and tells you which have changed, and with
  `--refetch` fetches them again. A fetch alone never asks about a file you hold.
- **Old files may be an older format.** The wiki warns that older files may count milliseconds
  from the start of the hour instead of the start of the day. The tick files examined for 2003,
  2012 and 2020 count from the start of the day. The decoder refuses a tick file whose times
  run backwards or leave the day, so an hour-based file would normally fail loudly, not give
  wrong times. This is a check, not a proof.
