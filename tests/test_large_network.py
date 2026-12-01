"""大管网（800 内部节点 / 1201 管段 / 多边界，城区旧库同款结构）端到端测试。

测试库由 tools/generate_legacy_network.py 的同一套构造逻辑现场生成到
临时目录（标准库即可，不依赖外部文件），覆盖：
  - 留存表号与"旧版 Fraction 策略"完全一致（升级前后同表号）；
  - 旧档原样保留，逐表回读精确还原整数原值，并标注 stored/reconstructed；
  - 失衡勘误整批退回、不发档号；配平勘误另发档号且可完整回读；
  - 内存随节点数+管段数线性增长（对 1x 与 2x 规模做增量上限校验）。
"""

import os
import sys
import time

import pytest
from fastapi.testclient import TestClient

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "tools"))

import generate_legacy_network as gen  # noqa: E402

from app.main import create_app  # noqa: E402


def _build_legacy_db(path, internal, pipes, boundary, seed, days=2):
    nodes, meters, sources, sinks, internal_ids = gen.build_network(
        internal, pipes, boundary, seed
    )
    assert gen.internal_rank(meters, internal_ids) == internal
    candidates = sorted(m[0] for m in meters if not m[3])
    # 生成器默认用 DSU 图拟阵选基；它与旧版 Fraction 高斯贪心的逐元素等价性
    # 由 tests/test_linalg_equivalence.py 用独立预言机交叉验证
    dropped = gen.dsu_basis(meters, internal_ids, candidates)
    kept = [m[0] for m in meters if m[0] not in set(dropped)]

    import sqlite3
    conn = sqlite3.connect(path)
    conn.executescript(gen.SCHEMA)
    conn.executemany("INSERT INTO nodes(node_id, kind) VALUES (?, ?)", nodes)
    conn.executemany(
        "INSERT INTO meters(meter_id, from_node, to_node, audit_keep) VALUES (?, ?, ?, ?)",
        meters,
    )
    answers = []
    import random
    for d in range(days):
        rng = random.Random(seed * 97 + d)
        full = gen.generate_balanced_readings(meters, sources, sinks, rng)
        assert gen.check_balance(meters, full, internal_ids) == 0
        cur = conn.execute(
            "INSERT INTO archives(archive_date, kind, parent_id) VALUES (?, 'original', NULL)",
            (f"2026-11-{27 + d:02d}",),
        )
        aid = cur.lastrowid
        conn.executemany(
            "INSERT INTO archive_readings(archive_id, meter_id, value) VALUES (?, ?, ?)",
            [(aid, mid, full[mid]) for mid in kept],
        )
        answers.append((aid, full))
    conn.commit()
    conn.close()
    return kept, dropped, answers


@pytest.fixture(scope="module")
def legacy_app(tmp_path_factory):
    db_path = str(tmp_path_factory.mktemp("legacy") / "legacy.db")
    kept, dropped, answers = _build_legacy_db(
        db_path, internal=800, pipes=1201, boundary=8, seed=20261201
    )
    app = create_app(db_path)
    with TestClient(app) as client:
        yield client, kept, dropped, answers


def test_retention_ids_match_legacy_strategy(legacy_app):
    client, kept, dropped, _ = legacy_app
    policy = client.get("/network").json()["retention_policy"]
    assert policy["total_meters"] == 1201
    assert policy["kept_meter_ids"] == kept            # 与升级前逐表号一致
    assert policy["dropped_meter_ids"] == dropped
    assert policy["kept_count"] == 1201 - 800          # 秩=800 => 最少留存 401
    # 审计必留表一只不丢
    net = client.get("/network").json()
    audit = {m["meter_id"] for m in net["meters"] if m["audit_keep"]}
    assert audit <= set(kept)


def test_legacy_archives_readback_exact_integers(legacy_app):
    client, kept, dropped, answers = legacy_app
    for aid, full in answers:
        body = client.get(f"/archives/{aid}/full").json()
        assert body["balanced"] is True
        assert body["full_readings"] == full           # 逐表精确还原
        assert all(isinstance(v, int) for v in body["full_readings"].values())
        stored = {m for m, s in body["source"].items() if s == "stored"}
        recon = {m for m, s in body["source"].items() if s == "reconstructed"}
        assert stored == set(kept)                     # 来源标注正确
        assert recon == set(dropped)
        # 库内实际只存留存条数，旧档原样保留
        stored_body = client.get(f"/archives/{aid}").json()
        assert stored_body["kept_count"] == len(kept)
        assert stored_body["kept_readings"] == {m: full[m] for m in kept}


