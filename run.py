#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""统一入口，避免折腾 PYTHONPATH。

    python run.py "各站点 GMV 是多少"
    python run.py --mock "..."
    python run.py --serve
"""

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))

from sqlagent.cli import main  # noqa: E402

if __name__ == "__main__":
    sys.exit(main())
