"""Module entrypoint allowing `python -m release_notes`."""

import sys

from .cli import main

if __name__ == "__main__":
    sys.exit(main())
