# The bucket's file formats

Dukascopy documents the bucket only in outline
(<https://wiki.dukascopy.com/en/development/data-export/>). Everything below that the wiki
does not say rests on **decoding real files**. The one thing taken from another project is the
price-scale table (dukascopy-node, see "Prices and scale"); this document records no other
statement as coming from other open-source decoders. Each statement carries its certainty, in
brackets or in the table's last column; a label at the head of a paragraph or bullet covers
all of it:

- **documented**: Dukascopy's wiki says so.
- **observed**: decoded from files fetched from the bucket by this project, or read from its
  listings, on the date shown (December 2026 where none is). It holds for the files named, and
  only for those.
- **inferred**: consistent with what was observed, not proven.
- **unknown**: not established.

Nothing here is a promise from Dukascopy; the layout can change without notice.

**The sample.** "The sample" below is 265 files of 20 instruments, fetched on 2026-12-10. 251 of
them are files of 13 instruments: seven FX pairs (EUR/USD, USD/JPY, GBP/USD, AUD/USD, USD/CHF,
USD/CAD, NZD/USD), gold and silver (XAU/USD, XAG/USD), two indices (`DEUIDXEUR`, `USA500IDXUSD`), a
stock (`AAPLUSUSD`) and a cryptocurrency (`BTCUSD`). It holds year-level daily files of up to eight
years each (the first two of the instrument, 1986, 2003, 2012, 2020, 2024, 2025), the month-level
daily files of July and November 2026, the hourly files of five months (June 2003, February 2012,
February 2020, July 2025, November 2026), the minute files of five days (2003-06-10, 2012-02-14,
2020-02-18, 2025-07-02 and Saturday 2025-07-05) and tick files of the same weekdays (all 13
instruments for 2025-07-02; EUR/USD and XAU/USD for the three older days). The other 14 are the
hourly file of July 2025 and the daily file of 2025 of seven more instruments (the rest of those
with a built-in price scale). All are BID files except nine ASK files of USD/JPY, `AAPLUSUSD` and
`BTCUSD` for July 2025. Later the month-level daily files of January to November 2026 were added for
EUR/USD and `BTCUSD`, and `BTCUSD`'s hourly files of June to October 2026 (see "The last record of a
month file"). No file of the sample is in this repository.

## Folders and files

The bucket is `cfg-public-proper-wallaby` (eu-west-1, requester-pays; documented). Its top
level held 2,704 folders and a `metadata/` folder on 2026-12-10 (observed): 2,702 instruments
and two folders named `job-<uuid>` that are not instruments (the tool leaves them out). The
instrument folder is the instrument without `/` and `.` (`DEU.IDX/EUR` is `DEUIDXEUR`):
observed for the instruments decoded here, inferred for the rest, and not the whole rule
(`DUKplusEUR` and `ABTUNEquity`, below, are names it does not produce). Besides FX, metals and
indices there are commodities, bonds, cryptocurrencies and well over a thousand stocks and
ETFs (`NVDAUSUSD`, `TSLAUSUSD`, `SPYUSUSD`; observed in the listing). The stock of the sample
is `AAPLUSUSD`; of `NVDAUSUSD` and `TSLAUSUSD` one daily file each was decoded besides, and
no file of the other stocks and ETFs.

**Folder names are case-sensitive** (they are S3 keys, and AWS documents those as case-sensitive),
and 45 of the 2,702 instrument folders have lowercase letters (observed): 41 end in `Equity`
(`ABTUNEquity`), the other four are like `BAYGnDEEUR` and `DUKplusEUR`. The one looked at,
`BAYGnDEEUR`, has no file after July 2017, and the daily records of its 2017 files are all flat
(observed), so these may be folders that are no longer written (inferred). No two folders differ
only in case (observed). The tool upper-cases a name typed in one case and takes a name typed in
mixed case as written.

**Months count from 00**: January is `00` (documented).

| What | Key | Certainty and notes |
|---|---|---|
| ticks, one day | `<F>/<YYYY>/<MM>/<DD>_ticks.bi5` | key documented; observed for the sample; USD/JPY ticks start 2003-05-04 (observed, see `metadata/`); that every trading day has a file: unknown |
| minute candles, one day | `<F>/<YYYY>/<MM>/<DD>/{BID,ASK}_candles_min_1.bi5` | observed for the sample (a Saturday has a file too, all flat except for `BTCUSD`); inferred for other instruments |
| minute candles, one month | `<F>/<YYYY>/<MM>_candles_min_1.bi5` | observed for USD/JPY 2025 (all twelve months); ASK and BID in one file (see below); when it appears: unknown |
| hourly candles, one month | `<F>/<YYYY>/<MM>/{BID,ASK}_candles_hour_1.bi5` | observed; completed months only |
| daily candles, one month | `<F>/<YYYY>/<MM>/{BID,ASK}_candles_day_1.bi5` | observed; completed months only |
| daily candles, one year | `<F>/<YYYY>/{BID,ASK}_candles_day_1.bi5` | observed; completed years only; every year from 1986 for USD/JPY, from 1973 for EUR/USD |
| both sides, one year | `<F>/<YYYY>/candles_{day,hour}_1.bi5` | observed for USD/JPY 2025; ASK and BID in one file (see below); inferred for other instruments and years |

When files are written (observed 2026-12-10, from the modification times in the listings of
USD/JPY, `AAPLUSUSD` and `BTCUSD` for October to December 2026, and of the year-level files
of six instruments):

- **A day's tick and minute files** were written within half an hour after the UTC day
  ended. The current day has no file.
- **Month-level hour and day files** were written on the 1st of the next month, between 22:00
  and 23:25 UTC (also `BTCUSD`'s files of July to November 2026). The current month has
  **no** hourly or daily candle file, only ticks and per-day minute files.
- **Year-level daily files** exist for **complete years only**: the current year has none.
  When a year's file first appears after the year ends is unknown: the files of 2023, 2024
  and 2025 all carry a modification time of 22 or 23 July 2026 (see the next bullet). For
  USD/JPY (observed on 2026-12-10) a year before 2003 has only the year-level daily files
  (1986-2002), and from 2003 a completed year has month files too. The whole listing of
  2027-01-01 held month-level daily files of the years before 2003 as well.
- **A year an instrument stopped in has no year-level file** (observed for one folder):
  `BAYGnDEEUR` has month-level daily files for January to July 2017, nothing after, and no
  year file for 2017, while its 2015 and 2016 year files exist. The year an instrument
  started in can have one (`NVDAUSUSD`, whose files begin in January 2017, has a 2017 year
  file). So the tool asks for a year's daily candles as the one year file only 31 days after
  the year (`YEAR_FILE_DAYS`), and where the bucket has no year file for a year from 2003 on
  it fetches that year's month files instead (`layout.month_files`).
- **Files are written again later.** Every tick file listed for 2024 and 2025 (USD/JPY), for
  2012 (EUR/USD) and for January to mid-July 2026 was last written on 22 or 23 July 2026: the
  history was rewritten in bulk. Six tick files of early November 2026 were written again on
  13 November. Whether a rewrite changed a file's content is unknown: this project has no
  earlier copy to compare. `verify` compares the files you hold with the bucket's checksums.
- The tool's 3-day settle rule (`SETTLE_DAYS` in `layout.py`) is **its own margin**, not a
  Dukascopy rule: it fetches a file only once the last day it covers is 3 days old. The times
  above say a file normally exists well within that; they also say no margin of days rules
  out a later rewrite. A file the bucket lacks is recorded as absent once it is settled; a
  year-level file is asked for, and so can be recorded absent, only 31 days after its year
  (`YEAR_FILE_DAYS`), because when it is first written was not observed.

## Candle records

Hourly, daily and minute files (`BID_` / `ASK_` prefixed) are LZMA ("LZMA alone") compressed
sequences of **24-byte big-endian records**, `>IIIIIf` (observed: all 246 candle files of the
sample; the wiki does not describe candle files):

| field | type | meaning |
|---|---|---|
| seconds | uint32 | seconds from the start of the file's period (see below) |
| open, close, low, high | uint32 | price times the instrument's scale |
| volume | float32 | volume of that side (see "Volume") |

Time base (observed, UTC, the sample):

- minute files: start of the day, 1,440 records;
- hour files: start of the month, 24 records per day, steps of 3,600 s (696, 720 and 744
  records observed; 672 for a February of 28 days inferred);
- day files: start of the month (28, 30 and 31 records observed; 29 inferred) or of the
  year (365, or 366 in a leap year), steps of 86,400 s.

Every candle file of the sample holds its whole period, contiguous from the period's start,
also in an instrument's first, partial year (observed; inferred for other files). A period
with no trading is a flat record (open = close = low = high = the last price, volume 0;
observed for the weekends of the sample); the reverse does not hold, as the next paragraph and
"The daily bar's day" show. In
the daily files from 2012 on (observed): every Saturday is flat for the FX pairs, the metals,
the indices and the stock; the stock's Sundays are flat too; **`BTCUSD` trades at weekends**,
and only some of its Saturdays are flat.

**The last record of a month file** (observed). A month-level daily file written since
August 2026 ends with a flat record for the month's last day, and a month-level hourly file
with a flat record for the last hour (23:00 of the last day), whatever was traded:

- daily: EUR/USD and `BTCUSD` for each month from July to November 2026, and all 13
  instruments for July and November 2026. `BTCUSD` trades every day; for EUR/USD the hourly
  file of November 2026 shows 23 traded hours on Monday 2026-11-30, whose daily record is
  flat at the close of the day before;
- hourly: `BTCUSD` for July to October 2026 (the hour before the last is traded), and all 13
  instruments for November 2026.

The same files for January to June 2026 (EUR/USD and `BTCUSD` daily, `BTCUSD` hourly for
June) do not end that way, except where the month's last day is a Saturday (EUR/USD: January
and February 2026); they were last written on 2026-07-22, with the bucket's rewrite of that
month. The files from July 2026 on were written once, on the 1st of the following month
(22:00 to 23:25 UTC), and July's had not been written again by 2026-12-10. So the record
looks like a placeholder for a period that was not complete when the file was made (inferred).
Whether a later rewrite fills it in, and whether the year-level file of 2026 will carry the
same record for the 31st of each month, is unknown. The year-level daily files of the sample
end with a traded 31 December where the market was open (observed).

What follows for a user: daily candles of the newest year come from the month files, so the
last day of each month since July 2026 is such a row, and `export --drop-flat` removes it as
if the market had been closed. `export` says on standard error when a month file of July 2026
or later that it reads ends with a flat record (`export.PLACEHOLDER_FROM`); it cannot tell a
placeholder from a market that was closed. The day's minute candles have the day.

Order of the price fields is **open, close, low, high**, not the usual OHLC (observed: the
daily record matched the tick aggregate field by field for all 13 instruments on 2025-07-02,
below). Whether every instrument and timeframe uses the same order is inferred.

**Open or close outside low..high.** 7 of the 97 year-level daily files of the sample have
records whose open or close lies outside low..high: AUD/USD, NZD/USD and USD/CAD 2003, and
XAU/USD and XAG/USD 1999 and 2000, 5 to 52 records each, by up to about 2% of the price
(observed). Every such record is dated before the instrument's tick history starts; low is
never above high; and no month-level daily, hourly or minute file of the sample has one
(observed). What those old daily bars were built from is unknown. The tool decodes and exports
them as they are, and `export` says how many rows are affected.

What this project's decoder checks on every record, as its own assumptions and not as
properties of the files: the time is a whole number of steps, inside the period, and later than
the record before; low is not above high; the volume is a finite number (not NaN, not
infinite; neither was found in 27 million volumes of the files fetched for this document). A
volume below zero is not refused (see "Ticks"). A candle file that unpacks to more records
than its period has steps is refused. It does **not** check that records are contiguous.

**Container sizes** (observed, the sample): every file declares a 4 MiB LZMA dictionary and its true
unpacked size. The largest tick file found by listing twenty busy instrument-years (XAU/USD,
2026-02-02; 3,849,691 bytes) unpacks to 16,924,580 bytes (16.1 MiB), 846,229 ticks. The decoder
refuses a tick file that unpacks to more than 64 MiB, and any file whose header asks for more than
128 MiB of memory: both are this project's limits, not properties of the format.

### Files that carry both sides

The monthly minute file and the year-level `candles_{day,hour}_1.bi5` have no side in their
name, and **this project does not read them**. Three of them were fetched once, on 2026-12-10,
to see what they hold (observed; USD/JPY 2025: the year's daily file, the year's hourly file
and the minute file of July):

- They unpack to 14,600, 350,400 and 1,785,600 bytes: **40 bytes for each step of the
  period** (365 days, 8,760 hours, 44,640 minutes), with **no time field**: a record's time is
  its position in the file.
- A record is **the ASK candle, then the BID candle**, each `>IIIIf`: open, close, low, high,
  volume. Read that way, every record compared equals the side files: all 365 days of the two
  year-level daily files, the 744 hours of July in the two month-level hourly files, and the
  1,440 minutes of 2025-07-02 in the two per-day minute files. Read with the BID candle
  first, none does.

That other instruments and years are laid out the same is inferred. The folder of USD/JPY
2025 holds the twelve monthly minute files and the two year-level files beside the two daily
files with a side; all sixteen were last written on 2026-07-23 (observed).

## The daily bar's day

Observed on 2025-07-02, for all 13 instruments of the sample: the BID daily record equals, on
open, close, low and high, the aggregate of the ticks of that **UTC calendar day**, each minute
record with ticks equals the aggregate of that minute's ticks, and the daily volume equals the
sum of the tick volumes of that side. The same held for EUR/USD and XAU/USD on 2003-06-10,
2012-02-14 and 2020-02-18, with one exception: on 2012-02-14 XAU/USD's daily **volume** is
about twelve times the sum of its tick volumes, and 22 of its minute records show trading in
minutes that have no tick (prices equal; observed, unexplained).

The daily record compared with the 24 hourly records of the same UTC day (open, high, low,
close; observed):

- **July 2025**: equal on every day, for all 13 instruments and the seven more, and equal to
  no window starting at 21:00 or 22:00 the day before (except the stock, whose session fits
  inside all three windows).
- **November 2026**: equal on every day but the last, for all 13 instruments. The record of
  Monday 2026-11-30 is flat although the hourly records of that day show trading: see "The
  last record of a month file".
- **February 2020**: equal on every day for 12 instruments; `BTCUSD` differed on 13 of 29
  days: the Fridays (close), the Sundays (open, high, low) and the five Saturdays, where the
  daily record shows trading and the hourly file has no traded hour.
- **February 2012 and June 2003**: the FX pairs' daily record differs from the hourly records
  on Fridays (close) and Sundays (open, high or low) and equals them on the other days (17
  of the 25 or 26 days that are not Saturdays; NZD/USD in February 2012 differed on one Sunday
  only). The metals and
  `USA500IDXUSD` differed on more days in February 2012 (XAU/USD: 6 days of 25 equal).

So the daily bar is the UTC calendar day in the recent samples, and something else around the
weekend in the older ones. Dukascopy's JForex manual says daily candles follow an instrument's
trading session
(<https://wiki.dukascopy.com/en/manuals/jforex4-desktop/trading-sessions-logic>; documented
for JForex, not for the bucket). What the bucket's files do for other instruments and years is
unknown beyond these samples.

Hourly records compared with the 60 minute records of the hour (open, high, low, close and
volume; observed): equal for every hour of the sampled days in 2003, 2020 and 2025, with one
exception: XAG/USD on 2003-06-10, whose minute file is 1,440 flat records while its hourly
file shows 21 traded hours and its daily record is not flat (unexplained). On 2012-02-14 not
for every hour (USD/JPY and XAG/USD 22 hours of 24, on prices alone 23; AUD/USD 23;
XAU/USD 10).

This project therefore does not build bars from other bars and does not claim to reproduce
Dukascopy's daily candle.

## Prices and scale

A stored price is an integer; real price = integer / scale (documented: the wiki's "point
value", 100,000 for most FX pairs, 1,000 for JPY pairs, "varies" for indices and commodities,
to be confirmed with Dukascopy). The scale is **not in the files and not in the metadata files
read here** (observed; `PeriodsByChunks.bi5`, below, is not decoded, so it is not ruled out).
The table in `src/fx_tick_fetch/instruments.json` is **not this project's own**: it is the
"decimal factor" of 18 instruments from the instrument metadata of dukascopy-node v1.49.0, a
third-party decoder (MIT licence; see `THIRD_PARTY_NOTICES.md`), and Dukascopy does not
document it. For anything else pass `--scale`. **All 18 entries were checked on 2026-12-10**:
with the table's scale, the daily close of 2025-07-02 decodes to a price of the size the
instrument traded at that day (observed; a check of the order of magnitude, which is what a
wrong power of ten would break, not a proof of the last digit). For the 11 of them in the
sample the same holds for the middle price of every sampled year, back to 1973 for EUR/USD
(observed): no change of scale over time was seen. By the same reading `AAPLUSUSD` fits a
scale of 1,000 and `BTCUSD` of 10 (inferred; neither is in the table), and so does the one
daily file decoded of `NVDAUSUSD` and of `TSLAUSUSD` with 1,000.

**Stock prices are not adjusted for splits** (observed for `AAPLUSUSD`: its 4-for-1 split of
31 August 2020 is in the daily file as a fall to about a quarter between two trading days).
Whether dividends or other corporate actions are reflected is unknown.

## Ticks

Daily tick files: LZMA, then 20-byte big-endian records `>IIIff`: milliseconds from the start of
the UTC day, ask, bid, ask volume, bid volume (documented). That the "LZMA alone" container is
the one used is observed; the wiki calls it a "raw LZMA stream". The wiki warns that older files
may count from the start of the hour (documented). The tick files of the sample, 2003, 2012 and
2020 among them, all count from the start of the day: their times rise through the whole day
and agree with the minute records (observed); whether hour-based files exist elsewhere in the
bucket is unknown. The decoder refuses a file whose times run backwards or reach a full day; an
old hour-based file whose times stay inside the first hour would not be caught.

A volume can be below zero (observed): nine tick files of early 2008 hold 71,159 ticks with
one, three files each of `USDJPY` (2008-01-30, 02-06 and 02-13; 4,156 ticks), `EURJPY` (the
same three days; 21,676) and `EURAUD` (2008-02-06, 02-07 and 02-13; 45,327). Four minute
files of the same weeks hold 321 candles with one: `USDJPY` BID of 01-30 (one candle, volume
`-11`), `EURJPY` ASK of 02-06, and `EURAUD` ASK of 02-06 and 02-13. No other file in the
whole histories of fifty instruments has one, and none there has a volume that is not a
number or is infinite (read on 2027-01-01: [coverage.md](coverage.md)). The decoder keeps
such ticks and candles, and `export` writes them unchanged and says how many rows are
affected. A volume that is not a number, or is infinite, is refused.

## `metadata/`

Not documented. Observed 2026-12-10 unless a bullet says otherwise.

- `metadata/Instruments.bi5`: **not compressed**. Repeated `uint16 length` + name: 1,512 names,
  a subset of the 2,704 folders (it lacks, for example, Hong Kong stocks). No scales.
- `<F>/metadata/HistoryStart.bi5` (64 bytes, not compressed; read for 22 instruments): four
  big-endian `int64` pairs of (period in ms, first time in ms since the epoch). For USD/JPY:
  60,000 -> 2003-05-04 21:01 (minute), 86,400,000 -> 1986-02-10 (day), 3,600,000 ->
  2003-05-04 22:00 (hour), 0 -> 2003-05-04 21:00:00.626 (ticks). A file of the same name
  exists at `metadata/HistoryStart.bi5`; what it holds is unknown here (it is not decoded; it
  may be the same table for every instrument). The times are not always real: for `AAPLUSUSD`,
  `BTCUSD`, `NVDAUSUSD` and `TSLAUSUSD` the minute entry is 2000-01-01 00:00, years before
  their first tick in 2017 (observed), so `info` shows a first time the files do not bear out.
  They can also be **later** than the files (observed 2027-01-01, from the whole listing of
  fifty folders): `DEUIDXEUR` and four other indices state a first tick of 2013-01-01 and have
  data from 2012-01-19, `EURUSD` states 1973-03-01 for daily candles and has them from
  1972-05-23. The table is in [coverage.md](coverage.md).
- `metadata/cachechange/<YYYY>/<MM>/<DD>.bi5`: small LZMA files dated the day they were written,
  naming an instrument (the one seen: EUR/USD) and time ranges. They look like the bucket's
  revision markers (inferred from their name and content); that published files are written
  again is observed from their modification times (see "When files are written"). What a
  marker's ranges mean exactly is unknown.
- `metadata/PeriodsByChunks.bi5`: 112 bytes, purpose unknown.

## Volume

Candle volume is the sum of the tick volumes of the same side (observed for the 13 instruments
on 2025-07-02; one exception is noted under "The daily bar's day").
The wiki calls tick volume "millions of base currency units" (documented). The median volume
of a tick in the sample's tick files (observed): about 1 to 2 for the FX pairs of 2012, 2020
and 2025, over 20 for EUR/USD on 2003-06-10, 0.0001 to 0.03 for the metals and the indices,
about 0.01 for the stock and 0.000002 for `BTCUSD`. Read as millions of units those are sizes
a best bid or ask can offer, so nothing here contradicts the wiki (inferred). A tick's volume
is the size quoted at that moment, and a candle's the sum of those sizes: not what was traded.
Read volume as relative activity only.
