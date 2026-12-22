# Twenty instruments in full: what the bucket held in December 2026

On 2026-12-12 the whole history of twenty instruments was downloaded with this tool, to test
the tool on complete histories and to see what the bucket holds: every tick file, and the
minute, hourly and daily candle files of both sides, from each instrument's first day to
2026-12-08 (ticks and minute candles) or to the end of November 2026 (hourly and daily
candles). This page is what that showed. It is a snapshot of one day: the bucket is
Dukascopy's and can change. It gives dates, counts and sizes, and no prices.

| Folder | What | Ticks from | Minute from | Hourly from | Daily from | Files | Ticks | Size |
|---|---|---|---|---|---|---:|---:|---:|
| `EURUSD` | EUR/USD | 2003-05-04 | 2003-05-04 | 2003-05-04 | 1973-03-01 | 25,318 | 520,629,988 | 2.54 GB |
| `USDJPY` | USD/JPY | 2003-05-04 | 2003-05-04 | 2003-05-04 | 1986-02-10 | 25,282 | 519,224,748 | 2.31 GB |
| `GBPUSD` | GBP/USD | 2003-05-04 | 2003-05-04 | 2003-05-04 | 1986-02-10 | 25,290 | 528,269,100 | 2.30 GB |
| `XAUUSD` | gold, XAU/USD | 2003-05-05 | 2003-05-05 | 2003-05-05 | 1999-06-03 | 25,227 | 754,029,931 | 3.17 GB |
| `BTCUSD` | Bitcoin, BTC/USD | 2017-05-07 | 2017-05-07 | 2017-05-07 | 2017-05-07 | 10,601 | 492,591,184 | 1.73 GB |
| `USATECHIDXUSD` | US tech index (NASDAQ-100) | 2013-01-01 | 2011-09-19 | 2011-09-18 | 1990-11-07 | 15,692 | 690,087,041 | 3.12 GB |
| `DEUIDXEUR` | German index (DAX) | 2013-01-01 | 2013-09-30 | 2013-09-30 | 2013-09-30 | 14,078 | 286,778,980 | 1.21 GB |
| `USA500IDXUSD` | US 500 index (S&P 500) | 2012-01-16 | 2011-09-19 | 2011-09-18 | 1980-01-02 | 15,967 | 199,258,880 | 0.91 GB |
| `USA30IDXUSD` | US 30 index (Dow Jones) | 2013-01-01 | 2013-09-30 | 2013-09-30 | 2013-09-30 | 14,116 | 440,580,083 | 1.98 GB |
| `AAPLUSUSD` | Apple | 2017-01-26 | 2017-01-17 | 2017-01-26 | 2017-01-26 | 9,985 | 161,269,505 | 0.56 GB |
| `NVDAUSUSD` | Nvidia | 2017-01-26 | 2017-01-19 | 2017-01-26 | 2017-01-26 | 9,981 | 166,516,253 | 0.59 GB |
| `TSLAUSUSD` | Tesla | 2017-01-26 | 2017-01-19 | 2017-01-26 | 2017-01-26 | 9,981 | 146,429,424 | 0.57 GB |
| `MSFTUSUSD` | Microsoft | 2017-01-26 | 2017-01-26 | 2017-01-26 | 2017-01-26 | 9,689 | 158,671,479 | 0.57 GB |
| `AMZNUSUSD` | Amazon | 2017-01-26 | 2017-01-19 | 2017-01-26 | 2017-01-26 | 9,981 | 109,611,399 | 0.41 GB |
| `SAPDEEUR` | SAP | 2015-04-16 | 2015-04-16 | 2011-01-03 | 2011-01-03 | 11,903 | 70,636,077 | 0.36 GB |
| `SIEDEEUR` | Siemens | 2015-04-20 | 2015-04-20 | 2011-01-03 | 2011-01-03 | 11,892 | 72,260,863 | 0.37 GB |
| `ALVDEEUR` | Allianz | 2015-04-09 | 2015-04-09 | 2011-01-03 | 2011-01-03 | 11,922 | 61,351,656 | 0.33 GB |
| `VOW3DEEUR` | Volkswagen | 2015-04-14 | 2015-04-14 | 2011-01-03 | 2011-01-03 | 11,907 | 63,830,946 | 0.34 GB |
| `BMWDEEUR` | BMW | 2015-03-24 | 2015-03-24 | 2011-01-03 | 2011-01-03 | 11,964 | 68,125,486 | 0.36 GB |
| `DBKDEEUR` | Deutsche Bank | 2015-03-25 | 2015-03-25 | 2011-01-03 | 2011-01-03 | 11,959 | 74,045,682 | 0.36 GB |
| **all twenty** | | | | | | **292,735** | **5,584,198,705** | **24.07 GB** |

