# Third-party notices

## Price scales: dukascopy-node v1.49.0

`fx_tick_fetch/instruments.json` (in the repository: `src/fx_tick_fetch/instruments.json`)
lists, for 18 instruments, the number a stored price is divided by (the "decimal factor").
Those numbers were taken from the instrument metadata of the `dukascopy-node` package,
**version 1.49.0 only**, which was released under the MIT licence reproduced below; the
display name beside each (`EUR/USD`, ...) is the one that metadata gives too. No other
dukascopy-node code or data is used.

dukascopy-node's repository licence changed on 2026-12-02: its default branch now carries a
commercial-use revenue-share licence that applies to releases from v1.52.0 on that include it
(the v1.52.0 tag and npm package published before the change still say MIT), and its text says
earlier MIT grants keep applying. Nothing from v1.52.0 or later is used here, and nothing in
this project may be taken from those versions without reading their licence first.

```
MIT License

Copyright (c) 2022 Leonid Pyrlia

Permission is hereby granted, free of charge, to any person obtaining a copy
of this software and associated documentation files (the "Software"), to deal
in the Software without restriction, including without limitation the rights
to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
copies of the Software, and to permit persons to whom the Software is
furnished to do so, subject to the following conditions:

The above copyright notice and this permission notice shall be included in all
copies or substantial portions of the Software.

THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
SOFTWARE.
```
