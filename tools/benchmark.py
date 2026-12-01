#!/usr/bin/env python3
"""归档服务性能基准（应用侧耗时，容器内同款调用路径）。

测三项：
  1. 冷启动到可接请求：build_app + lifespan 完成（建库连接/播种/留存策略计算）；
  2. 首次整表回读：GET /archives/{id}/full 的应用处理耗时；
  3. 一次配平勘误：POST /archives/{id}/corrections 的应用处理耗时（含复原+校验+落库）。

用法：
  python tools/benchmark.py --db data/legacy_800.db --key data/legacy_800.full.json
"""

import argparse
import json
import shutil
import tempfile
import time

from fastapi.testclient import TestClient

from app.main import create_app


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", required=True)
    ap.add_argument("--key", help="生成器写出的全套读数答案（用于核对回读正确性）")
    ap.add_argument("--correction-meters", type=int, default=20,
                    help="配平勘误改动的表数（取答案中前 N 个表各 +1，再做流向补偿）")
    args = ap.parse_args()

    workdir = tempfile.mkdtemp(prefix="bench_")
    db_path = f"{workdir}/water.db"
    shutil.copyfile(args.db, db_path)

    t0 = time.perf_counter()
    app = create_app(db_path)
    with TestClient(app) as client:
        t_startup = time.perf_counter() - t0

        # 先确认留存策略（同时打印规模）
        net = client.get("/network").json()
        pol = net["retention_policy"]
        print(f"network: nodes={len(net['nodes'])} meters={pol['total_meters']} "
              f"kept={pol['kept_count']} dropped={len(pol['dropped_meter_ids'])}")

        # 1) 首次整表回读（冷态：进程内第一次复原）
        t0 = time.perf_counter()
        resp = client.get("/archives/1/full")
        t_full_cold = time.perf_counter() - t0
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["balanced"] is True

        # 再来一次热态做对照
        t0 = time.perf_counter()
        client.get("/archives/1/full")
        t_full_warm = time.perf_counter() - t0

        # 2) 配平勘误：取一条链路上的若干表统一 +w（沿流向的补偿保持配平）
        #    简单稳妥的做法：对"第一个日档"全部读数统一加 delta 必然配平，
        #    但为了模拟真实勘误（只列部分表），改为沿一条 source->sink 路径加 delta。
        meters = net["meters"]
        sources = {n["node_id"] for n in net["nodes"] if n["kind"] == "source"}
        sinks = {n["node_id"] for n in net["nodes"] if n["kind"] == "sink"}
        out_edges = {}
        for m in meters:
            out_edges.setdefault(m["from_node"], []).append((m["to_node"], m["meter_id"]))
        cur = next(iter(sources))
        path = []
        guard = 0
        while cur not in sinks:
            guard += 1
            if guard > len(meters):
                raise SystemExit("构造勘误路径失败")
            nxt, mid = out_edges[cur][0]
            path.append(mid)
            cur = nxt
        delta = 3
        correction = {mid: body["full_readings"][mid] + delta for mid in path}

        t0 = time.perf_counter()
        resp = client.post("/archives/1/corrections", json={"readings": correction})
        t_correction = time.perf_counter() - t0
        assert resp.status_code == 201, resp.text
        new_id = resp.json()["archive_id"]

        # 3) 失衡勘误（整批退回路径，同样要走复原+校验）
        bad_mid = path[0]
        t0 = time.perf_counter()
        resp_bad = client.post(
            "/archives/1/corrections",
            json={"readings": {bad_mid: body["full_readings"][bad_mid] + 1}},
        )
        t_reject = time.perf_counter() - t0
        assert resp_bad.status_code == 400, resp_bad.text

        # 正确性核对：回读 == 答案；勘误档 == 答案沿路径 +delta
        if args.key:
            with open(args.key, encoding="utf-8") as fh:
                key = json.load(fh)
            day1 = key["days"][0]["full_readings"]
            got = client.get("/archives/1/full").json()
            assert got["full_readings"] == day1, "回读与全套答案不一致"
            src = got["source"]
            assert all(v in ("stored", "reconstructed") for v in src.values())
            stored = set(got["full_readings"]) - {
                m for m, s in src.items() if s == "reconstructed"
            }
            assert stored == set(key["kept_meter_ids"]), "stored/reconstructed 标注错误"
            fixed = client.get(f"/archives/{new_id}/full").json()["full_readings"]
            expect = dict(day1)
            for mid in path:
                expect[mid] += delta
            assert fixed == expect, "勘误档回读不符合预期"
            print("correctness: readback == answer key, correction chain verified OK")

    print("\n== 应用侧耗时（秒） ==")
    print(f"冷启动到可接请求          : {t_startup:.4f}")
    print(f"首次整表回读（冷态）      : {t_full_cold:.4f}")
    print(f"再次整表回读（热态对照）  : {t_full_warm:.4f}")
    print(f"配平勘误（发新档）        : {t_correction:.4f}")
    print(f"失衡勘误（整批退回）      : {t_reject:.4f}")
    budget = {"startup": t_startup, "full_cold": t_full_cold, "correction": t_correction}
    ok = all(v < 2.0 for v in budget.values())
    print(f"\n三项 2 秒预算：{'全部达标' if ok else '未达标'}")


if __name__ == "__main__":
    main()
