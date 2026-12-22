# Security policy

## Supported versions

Only the latest release on PyPI is supported. Fixes land in a new release; older releases
are not patched.

## Reporting a vulnerability

Report it privately through GitHub's private vulnerability reporting:
<https://github.com/dimitrios-git/fx-tick-fetch/security/advisories/new>

Please do not open a public issue or pull request for a vulnerability. Say which version
you tested, what you did, and what happened. Do not include AWS credentials or Dukascopy
data files.

This is a one-maintainer project. Reports are handled on a best-effort basis: expect an
acknowledgement within about a week, not a guaranteed time to a fix. There is no bug bounty.
Credit in the release notes is given if you want it.

## In scope

- How the tool handles credentials. It reads them through boto3's standard chain and never
  writes them anywhere: not to the store, not to `requests.log`, not to output.
- Path handling in the store: a bucket key or an instrument name must not be able to read
  or write outside the store directory.
- Decoding of downloaded files. Everything fetched from the bucket is treated as untrusted
  input: a malformed or hostile file must fail cleanly, not crash the process in a way
  that corrupts the store, exhaust memory without bound, or execute anything.
- The release pipeline (`.github/workflows`): publishing is by PyPI trusted publishing with
  no long-lived tokens, and every action is pinned to a commit. (One of them, PyPI's
  publishing action, then runs a container image that its publisher tags with that commit:
  the pin names the image and does not fix its content.)

## Out of scope

- Dukascopy's data, bucket, availability and terms of use.
- AWS charges. The bucket is requester-pays and the cost is on your account; the tool's
  `--max-mb` and `--max-listings` caps are safeguards, not a billing guarantee.
- A store folder that someone else can write to. The tool trusts what is already in its
  store folder and follows symbolic links inside it.
- Vulnerabilities in dependencies that have no effect on this tool (report those upstream).
