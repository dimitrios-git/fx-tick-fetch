# fx-tick-fetch

[![CI](https://github.com/dimitrios-git/fx-tick-fetch/actions/workflows/ci.yml/badge.svg)](https://github.com/dimitrios-git/fx-tick-fetch/actions/workflows/ci.yml)
[![PyPI](https://img.shields.io/pypi/v/fx-tick-fetch)](https://pypi.org/project/fx-tick-fetch/)
[![Python](https://img.shields.io/pypi/pyversions/fx-tick-fetch)](https://pypi.org/project/fx-tick-fetch/)
[![Licence: MIT](https://img.shields.io/badge/licence-MIT-blue.svg)](https://github.com/dimitrios-git/fx-tick-fetch/blob/main/LICENSE)

A command-line tool that fetches the **tick** and **minute, hourly and daily candle** files
Dukascopy publishes for FX, metals, indices, commodities, bonds, crypto, stocks and ETFs
(about 2,700 instruments), from the requester-pays S3 bucket that Dukascopy describes on its own wiki. It
tells you what a download will cost **before** it starts, **refuses to download more than a
cap you set**, keeps what it fetched so nothing is downloaded twice, checks every file against
the bucket's checksum, and decodes the files to CSV with exact decimal prices.

It is for people who need price history for testing trading systems and want to get it the way
Dukascopy documents, from their own AWS account, knowing the cost first. **You need an AWS
account, not a Dukascopy one**: the tool asks for AWS credentials and nothing else.

> **Not affiliated with, endorsed by or sponsored by Dukascopy.** This repository contains no
> price data and no Dukascopy material: only code that asks Dukascopy's published bucket for
> files, with your own AWS credentials, on your own AWS bill.

## Dukascopy's terms

The data is published by Dukascopy, which has terms of use for its website. **This project
assumes they apply to what you fetch, and so should you unless Dukascopy tells you
otherwise.** Read them before you fetch anything:

- Terms of use: <https://www.dukascopy.com/swiss/english/legal-pages/terms-of-use/>
- Important disclaimer: <https://www.dukascopy.com/swiss/english/legal-pages/important-disclaimer/>
- Their description of the bucket: <https://wiki.dukascopy.com/en/development/data-export/>

Among other things, the terms limit use of the site to "your own non-commercial use" and
restrict redistributing it or building databases from it. Whether, and how, those terms cover
what you fetch with this tool, and what you then do with the files, is for you to read and
decide. This project gives no legal advice and no permission on Dukascopy's behalf. The terms
call the site and what it contains provided "as is", and say Dukascopy does not guarantee its
accuracy or completeness: check the data before you trust a result built on it.

Do not republish the files this tool downloads, and do not commit them: the store folder
ignores itself for git (a `.gitignore` it creates, unless the folder already has one).

## Install

Python 3.11 or newer.

```
pipx install fx-tick-fetch        # or: uv tool install fx-tick-fetch
```

**You need an AWS account**
([sign up with AWS](https://signin.aws.amazon.com/signup?request_type=builderId)) with a
payment method that is set up and verified, and an access key for it: the steps are below.
The bucket is requester-pays: AWS bills **your** account. No Dukascopy account, login or
platform is involved: every request goes to the S3 bucket, signed with your AWS credentials.
(Read Dukascopy's terms all the same: see above.)

> **The technical details.** The tool takes AWS credentials of your own, set up the usual
> boto3 way (environment variables, `~/.aws/credentials`, a profile):
> <https://docs.aws.amazon.com/boto3/latest/guide/credentials.html>. The identity needs two
> permissions: `s3:ListBucket` on the bucket `cfg-public-proper-wallaby` and `s3:GetObject` on
> its files. The tool stores no credential of yours: not in the store folder, not in a log.
> The requests go where the AWS client sends them: if `AWS_ENDPOINT_URL`,
> `AWS_ENDPOINT_URL_S3` or an `endpoint_url` in `~/.aws/config` names another address (a local
> S3 emulator, say), they go there, and the tool's messages still say "AWS".

### If you have an AWS account, but no access key yet

This starts from an AWS account you can sign in to. Opening one is AWS's own sign-up
(linked above), which asks for a payment method and verifies it; it is not covered here.

One way that works from there. It was done twice with this tool in December 2026, and the
names in quotes are what the AWS console showed then: the console changes, the steps stay.

1. **Create a user for this tool alone.** Open the IAM console
   (<https://console.aws.amazon.com/iam/>), "IAM users", "Create user". Give it a name,
   for example `fx-tick-fetch`, and leave "Provide user access to the AWS Management
   Console" unticked. Press "Next" on the permissions page without choosing anything, then
   "Create user".
2. **Give the user the two permissions and nothing else.** Open the new user, "Add
   permissions", "Create inline policy". In the policy editor switch from "Visual" to
   "JSON", replace what is there with this, press "Next", give the policy a name, for
   example `fx-tick-fetch-read`, "Create policy":

   ```json
   {
     "Version": "2012-10-17",
     "Statement": [
       {"Effect": "Allow", "Action": "s3:ListBucket", "Resource": "arn:aws:s3:::cfg-public-proper-wallaby"},
       {"Effect": "Allow", "Action": "s3:GetObject", "Resource": "arn:aws:s3:::cfg-public-proper-wallaby/*"}
     ]
   }
   ```

3. **Create an access key.** On the user's page: "Security credentials", "Create access
   key". Choose "Command Line Interface (CLI)", tick the confirmation below it, "Next",
   then "Create access key" (the description is optional and can stay empty). The last
   page shows the access key and, this once only, the secret access key: copy both before
   you press "Done".
4. **Put the two values into `~/.aws/credentials`**, without quotes, and close the file to
   other users (`chmod 600 ~/.aws/credentials`). On Windows the file is
   `%USERPROFILE%\.aws\credentials`.

   ```ini
   [default]
   aws_access_key_id = THE-ACCESS-KEY
   aws_secret_access_key = THE-SECRET-ACCESS-KEY
   ```

5. `fx-tick-fetch ping` now answers `ok`.

At step 3 the console advises against a key that does not expire and names other ways.
This one needs nothing else installed, and with the policy above the key can list and read
this one bucket, on your bill, and nothing else in your account. Delete the user in IAM
when you no longer need it.

## A first run

Does the account work? One cheap request:

```
$ fx-tick-fetch ping
ok: the credentials work and the bucket answers
```

What would four days of USD/JPY ticks cost? A dry run lists the bucket, counts the files and
their size, prints an estimate, and downloads nothing:

```
$ fx-tick-fetch ticks USDJPY 2025-07-01 2025-07-04 --dry-run
4 files: 0 already held, 0 known to be absent, 4 to download (1.5 MB), 0 not in the bucket
estimated AWS cost: under $0.01 for 1.5 MB, 4 GET and 1 LIST request (at $0.02 to $0.09 per GB transferred; an estimate, AWS bills you: see README)
dry run: nothing was downloaded. AWS bills the listings and, on a real run, the transfer: see README, Cost.
```

Fetch them, then the daily candles that cover the same month (for a finished year that is
one file per side for the whole year), then write a CSV:

```
$ fx-tick-fetch ticks USDJPY 2025-07-01 2025-07-04
…
downloaded 4 files (1.5 MB); 0 recorded as not in the bucket
$ fx-tick-fetch candles USDJPY 2025-07-01 2025-07-31 --timeframe 1d
…
downloaded 2 files (9.4 KB); 0 recorded as not in the bucket
$ fx-tick-fetch export candles USDJPY 2025-07-01 2025-07-04 --timeframe 1d --drop-flat
time_ms,open,high,low,close,volume
…one row per day: the time, four prices and the volume
4 rows from 1 file
```

The files go to `./fx-tick-data` in the directory you run the commands from: run the later
commands from the same place, or set `FX_TICK_FETCH_DIR` (see "The store"). Run the same
fetch again and it makes no request at all: every file is already held. (Left out above: the
plan, estimate and progress lines of the two fetches, and the rows. This repository carries no
Dukascopy data, not even as an example.)

## Commands

Days are UTC, written `YYYY-MM-DD`. An instrument is written `EUR/USD` or `EURUSD`; indices
`DEU.IDX/EUR` or `DEUIDXEUR`; a stock by its folder, `NVDAUSUSD` or `TSLAUSUSD`
(`fx-tick-fetch instruments NVDA` finds a folder by part of its name, in any case). The
bucket's folder names are case-sensitive: a name typed in one case is upper-cased, which fits
all but a few; a folder with lowercase letters in it (`BAYGnDEEUR`) must be typed exactly so.

| Command | What it does |
|---|---|
| `ping` | One cheap request: do your credentials work? |
| `instruments [PATTERN]` | List the bucket's instrument folders (about 2,700: FX, metals, indices, commodities, bonds, crypto, stocks and ETFs), marking those with a built-in price scale. The list is saved in the store; `--refresh` asks the bucket again. |
| `info INSTRUMENT` | When the bucket says each kind of data starts (real data can lie [earlier](https://github.com/dimitrios-git/fx-tick-fetch/blob/main/docs/coverage.md#the-buckets-start-dates)), and what is newest. |
| `ticks INSTRUMENT START END` | Fetch every tick of the days. |
| `candles INSTRUMENT START END` | Fetch candles: `--timeframe 1m` (default), `1h` or `1d`; `--side BID`, `ASK` or `both` (default). |
| `export ticks\|candles INSTRUMENT START END` | Decode what is held into CSV, to standard output or `--out FILE`. Fetches nothing: files of the range that are not held are named on standard error, and the exit code is still 0 (`gaps` is the check). |
| `stats` | What the store holds and how many requests were made. No request. |
| `verify` | Are the held files intact on disk, and still what the bucket has? `--all`, `--sample N`, `--random --seed N`, `--offline`. `--refetch` fetches again what is not, and keeps the old version of what changed. |
| `gaps ticks\|candles INSTRUMENT START END` | Which files of a range are held, known absent, or not held (files too new to fetch are listed apart and do not count). For candles: `--timeframe` and `--side` (default BID), as for `export`. No request. |

`ticks` and `candles` also take `--dry-run` (list only, download nothing) and `--max-mb N`
(default 100): over the cap, nothing is downloaded and the exit code is 3. Their other
options and every exit code are in
[docs/commands.md](https://github.com/dimitrios-git/fx-tick-fetch/blob/main/docs/commands.md).

Options of `export`: `--timeframe`, `--side` (default BID), `--drop-flat` (leave out records
with no trading), `--out FILE` (written whole or not at all; `-` is standard output),
`--scale N` (see "Good to know" below).

### Output

- ticks: `time_ms,ask,bid,ask_volume,bid_volume`
- candles: `time_ms,open,high,low,close,volume` (BID or ASK side)

`time_ms` is milliseconds since the Unix epoch, UTC. Prices are exact decimals. Volume is
Dukascopy's: use it as relative activity only (see `docs/data-format.md`).

`--out FILE` writes the same bytes on every system, with `\n` line ends. What is printed to
standard output follows the system: on Windows, Python ends each printed line with `\r\n`.

## Cost

The bucket is **requester-pays**: AWS bills the account whose credentials make the request,
not Dukascopy and not this project. You pay for the requests and for the data transfer. The
price is AWS's and it changes, so this section gives a measured example and the rates to check,
not a promise. AWS's own pages: <https://aws.amazon.com/s3/pricing/> and
<https://docs.aws.amazon.com/AmazonS3/latest/userguide/RequesterPaysBuckets.html>.

**Two real examples.** The first, measured in December 2026, you can reproduce, without
downloading anything, with
`fx-tick-fetch ticks USDJPY 2003-05-04 2026-12-06 --dry-run --max-mb 100000`. The second was
downloaded in full: fifty instruments (thirteen currency pairs, metals, oil, gas and
cryptocurrencies, eight indices, twenty-one stocks), each with its ticks and its minute,
hourly and daily candles of both sides. The downloads took under three hours in all.

| What | Files | Size | Requests | With transfer at USD 0.02/GB | With transfer at USD 0.09/GB |
|---|---|---|---|---|---|
| Every tick of USD/JPY since 2003 | 7,372 | 2.17 GB | 7,372 GET, 284 listings | about **USD 0.05** in all | about **USD 0.20** in all |
| The whole history of fifty instruments | 813,469 | 55.58 GB | 813,469 GET, about 31,400 listings | about **USD 1.59** in all | about **USD 5.48** in all |

Which instruments, from when to when the bucket has each kind of file for them, and what the
download showed:
[docs/coverage.md](https://github.com/dimitrios-git/fx-tick-fetch/blob/main/docs/coverage.md).

Two rates apply, depending on where the files go. To a computer outside AWS (your own
machine), AWS's list price for data leaving AWS for the internet is about USD 0.09 per GB. To
a machine in another AWS region it is about USD 0.02 per GB, which is the figure Dukascopy's
wiki works with (its own EUR/USD example: 2.6 GB for about USD 0.06). AWS's pricing page lists
the first 100 GB per month to the internet as free, pooled across an account's services. On the
one account where it was looked at, in December 2026, that allowance covered this bucket's
files: the bill's line for 27 GB of them read
`$0.000 per GB - data transfer out under the monthly global free tier`, and only the requests
were charged. Do not count on it for an account that uses the allowance elsewhere, or past
100 GB. Requests are cheap: roughly USD 0.0004 per 1,000 GET and USD 0.005 per 1,000 listings.
The current rates are on AWS's pricing page under Europe (Ireland), the bucket's region,
whichever region you are in. A "GB" here is 2^30 bytes, the unit AWS's S3 pricing page defines
for storage, and a "MB" 2^20.

So one liquid pair's whole tick history costs cents to a few tens of cents. Dukascopy's wiki
puts the entire archive at about 400 GB in about 20 million files; at the wiki's rate that is
about USD 16, at USD 0.09 per GB it is tens of dollars. The same pair's minute candles for the
same years are about 70 MB (`candles USDJPY 2003-05-04 2026-12-06 --side BID --dry-run`), and
its daily candles since 1986 are under 1 MB.

What the tool does about it:

- **`--max-mb`** and **`--dry-run`**, above: the cost is known before a file is downloaded.
- **Never twice**: a file already held, or known to be absent (a weekend), is not requested
  again. `requests.log` in the store records each request the tool makes, failed ones
  included, and the bytes of each file it downloaded, once the store folder exists (so not a
  first `ping` or `info` in a new folder).

Before a big run: do a `--dry-run`, then fetch one month, and look at your AWS billing the next
day to see what your account was actually charged. Set an AWS budget alert on the account you
use.

## The store

Files are kept in `./fx-tick-data` (or `$FX_TICK_FETCH_DIR`, or `--dir PATH` written before the
command: `fx-tick-fetch --dir PATH stats`), exactly as the bucket has them and read-only, so a
better decoder can be written later without fetching again. The paths are the bucket's own, in
which the month folder counts from 00: `USDJPY/2025/06/` is July 2025. Details, guarantees and
the file formats of the index and log: [docs/store.md](https://github.com/dimitrios-git/fx-tick-fetch/blob/main/docs/store.md).

## What the files hold

Dukascopy documents the bucket only in outline: its wiki describes the daily tick files of
currency pairs (it speaks of "~20-30 folder names") and mentions neither the candle files nor
stocks, bonds or crypto; of indices and commodities it says that their point value varies and
has to be confirmed. What is known about the file layouts, each
statement marked documented, observed, inferred or unknown, is in
[docs/data-format.md](https://github.com/dimitrios-git/fx-tick-fetch/blob/main/docs/data-format.md).
What follows from it for prices and candles, when you use the data, is in
[docs/caveats.md](https://github.com/dimitrios-git/fx-tick-fetch/blob/main/docs/caveats.md).

## Good to know before you rely on it

- **Unofficial.** This is not a Dukascopy client. The bucket and its layout are theirs and can
  change without notice; the footer of their own wiki says its information "may be incomplete
  or outdated".
- **A price's scale is not in the files**, so nothing in a file can tell you a wrong one. 18
  common instruments have theirs built in; for any other, `export` refuses until you pass
  `--scale N`.
- **Stock prices are not adjusted for splits**: a split is in the files as a fall in price
  (seen for Apple's of August 2020).
- **The newest files are not fetched by default.** A file is fetched only once the last day it
  covers is at least 3 days old (UTC dates), and a range that reaches a newer file is refused
  as a whole; `--allow-recent` overrides it.
- **Hourly and daily candle files exist only for finished months.** A period with no trading
  is a flat record with no volume (`export --drop-flat` leaves flat records out), and every
  month file examined that was written since August 2026 ends with one for the month's last
  day (daily candles) or last hour (hourly candles), whatever was traded.
- **A daily bar is Dukascopy's own**: in the files examined it is not always the UTC calendar
  day.
- **Published files are written again.** `ticks` and `candles` never ask about a file you
  hold, so a rewritten one stays as it was. `verify` compares the files you hold with the
  bucket's checksums and tells you which have changed; `verify --all --refetch` fetches them.
- **`export` to standard output is not all-or-nothing.** A decode error halfway leaves the
  rows already written. `--out FILE` writes nothing on failure or Ctrl-C: no new file, and a
  file of that name from an earlier run is left as it was.
- **The library is not a stable API yet.** The command line is the interface; the modules may
  change before 1.0.

The points about the data in full, and more of them:
[docs/caveats.md](https://github.com/dimitrios-git/fx-tick-fetch/blob/main/docs/caveats.md).
Those about the tool:
[docs/commands.md](https://github.com/dimitrios-git/fx-tick-fetch/blob/main/docs/commands.md).

## Development

```
uv sync
uv run pytest --cov            # no network, no credentials, no real data
uv run ruff check && uv run ruff format --check && uv run mypy
```

The tests use a fake bucket and synthetic files. See [CONTRIBUTING.md](https://github.com/dimitrios-git/fx-tick-fetch/blob/main/CONTRIBUTING.md).

A question about using the tool is as welcome as a bug report: both go to the
[issues](https://github.com/dimitrios-git/fx-tick-fetch/issues/new/choose). A vulnerability
goes to the private form named in [SECURITY.md](https://github.com/dimitrios-git/fx-tick-fetch/blob/main/SECURITY.md).

## Licence

MIT, see [LICENSE](https://github.com/dimitrios-git/fx-tick-fetch/blob/main/LICENSE). The licence covers this code only, not Dukascopy's data.
