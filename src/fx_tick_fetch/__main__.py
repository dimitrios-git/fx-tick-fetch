"""``python -m fx_tick_fetch``: the same as the ``fx-tick-fetch`` command."""

import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())
