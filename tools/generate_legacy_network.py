#!/usr/bin/env python3
"""生成"城区管网旧库"样例 SQLite：默认 800 个内部节点、1201 条管段、多个对外边界。

仅使用标准库，可在未安装应用依赖的环境里运行：

    python3 tools/generate_legacy_network.py --out data/legacy_800.db

产物：
  - SQLite 库（nodes/meters/archives/archive_readings，表结构与应用一致）；
  - 与库同目录的 <stem>.full.json：每个预存档的全套原始读数（含未留存表），
    供回读核对使用（应用本身永远拿不到这份"答案"）。

预存档按"旧版策略"落库：用 fractions.Fraction 高斯贪心选极大无关列作为
dropped 集合，只写 kept 读数——模拟升级前服务写出的旧档。

读数生成原理：管网被构造成有向无环分层图（source -> 内部链 -> sink，
所有边按层级向前），每条"源->汇定向行走"给途经各表加同一个正整数 w，
内部节点一次穿入必对应一次穿出，故任意叠加都保持流入=流出；
对随机阶段未覆盖到的边，再补走一条经过它的定向路径，保证读数全正。
"""

import argparse
import json
import os
import random
import sqlite3
from fractions import Fraction

SCHEMA = """
CREATE TABLE IF NOT EXISTS nodes (
    node_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK (kind IN ('source', 'sink', 'internal'))
);
CREATE TABLE IF NOT EXISTS meters (
    meter_id TEXT PRIMARY KEY,
    from_node TEXT NOT NULL REFERENCES nodes(node_id),
    to_node TEXT NOT NULL REFERENCES nodes(node_id),
    audit_keep INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS archives (
    archive_id INTEGER PRIMARY KEY AUTOINCREMENT,
    archive_date TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('original', 'correction')),
    parent_id INTEGER REFERENCES archives(archive_id),
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%SZ', 'now'))
);
CREATE TABLE IF NOT EXISTS archive_readings (
    archive_id INTEGER NOT NULL REFERENCES archives(archive_id),
    meter_id TEXT NOT NULL REFERENCES meters(meter_id),
    value INTEGER NOT NULL CHECK (value >= 0),
    PRIMARY KEY (archive_id, meter_id)
);
"""


class DSU:
    def __init__(self, items):
        self.parent = {x: x for x in items}

    def find(self, x):
        root = x
        while self.parent[root] != root:
            root = self.parent[root]
        while self.parent[x] != x:
            self.parent[x], x = root, self.parent[x]
        return root

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra == rb:
            return False
        self.parent[rb] = ra
        return True


def build_network(n_internal, n_pipes, n_boundary, seed):
    """构造有向无环分层管网，内部子图恰为 2 个连通分量，秩 = n_internal。

    方向约定：source -> 内部节点（编号小 -> 编号大）-> sink，
    因此每条边都落在某条 source->sink 定向路径上，全正配平流必然存在。
    """
    rng = random.Random(seed)
    assert n_boundary >= 4 and n_boundary % 2 == 0, "边界数须为 >=4 的偶数"
    half = n_boundary // 2
    sources = [f"SRC_{chr(ord('A') + i)}" for i in range(half)]
    sinks = [f"DST_{chr(ord('A') + half + i)}" for i in range(half)]
    boundaries = sources + sinks
    internal = [f"J{i:04d}" for i in range(n_internal)]
    internal_set = set(internal)

    nodes = [(s, "source") for s in sources] + [(s, "sink") for s in sinks]
    nodes += [(j, "internal") for j in internal]

    edges = []

    def add(u, v):
        edges.append((u, v))

    split = n_internal // 2
    chain1 = internal[:split]
    chain2 = internal[split:]

    # 1) 内部主链（两条），严格按编号递增定向
    for chain in (chain1, chain2):
        for a, b in zip(chain, chain[1:]):
            add(a, b)

    # 2) 链头必有 source 进水、链尾必有 sink 出水（保证全节点可从源到达、可到汇）
    add(sources[0], chain1[0])
    add(chain1[-1], sinks[0])
    add(sources[-1], chain2[0])
    add(chain2[-1], sinks[-1])

    # 3) 其余边界挂接（散布在两条链上，方向固定为 source->J、J->sink）
    bi = 0
    for b in boundaries:
        for k in range(2):
            chain = chain1 if (bi + k) % 2 == 0 else chain2
            j = chain[rng.randrange(len(chain))]
            if b in sources:
                add(b, j)
            else:
                add(j, b)
        bi += 1

    # 4) 一条边界直达管段（全零列，任何策略都必然留存）
    add(sources[0], sinks[0])

    n_mandatory = len(edges)
    if n_mandatory > n_pipes:
        raise SystemExit(f"管段目标数 {n_pipes} 小于必需管段数 {n_mandatory}")

    # 5) 补足管段：同分量内部节点之间的前向附加边（允许平行边）
    dsu = DSU(internal)
    for u, v in edges:
        if u in internal_set and v in internal_set:
            dsu.union(u, v)
    attempts = 0
    while len(edges) < n_pipes:
        attempts += 1
        if attempts > n_pipes * 200:
            raise SystemExit("无法在不合并内部连通分量的前提下补足管段数")
        i = rng.randrange(n_internal - 1)
        j = i + rng.randrange(1, min(41, n_internal - i))
        u, v = internal[i], internal[j]  # 始终 i<j，保持 DAG
        if dsu.find(u) != dsu.find(v):
            continue  # 跨分量的边会降低秩，跳过
        add(u, v)

    meters = []
    for idx, (u, v) in enumerate(edges):
        mid = f"M{idx:04d}"
        # 审计必留：每 50 只取 1 只（确定性），与图结构无关
        meters.append((mid, u, v, 1 if idx % 50 == 0 else 0))
    return nodes, meters, sources, sinks, internal