A "GB" is 2^30 bytes. "Files" counts all four kinds and both sides. "Ticks" is the number of
tick records in the tick files. Every instrument's files reach the last day asked for, with
one exception, below.

## Reading the table

- **What "from" means.** For ticks and minute candles it is the day of the first file. For
  hourly and daily candles it is the day of the first candle that has a volume or a price
  range: a file can begin with flat records.
- **Daily candles reach back furthest.** EUR/USD has daily candles from 1973, thirty years
  before its first tick. The daily candles of the two US indices from 1990 and 1980 have
  prices and a volume of zero: the first with a volume is of 2011-04-15 (`USATECHIDXUSD`)
  and 2011-09-18 (`USA500IDXUSD`).
- **The kinds do not start together.** The six German stocks have hourly and daily candles
  from 2011-01-03, and ticks and minute candles only from spring 2015. `USATECHIDXUSD` and
  `USA500IDXUSD` have minute and hourly candles from September 2011, and ticks from 2013 and
  2012. `DEUIDXEUR` and `USA30IDXUSD` have ticks from 2013-01-01, and candles only from
  2013-09-30.
- **The bucket's own start file is not always the first file.** For the minute candles of
  four of the five US stocks and of `BTCUSD` it gives 2000-01-01 (`fx-tick-fetch info` prints
  the date as it finds it). The stocks' first minute file is of 2017-01-17 or 2017-01-19, a
  few days before their first tick; Bitcoin's is of 2017-05-07, the day of its first tick.
- **One hole.** `MSFTUSUSD` has no minute file after 2026-07-22, on either side: 139 days to
  2026-12-08, while its ticks and its hourly and daily candles go on. The other nineteen
  have a minute file for every day from their first one to the last day asked for. `gaps`
  shows such days as known absent.
- **Tick files exist for trading days only.** Of the days asked for, 22,624 have no tick
  file (weekends and holidays, for the most part); the tool records them as absent and does
  not ask again.

## What was checked

| Step | Result |
|---|---|
| The download: 80 runs of `ticks` and `candles`, sixteen files at a time | 292,735 files, 24.07 GB, in 55 minutes; 292,735 GET requests and 11,502 listings, none failed. The dry runs before it had said 292,735 files and 24.07 GB |
| The same 80 commands again | nothing to download, and not one request made |
| `gaps`, for every instrument, kind and side | nothing missing that the bucket has |
| `verify --all` | 292,735 of 292,735 files fine, on disk and against the bucket's listing |
| The volume fields of all 79,669 tick files, read raw | below zero in three files, all `USDJPY`, early 2008; none that is not a number or is infinite |
| The volume fields of all 213,066 candle files, read raw | below zero in one record, a `USDJPY` BID minute of 2008-01-30; none that is not a number or is infinite |

The three `USDJPY` tick files and that candle are described in
[data-format.md](data-format.md), under Ticks. A first form of this test, on one pair's ticks,
found the tick files; the export of everything found the candle. The tool refused such files
then. It now keeps them, writes their rows unchanged and counts them.

## The bucket as a whole

`fx-tick-fetch instruments` listed 2,702 instrument folders on 2026-12-12, as on 2026-12-10.
By the form of the name, each folder counted once, under the first form in this list that it
has: 794 end in `USUSD` (stocks and funds listed in the US), 568 are six capital letters
(currency pairs, metals and cryptocurrencies among them), 45 hold `IDX` (indices), 45 hold
`CMD` (commodities), 13 end in `TR` and a currency (bonds), and most of the rest are stocks of
other countries, named by country and currency (`SAPDEEUR`). Eighteen names have two of the
forms: sixteen with one letter before `USUSD` (`FUSUSD`) are six capital letters too, and
`IDXXUSUSD` and `USDIDX` hold `IDX`. The twenty of this page are well under one in a hundred
of the folders, and they say nothing certain about the others: `info INSTRUMENT` and a
`--dry-run` do, for a few listings each.
