# Commands: options, exit codes, and what else to know

The [README](../README.md) lists the commands with their main options and says how an
instrument is written and what the CSV looks like. This page has the other options of
`ticks` and `candles`, the options of `export`, the exit codes, and three things to know
about how the tool behaves. What to know about the data itself is in
[caveats.md](caveats.md).

## Options

Options of `ticks` and `candles`:

- `--max-mb N` (default 100): the sizes come from the bucket's listings (one per month; for
  daily candles of a finished year, one per year file), so the total is known **before** a
  single file is downloaded. Over the cap, nothing is downloaded and the exit code is 3.
- `--max-listings N` (default 600): the listings are requests too, one for each month, or
  year file, of the range that is not held yet, and at most one more, which asks which years
  the instrument has. A range that could need more than N is refused before the first
  request (exit code 3), so a mistyped year cannot send thousands of them. A whole history
  since 2003 needs under 300, one per month. (The listing of the years follows the first
  listing that comes back empty: a misspelled name is told after two requests, and a year
  the instrument has nothing for is not asked about month by month.)
- `--dry-run`: list only; print the number of files, the megabytes and an estimated cost,
  and download nothing.
- `--jobs N` (default 4, at most 16): files downloaded at once. The cap is checked on the whole
  plan first, so parallel downloads cannot spend more.
- `--allow-recent`: also fetch files whose last day is under 3 days old (see below).
- `--refetch-absent`: ask the bucket again for files recorded as not in it.

Options of `verify` with `--refetch`, which fetches again every file it finds changed in the
bucket, damaged or missing on disk (of the files checked: a sample of 50 unless `--all`):

- A version that changed is first copied to `.replaced/` in the store (see
  [store.md](store.md)), and the run ends by saying how many of those files hold other records
  and how many hold the same records packed differently.
- `--max-mb N` (default 100) and `--jobs N` (default 4) work as they do for a fetch. Over the
  cap nothing is copied or downloaded.
- A file the bucket no longer lists is left as it is, and the exit code is 1.
- `--offline` and `--refetch` cannot be given together.

To keep a store up to date: fetch the new days, then run `verify --all --refetch`. A file
recorded as not in the bucket is not among the files held, so `verify` does not ask about it:
`--refetch-absent` on a fetch does.

Options of `export`: `--timeframe`, `--side` (default BID), `--drop-flat` (leave out records
with no trading), `--out FILE` (written whole or not at all; `-` is standard output),
`--scale N` (see "Prices" in [caveats.md](caveats.md)).

Every option is written in full: a shortened one (`--dry` for `--dry-run`) is refused. A `~`
at the start of `--dir`, of `FX_TICK_FETCH_DIR` and of `--out` is your home folder, also
where the shell leaves it as typed (`--dir=~/x`, a quoted value, a crontab); `./~` is a
folder named `~`.

## Exit codes

| Code | Meaning |
|---|---|
| 0 | Done. |
| 1 | `verify` or `gaps` found something: a changed or damaged file, settled files not held. With `--refetch`, `verify` gives 1 only for what it could not replace. |
| 2 | Wrong arguments (an empty `--dir`, reversed days), an output that cannot be written (`--out`, or a redirect onto a full disk), or any other expected failure; the message says which. |
| 3 | Over `--max-mb` or `--max-listings`: nothing was downloaded. |
| 4 | AWS or the network: no credentials, refused, no answer. |
| 5 | A file does not decode: it is not what its name says. |
| 6 | The store cannot be used: locked by another run, unwritable. |
| 70 | An internal error: something the tool did not expect, which is a defect of the tool or of a library under it, not of your command. One line says so and where to report it; Python's traceback follows. |
| 130 | Interrupted (Ctrl-C). A fetch of several files first finishes the downloads in flight (with `--jobs 1` the one in flight is dropped); what was stored is kept: run it again to carry on. A second Ctrl-C, or the first one when a failure has already stopped the run, ends it at once: the failure is printed first, and the exit code is still 130. |
| 141 | The reader of the output closed the pipe (`export … \| head`). |

## Good to know

- **The newest files are not fetched by default.** A file is fetched only once the last day it
  covers is at least 3 days old (UTC dates), and a range that reaches a newer file is refused
  as a whole (exit code 2; the message names the newest day or month that qualifies).
  This is a safety margin chosen by this tool, not a Dukascopy rule. `--allow-recent` overrides
  it. A file that does not exist yet is not recorded as absent: it is asked for again next
  time. A file fetched early is kept like any other; if the bucket writes it again later,
  `verify` is what tells you. `verify --refetch` replaces it. `verify` leaves out a month's
  file of daily candles once the year's file is held: from then on that one is read.
- **`export` to standard output is not all-or-nothing.** A decode error halfway leaves the
  rows already written. `--out FILE` writes nothing on failure or Ctrl-C: no new file, and a
  file of that name from an earlier run is left as it was. (A process that is killed outright,
  or interrupted in the instant it clears up after a failure or a Ctrl-C, can leave a
  `FILE.<8 characters>.part` behind; so can a clean-up that the system refuses, and on Windows
  a Ctrl-C in the instant that file is made: delete it. A Ctrl-C in the instant the finished
  file is put in place comes too late: the exit code is 130, and FILE is the new export.)

  On success FILE is replaced by a new file that was written beside it, so its folder must be
  writable. A FILE that cannot be opened for writing (a read-only one, say) is refused before
  the export starts.

  The new file belongs to whoever runs the export. It gets an existing FILE's permission bits
  and, where the system allows it, its group and (on Linux) its access-control list; where the
  group or the list cannot be passed on, the group gets no more than everybody else had.
  (Inside a user namespace, which is where a rootless container, a sandbox such as bubblewrap
  or Flatpak and a systemd unit with `PrivateUsers=yes` run, a group shown as 65534 (`nogroup`
  or `nobody`) counts as one that cannot be passed on: that number stands for every group the
  namespace has no number for. A FILE shared with such a group is therefore cut back to what
  everybody else may do on every export made in there, also in a set-group-id folder. In such
  a folder, set the group's bits again with `chmod`. Anywhere else the new file belongs to
  your own group: give it back to the old group from outside (`chgrp`, then `chmod`). Or make
  the export outside to begin with.)

  A new file that replaces an existing FILE can be read and written by its owner alone until
  all its rows are written (on Linux, and on macOS as far as its permission bits go: the tool
  does not read the access-control lists of macOS); a FILE that is new is made as any new file
  is. Another name of the same file (a hard link) keeps the old content. A FILE that is a
  symbolic link is refused: name the file it points to, or use `--out -` and redirect. A range
  of which the store holds nothing is not a failure: FILE then holds the header line alone.
- **In a shell loop, stop on failure yourself.** The tool handles Ctrl-C and exits 130, so a
  `for` loop in bash carries on with the next instrument. Write
  `fx-tick-fetch ticks "$i" … || break`.