def internal_rank(meters, internal):
    """内部节点关联矩阵的秩 = 边界收缩为超点后，并查集的成功合并次数。"""
    dsu = DSU(internal + ["__B__"])
    is_internal = set(internal)
    rank = 0
    for _mid, u, v, _keep in meters:
        ru = dsu.find(u if u in is_internal else "__B__")
        rv = dsu.find(v if v in is_internal else "__B__")
        if dsu.union(ru, rv):
            rank += 1
    return rank


def legacy_columns(meters, internal):
    idx = {n: i for i, n in enumerate(internal)}
    cols = {}
    for mid, u, v, _keep in meters:
        col = [0] * len(internal)
        if v in idx:
            col[idx[v]] += 1
        if u in idx:
            col[idx[u]] -= 1
        cols[mid] = col
    return cols


def legacy_select_independent(columns, candidate_ids):
    """旧版 linalg.select_independent_columns 的等价实现（Fraction 高斯贪心）。"""
    pivots, chosen = [], []
    for cid in candidate_ids:
        v = [Fraction(x) for x in columns[cid]]
        for row, pv in pivots:
            if v[row]:
                factor = v[row] / pv[row]
                v = [a - factor * b for a, b in zip(v, pv)]
        pivot_row = next((i for i, x in enumerate(v) if x), None)
        if pivot_row is not None:
            pivots.append((pivot_row, v))
            chosen.append(cid)
    return chosen


def dsu_basis(meters, internal, candidate_ids):
    """图拟阵并查集贪心：与 Fraction 高斯贪心在同一候选顺序下给出同一组基。"""
    dsu = DSU(internal + ["__BOUNDARY__"])
    chosen = []
    keep = set(candidate_ids)
    for mid, u, v, _keep_flag in meters:
        if mid not in keep:
            continue
        ru = dsu.find(u if u in dsu.parent else "__BOUNDARY__")
        rv = dsu.find(v if v in dsu.parent else "__BOUNDARY__")
        if dsu.union(ru, rv):
            chosen.append(mid)
    return chosen


def generate_balanced_readings(meters, sources, sinks, rng, walks=800):
    """源->汇定向行走叠加：全正、非负整数、每个内部节点严格配平。"""
    internal_set = {m for m in {x for e in meters for x in e[1:3]}
                    if not (m in sources or m in sinks)}
    out_edges = {}
    edge_meters = []
    for mid, u, v, _k in meters:
        out_edges.setdefault(u, []).append((v, mid))
        edge_meters.append(mid)

    readings = {mid: 0 for mid in edge_meters}
    boundary_direct = []
    for mid, u, v, _k in meters:
        if u in sources and v in sinks:
            boundary_direct.append(mid)

    def random_walk():
        s = rng.choice(sources)
        cur, path = s, []
        guard = 0
        while cur not in sinks:
            guard += 1
            if guard > len(internal_set) + 5 or cur not in out_edges:
                return None
            nxt, mid = rng.choice(out_edges[cur])
            path.append(mid)
            cur = nxt
        return path

    # 阶段一：随机行走铺底（未覆盖边由阶段二 BFS 补齐，故无需大量行走）
    for _ in range(walks):
        path = random_walk()
        if path is None:
            continue
        w = rng.randint(1, 9)
        for mid in path:
            readings[mid] += w

    # 阶段二：对仍为 0 的边，各补一条经过它的定向 source->sink 路径。
    # DAG + 链头/链尾挂接保证：任意内部边 u->v，u 可从某 source 到达、v 可到某 sink。
    def reachable_prefix(target):
        """BFS：任一 source -> target 的边序列（父指针回溯）。"""
        parent = {}  # node -> (prev_node, edge_mid)
        queue = list(sources)
        seen = set(sources)
        head = 0
        while head < len(queue):
            node = queue[head]
            head += 1
            if node == target:
                break
            for nxt, mid in out_edges.get(node, []):
                if nxt not in seen:
                    seen.add(nxt)
                    parent[nxt] = (node, mid)
                    queue.append(nxt)
        if target not in seen:
            return None
        path = []
        cur = target
        while cur in parent:
            prev, mid = parent[cur]
            path.append(mid)
            cur = prev
        path.reverse()
        return path

    def reachable_suffix(start):
        """随机沿出边走到任一 sink（DAG 且每个内部节点都有到 sink 的路径）。"""
        cur, path = start, []
        guard = 0
        while cur not in sinks:
            guard += 1
            if guard > len(internal_set) + 5 or not out_edges.get(cur):
                return None
            nxt, mid = rng.choice(out_edges[cur])
            path.append(mid)
            cur = nxt
        return path

    meter_of = {m[0]: m for m in meters}
    for mid in edge_meters:
        if readings[mid] != 0 or mid in boundary_direct:
            continue
        _m, u, v, _k = meter_of[mid]
        prefix = reachable_prefix(u)
        suffix = reachable_suffix(v)
        if prefix is None or suffix is None:
            raise AssertionError(f"边 {mid} 不在任何定向源汇路径上")
        for em in prefix + [mid] + suffix:
            readings[em] += 3

    for mid in boundary_direct:
        readings[mid] = 7
    if any(v < 0 for v in readings.values()) or any(v == 0 for v in readings.values()):
        raise AssertionError("存在零值或负值读数")
    return readings