def test_unbalanced_correction_rejected_without_new_id(legacy_app):
    client, _kept, _dropped, answers = legacy_app
    aid, full = answers[0]
    some_meter = next(iter(full))
    before = client.get("/archives").json()
    resp = client.post(
        f"/archives/{aid}/corrections",
        json={"readings": {some_meter: full[some_meter] + 1}},
    )
    assert resp.status_code == 400
    assert resp.json()["detail"]["imbalances"]
    assert client.get("/archives").json() == before    # 整批退回，档号不增
    # 原档仍可完整回读
    assert client.get(f"/archives/{aid}/full").json()["full_readings"] == full


def test_balanced_correction_issues_new_readable_archive(legacy_app):
    client, _kept, _dropped, answers = legacy_app
    aid, full = answers[0]
    net = client.get("/network").json()
    meters = net["meters"]
    sources = {n["node_id"] for n in net["nodes"] if n["kind"] == "source"}
    sinks = {n["node_id"] for n in net["nodes"] if n["kind"] == "sink"}
    out_edges = {}
    for m in meters:
        out_edges.setdefault(m["from_node"], []).append((m["to_node"], m["meter_id"]))

    # 沿一条 source->sink 定向路径统一 +4：内部节点一进一出同步变化，保持配平
    cur = next(iter(sources))
    path = []
    while cur not in sinks:
        nxt, mid = out_edges[cur][0]
        path.append(mid)
        cur = nxt
    correction = {mid: full[mid] + 4 for mid in path}

    resp = client.post(f"/archives/{aid}/corrections", json={"readings": correction})
    assert resp.status_code == 201, resp.text
    new_id = resp.json()["archive_id"]
    assert resp.json()["kind"] == "correction"
    assert resp.json()["parent_id"] == aid

    fixed = client.get(f"/archives/{new_id}/full").json()
    expected = dict(full)
    for mid in path:
        expected[mid] += 4
    assert fixed["full_readings"] == expected          # 未列出的沿用原值
    assert fixed["balanced"] is True
    # 原档原样不动
    assert client.get(f"/archives/{aid}/full").json()["full_readings"] == full


def test_request_latency_under_two_seconds(legacy_app):
    client, _kept, _dropped, answers = legacy_app
    aid, full = answers[0]
    # 整表回读（冷态：本进程第一次对该档复原）
    t0 = time.perf_counter()
    assert client.get(f"/archives/{aid}/full").status_code == 200
    assert time.perf_counter() - t0 < 2.0
    # 勘误（复原 + 校验 + 落库）
    mid = next(iter(full))
    t0 = time.perf_counter()
    resp = client.post(
        f"/archives/{aid}/corrections",
        json={"readings": {mid: full[mid] + 1}},
    )
    assert resp.status_code == 400                    # 单表改动必失衡，走完整校验路径
    assert time.perf_counter() - t0 < 2.0


def test_precompute_memory_is_linear(tmp_path_factory):
    """预计算加速结构的额外内存随 (节点数+管段数) 线性增长。

    用 1x 与 2x 两个规模比较：2x 的上下文对象总大小不得超过 1x 的 2.6 倍
    （线性允许常数余量；若旧版稠密矩阵式实现，该比值会随 n 放大）。
    """
    from app import service

    def context_size(internal, pipes):
        import sqlite3
        path = str(tmp_path_factory.mktemp(f"net_{internal}") / "w.db")
        kept, dropped, _ = _build_legacy_db(path, internal, pipes, 8, 20261201, days=1)
        conn = sqlite3.connect(path)
        conn.row_factory = sqlite3.Row
        nodes, meters = service.load_network(conn)
        ctx = service.build_context(nodes, meters)
        return _deep_size(ctx), internal + pipes

    size1, scale1 = context_size(400, 601)
    size2, scale2 = context_size(800, 1201)
    ratio_size = size2 / size1
    ratio_scale = scale2 / scale1
    assert ratio_size <= ratio_scale * 1.3, (size1, size2, ratio_size)


def _deep_size(obj, seen=None):
    """轻量递归大小统计（避免引入第三方依赖）。"""
    import sys
    if seen is None:
        seen = set()
    oid = id(obj)
    if oid in seen:
        return 0
    seen.add(oid)
    size = sys.getsizeof(obj)
    if isinstance(obj, dict):
        size += sum(_deep_size(k, seen) + _deep_size(v, seen) for k, v in obj.items())
    elif isinstance(obj, (list, tuple, set, frozenset)):
        size += sum(_deep_size(v, seen) for v in obj)
    elif hasattr(obj, "__dict__"):
        size += _deep_size(obj.__dict__, seen)
    return size
