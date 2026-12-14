"""PyInstaller entry: a plain script, so the package keeps its relative imports."""
import sys

from ferry.__main__ import main

if __name__ == "__main__":
    sys.exit(main())
