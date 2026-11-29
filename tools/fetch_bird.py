#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""下载 BIRD dev 集（约 346MB），带断点续传与进度。

数据不入 git（见 .gitignore 的 data/bird/）。
"""

from __future__ import annotations

import sys
import time
import urllib.request
from pathlib import Path

URL = "https://bird-bench.oss-cn-beijing.aliyuncs.com/dev.zip"
ROOT = Path(__file__).resolve().parent.parent
TARGET = ROOT / "data" / "bird" / "dev.zip"


def main() -> int:
    TARGET.parent.mkdir(parents=True, exist_ok=True)
    have = TARGET.stat().st_size if TARGET.exists() else 0

    request = urllib.request.Request(URL, headers={"User-Agent": "Mozilla/5.0"})
    if have:
        request.add_header("Range", f"bytes={have}-")

    with urllib.request.urlopen(request, timeout=60) as response:
        total = int(response.headers.get("Content-Length") or 0) + have
        mode = "ab" if have and response.status == 206 else "wb"
        if mode == "wb":
            have = 0
        print(f"开始下载 {total / 1024 / 1024:.0f} MB（已有 {have / 1024 / 1024:.0f} MB）", flush=True)
        downloaded = have
        last = time.time()
        with TARGET.open(mode) as fh:
            while True:
                chunk = response.read(1024 * 256)
                if not chunk:
                    break
                fh.write(chunk)
                downloaded += len(chunk)
                now = time.time()
                if now - last > 2:
                    pct = downloaded / total * 100 if total else 0
                    print(f"  {downloaded / 1024 / 1024:6.0f} MB / {total / 1024 / 1024:.0f} MB "
                          f"({pct:5.1f}%)", flush=True)
                    last = now

    print(f"完成：{TARGET}（{TARGET.stat().st_size / 1024 / 1024:.0f} MB）")
    return 0


if __name__ == "__main__":
    sys.exit(main())
