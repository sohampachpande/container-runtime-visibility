#!/usr/bin/env python3
"""Command-line entry point."""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from src.ingestion.retain_events import main

if __name__ == "__main__":
    main()
