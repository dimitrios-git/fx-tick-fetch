# The store

Everything the tool keeps lives in one folder: `./fx-tick-data`, or `$FX_TICK_FETCH_DIR`, or
`--dir PATH` (written before the command). The folder can be deleted and rebuilt, and it
ignores itself for git (the tool creates a `.gitignore` containing `*` unless one is already
there): never commit it, because the
files in it are Dukascopy's.

```
fx-tick-data/
  EURUSD/2024/00/15_ticks.bi5       a file, exactly as the bucket has it, read-only
  EURUSD/2024/00/15/BID_candles_min_1.bi5
  index.csv                         one line per decision
  requests.log                      one line per request
  instruments.txt                   the bucket's folder names, from `instruments`
  .replaced/EURUSD/2024/00/15_ticks.bi5.0f3a9c1d2b4e
                                    an older version of a file, from `verify --refetch`
  .lock                             held while a fetch runs
  .gitignore
```

## `index.csv`

`key,size,etag,fetched`, with a header, written by Python's `csv` module (so lines end in
CRLF). `size` is the byte size of the held file, or **-1** for "the bucket had no such file
when it was asked" (a weekend, a holiday, a time before the instrument's data starts or after
it ends). `etag` is the bucket's ETag without quotes; `fetched` is the UTC time of the
decision.

Rules the tool keeps:

- A key is **held** only if the index says so *and* the file is on disk with that size. A file
  that disappears or changes size is fetched again; `verify` reports it. `stats` counts what
  the index records, and says how many of those files are missing or changed on disk.
- A file is recorded absent only when its last day is old enough to be settled (3 days; for
  a year-level daily file, 31 days after its year). A newer file that is missing is simply not
  published yet and is asked for again next time. `--refetch-absent` asks again for files
  already recorded absent.
- A year-level daily file recorded absent does not say the year has no daily candles: the
  bucket has no year file for a year an instrument stopped in. For a year from 2003 on the
  tool then uses the year's month files, each held or absent on its own line.
- Several lines for one key are normal (a refetch): the last one wins.
- A line is read only if it has four fields, its key is made of parts of ASCII
  letters, digits, `_`, `.` and `-` joined by `/` (no part `.` or `..`, no `/` at either end),
  and its size is `-1` or 1 to 18 ASCII digits, with no sign and no spaces. A line of more
  than four fields is read by its first four when the fourth is a time as the tool writes it
  (`2026-12-10T08:30:00Z`): a later version may add columns after `fetched` (none with a
  line end in it: the index is read one line at a time), and a reader ignores those it does
  not know. Any other line (one cut short by a crash, one the CSV reader refuses) is
  skipped, and `stats` says how many there are. A file such a line recorded is fetched
  again by the next run that asks for it: if the line's first field can still be read as a
  key, what earlier lines said of that file (that it is absent, say) no longer counts
  either; and if the line was cut short inside its key, no file whose key starts with what
  is left of it counts as absent any more. A line the CSV reader refuses is not looked into
  at all: what earlier lines said of its file stands. The line itself stays (the index is
  only ever added to) and does no harm; `stats` goes on counting it.
- The month folder in a key counts from 00, as in the bucket: `EURUSD/2024/00/` is January
  2024.
- Folder names keep the bucket's case: nearly all are upper case, a few have lowercase letters.

## `requests.log`

`<UTC time> <GET|LIST|ERROR> <key or prefix> <bytes>`: each request the tool made. A request
that failed is logged as `ERROR`; AWS may still bill it. `stats` adds the lines up. A listing
of the bucket's root is logged with the key `(root)`, a `ping` as `(ping)`. Requests made by
`ping` and `info` in a store folder that does not exist yet are not logged: the commands that
only read never create the folder.

What the log does not show:

- A failure before any request left for the bucket (no credentials, a single sign-on session
  that is not logged in, a role the AWS client may not assume, an AWS setup that cannot be
  used) is not a request to the bucket and is not logged. The tool asks the AWS client
  whether it sent anything, so a call is logged as soon as one attempt of it left.
- boto3 retries a request that failed on the way, up to five times (six attempts in all): the
  log has one line for the call, not one for each attempt.
- A request cut off by Ctrl-C is not logged.
- A download that broke while the file was being read is an `ERROR` line with 0 bytes: what
  had arrived by then is not counted.
- If the log itself cannot be written (a full disk), the tool says so once on standard error
  and carries on, so a download AWS already sent is not thrown away; that run's requests are
  then not all in the log.

## Safety

- Files are written to `<name>.part`, flushed, made read-only and renamed, so a half-written
  file is never one the store holds. A `<name>.part` left behind (the process was killed, or
  interrupted while it cleared up after a failed write) is not one either: it is replaced
  when that file is next fetched. Read-only is a guard against accidents, not a condition:
  on a file system that refuses the change (FAT, some network shares) the file is kept as it
  is.
- To delete the folder, use the force option of the tool in hand, because the files are
  read-only: `rm -rf` on Linux and macOS.
- On Windows a read-only file refuses to be deleted as it is (this project's CI saw "Access
  is denied"). To delete the folder there, use the force option of the tool in hand, for
  example PowerShell's `Remove-Item -Recurse -Force`. The tool itself replaces a held file
  without that problem: it makes the old one writable first.
- Two fetches on one store cannot run at once: the second stops and says so. The other
  commands do not wait for the lock: they never touch the index or a data file, they only add
  lines to `requests.log` (and `instruments` replaces `instruments.txt` whole). `verify
  --refetch` writes, and takes the lock like a fetch.
- `verify --refetch` replaces a held file that changed in the bucket or is damaged. A file the
  index lists but the folder lacks is also fetched again by `ticks` and `candles`.
- `.replaced/` holds the versions that `verify --refetch` found changed, each under its own
  key with the first 12 hex digits of its MD5 added, read-only. Nothing reads them and nothing
  removes them: compare them, then delete the folder when you like. A damaged file is not
  kept. No instrument's folder has a dot in its name.
- Daily candles fetched while their year is running come as month files; once the year's own
  file is held, that one is read and the month files are not. `verify` leaves them out and
  says how many: a fetch of their days brings the year file, so they could not be replaced.
- The tool refuses keys with `..`, absolute paths and odd characters, so nothing a bucket
  returns can write outside the folder. A folder name from a listing that is not letters,
  digits, `_` and `-` is not printed, cached in `instruments.txt` or fetched.
- Folder names keep the bucket's letter case. On a disk that ignores case (the default on
  macOS and Windows) two names that differ only by case would share a folder; among the
  bucket's 2,702 instrument folders of December 2026 no two do.
- The folder is yours, and the tool trusts what is already in it. It follows symbolic links
  inside it (an instrument folder linked to another disk works), so do not point it at a
  folder that someone you do not trust can write to.

## Compatibility

The index and log format is version 1 and stays readable by every later release. A change that
could not be would be named in the changelog before it shipped.
