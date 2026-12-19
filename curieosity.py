#!/usr/bin/env python3
"""Run Curieosity in the terminal: python curieosity.py <command>   (see `python curieosity.py --help`).

The code is in backend/curieosity_core/; this only puts backend/ on the import path
(where prompts.md, prompts.py and tokens.py live, shared with the web app).
Install what it needs once:  pip install -r requirements-cli.txt
"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), "backend"))

from curieosity_core.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