def check_balance(meters, readings, internal):
    problems = 0
    for n in internal:
        inflow = sum(readings[m[0]] for m in meters if m[2] == n)
        outflow = sum(readings[m[0]] for m in meters if m[1] == n)
        if inflow != outflow:
            problems += 1
    return problems


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True, help="输出 SQLite 路径")
    ap.add_argument("--internal", type=int, default=800)
    ap.add_argument("--pipes", type=int, default=1201)
    ap.add_argument("--boundary", type=int, default=8)
    ap.add_argument("--seed", type=int, default=20261201)
    ap.add_argument("--days", type=int, default=3, help="预生成的配平日档数")
    ap.add_argument("--verify-legacy", action="store_true",
                    help="用旧版 Fraction 高斯预言机交叉核对留存集合（较慢）")
    args = ap.parse_args()

    if os.path.exists(args.out):
        import sys
        print(f"refuse to overwrite existing file: {args.out}", file=sys.stderr)
        raise SystemExit(2)
    os.makedirs(os.path.dirname(os.path.abspath(args.out)), exist_ok=True)

    nodes, meters, sources, sinks, internal = build_network(
        args.internal, args.pipes, args.boundary, args.seed
    )
    rank = internal_rank(meters, internal)
    print(f"nodes={len(nodes)} internal={args.internal} pipes={args.pipes} "
          f"boundaries={args.boundary} rank={rank}")
    if rank != args.internal:
        raise SystemExit(f"秩 {rank} != 内部节点数 {args.internal}，请调整生成参数")

    cols = legacy_columns(meters, internal)
    candidates = sorted(m[0] for m in meters if not m[3])
    dropped = dsu_basis(meters, internal, candidates)
    if args.verify_legacy:
        # 可选：用旧版 Fraction 高斯预言机交叉核对（大管网约耗时数十秒）
        dropped_legacy = legacy_select_independent(cols, candidates)
        if dropped_legacy != dropped:
            raise SystemExit("DSU 选基与旧版 Fraction 选基结果不一致")
        print("verify-legacy: DSU basis == Fraction basis OK")
    kept = [m[0] for m in meters if m[0] not in set(dropped)]
    print(f"retention: kept={len(kept)} dropped={len(dropped)}")

    full_days = []
    for d in range(args.days):
        rng = random.Random(args.seed * 1000 + d)
        full = generate_balanced_readings(meters, sources, sinks, rng)
        bad = check_balance(meters, full, internal)
        if bad:
            raise SystemExit(f"day {d + 1} 有 {bad} 个失衡节点")
        print(f"day {d + 1}: {len(full)} readings, min={min(full.values())}, "
              f"max={max(full.values())}")
        full_days.append(full)

    conn = sqlite3.connect(args.out)
    try:
        conn.executescript(SCHEMA)
        conn.executemany("INSERT INTO nodes(node_id, kind) VALUES (?, ?)", nodes)
        conn.executemany(
            "INSERT INTO meters(meter_id, from_node, to_node, audit_keep) "
            "VALUES (?, ?, ?, ?)", meters
        )
        sidecar = []
        for d, full in enumerate(full_days):
            cur = conn.execute(
                "INSERT INTO archives(archive_date, kind, parent_id) VALUES (?, 'original', NULL)",
                (f"2026-11-{27 + d:02d}",),
            )
            aid = cur.lastrowid
            conn.executemany(
                "INSERT INTO archive_readings(archive_id, meter_id, value) VALUES (?, ?, ?)",
                [(aid, mid, full[mid]) for mid in kept],
            )
            sidecar.append(
                {"archive_id": aid, "archive_date": f"2026-11-{27 + d:02d}",
                 "full_readings": dict(sorted(full.items()))}
            )
        conn.commit()
    finally:
        conn.close()

    side_path = os.path.splitext(args.out)[0] + ".full.json"
    with open(side_path, "w", encoding="utf-8") as fh:
        json.dump(
            {"kept_meter_ids": kept, "dropped_meter_ids": dropped, "days": sidecar},
            fh, ensure_ascii=False,
        )
    print(f"wrote {args.out}")
    print(f"wrote {side_path} (full-readings answer key)")


if __name__ == "__main__":
    main()
