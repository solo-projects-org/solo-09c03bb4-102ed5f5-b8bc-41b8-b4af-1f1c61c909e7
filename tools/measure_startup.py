#!/usr/bin/env python3
"""单独测量冷启动到可接请求的应用侧耗时（lifespan 完成即开始接请求）。

用法：python tools/measure_startup.py --db data/legacy_800.db
"""

import argparse
import shutil
import tempfile
import time

from fastapi.testclient import TestClient

from app.main import create_app


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--runs", type=int, default=5)
    args = ap.parse_args()

    times = []
    for _ in range(args.runs):
        workdir = tempfile.mkdtemp(prefix="startup_")
        db_path = f"{workdir}/water.db"
        shutil.copyfile(args.db, db_path)
        t0 = time.perf_counter()
        app = create_app(db_path)
        with TestClient(app) as client:
            # lifespan 已跑完：留存策略、森林、叶消元顺序全部就绪
            elapsed = time.perf_counter() - t0
            assert client.get("/network").status_code == 200
        times.append(elapsed)
    print(f"cold startup over {args.runs} runs (seconds):")
    print("  runs:", [round(t, 4) for t in times])
    print(f"  min={min(times):.4f}  max={max(times):.4f}  avg={sum(times)/len(times):.4f}")
    assert all(t < 2.0 for t in times), "冷启动超过 2 秒预算"
    print("  budget < 2.0 s: OK")


if __name__ == "__main__":
    main()
