"""新旧留存策略的等价性交叉验证。

新实现用并查集图拟阵贪心选极大线性无关列；本测试把旧版
fractions.Fraction 高斯贪心作为独立预言机，在多组随机管网上比较：
  1. 两版选出的 dropped/kept 集合逐元素相同（同一候选顺序）；
  2. 新实现的整数叶消元复原结果，与旧版 Fraction 高斯求解结果相同，
     且对多组配平读数都精确还原为非负整数。

随机管网统一构造成有向无环图（source -> 内部（小编号->大编号）-> sink），
保证每条边都在某条源汇路径上，全正配平流必然存在。
"""

import random
from fractions import Fraction

import pytest

from app import service
from app.linalg import select_independent_columns


def fraction_oracle(meters, internal, candidate_ids):
    """旧版 app/linalg.py::select_independent_columns 的逐字等价实现。"""
    idx = {n: i for i, n in enumerate(internal)}
    columns = {}
    for m in meters:
        col = [0] * len(internal)
        if m["to_node"] in idx:
            col[idx[m["to_node"]]] += 1
        if m["from_node"] in idx:
            col[idx[m["from_node"]]] -= 1
        columns[m["meter_id"]] = col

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


def fraction_solve(meters, internal, dropped, kept_readings):
    """旧版 reconstruct_full 的 Fraction Gauss-Jordan 等价实现。"""
    pos = {mid: j for j, mid in enumerate(dropped)}
    rows, rhs = [], []
    for n in internal:
        row = [Fraction(0)] * len(dropped)
        b = Fraction(0)
        for m in meters:
            coef = (1 if m["to_node"] == n else 0) - (1 if m["from_node"] == n else 0)
            if not coef:
                continue
            mid = m["meter_id"]
            if mid in pos:
                row[pos[mid]] += coef
            else:
                b -= coef * kept_readings[mid]
        rows.append(row)
        rhs.append(b)

    aug = [list(row) + [rhs[i]] for i, row in enumerate(rows)]
    nrows, ncols = len(aug), len(dropped)
    pivot_of_col, r = {}, 0
    for c in range(ncols):
        piv = next((i for i in range(r, nrows) if aug[i][c]), None)
        if piv is None:
            continue
        aug[r], aug[piv] = aug[piv], aug[r]
        inv = 1 / aug[r][c]
        aug[r] = [x * inv for x in aug[r]]
        for i in range(nrows):
            if i != r and aug[i][c]:
                factor = aug[i][c]
                aug[i] = [x - factor * y for x, y in zip(aug[i], aug[r])]
        pivot_of_col[c] = r
        r += 1
    solution = [aug[pivot_of_col[c]][ncols] for c in range(ncols)]
    full = dict(kept_readings)
    for j, mid in enumerate(dropped):
        assert solution[j].denominator == 1
        full[mid] = int(solution[j])
    return full


def random_network(rng, n_internal, n_extra, n_boundary):
    """构造随机 DAG 管网：主链 + 前向附加边（含平行边）+ 多边界 + 边界直达边。"""
    internal = [f"J{i:03d}" for i in range(n_internal)]
    half = n_boundary // 2
    sources = [f"S{i}" for i in range(half)]
    sinks = [f"K{i}" for i in range(half)]

    edges = []
    for i in range(n_internal - 1):                 # 内部主链
        edges.append((internal[i], internal[i + 1]))
    edges.append((sources[0], internal[0]))        # 链头进水、链尾出水
    edges.append((internal[-1], sinks[0]))
    for b in sources[1:] + sinks[1:]:              # 其余边界随机挂接
        j = rng.choice(internal)
        edges.append((b, j) if b in sources else (j, b))
    edges.append((sources[0], sinks[0]))           # 边界直达全零列
    for _ in range(n_extra):                       # 前向附加边（允许平行）
        i = rng.randrange(n_internal - 1)
        j = rng.randrange(i + 1, n_internal)
        edges.append((internal[i], internal[j]))

    meters = []
    for k, (u, v) in enumerate(edges):
        meters.append(
            {"meter_id": f"M{k:03d}", "from_node": u, "to_node": v,
             "audit_keep": (k % 17 == 0)}
        )
    nodes = {n: "internal" for n in internal}
    for b in sources:
        nodes[b] = "source"
    for b in sinks:
        nodes[b] = "sink"
    return nodes, meters, internal, sources, sinks


def random_balanced(meters, sources, sinks, rng, walks=400):
    """源->汇随机定向行走叠加：全正、非负整数、严格配平，并补齐未覆盖边。"""
    out_edges = {}
    for m in meters:
        out_edges.setdefault(m["from_node"], []).append((m["to_node"], m["meter_id"]))
    readings = {m["meter_id"]: 0 for m in meters}
    direct = [m["meter_id"] for m in meters
              if m["from_node"] in sources and m["to_node"] in sinks]

    def walk():
        cur = rng.choice(sources)
        path = []
        while cur not in sinks:
            if cur not in out_edges:
                return None
            nxt, mid = rng.choice(out_edges[cur])
            path.append(mid)
            cur = nxt
        return path

    for _ in range(walks):
        path = walk()
        if path is None:
            continue
        w = rng.randint(1, 9)
        for mid in path:
            readings[mid] += w

    # BFS 前缀 + 随机后缀，为仍为 0 的边补一条经过它的定向路径
    meter_of = {m["meter_id"]: m for m in meters}
    for mid in list(readings):
        if readings[mid] or mid in direct:
            continue
        m = meter_of[mid]
        u, v = m["from_node"], m["to_node"]
        parent, queue, seen = {}, list(sources), set(sources)
        head = 0
        while head < len(queue):
            node = queue[head]
            head += 1
            if node == u:
                break
            for nxt, em in out_edges.get(node, []):
                if nxt not in seen:
                    seen.add(nxt)
                    parent[nxt] = (node, em)
                    queue.append(nxt)
        if u not in seen:
            raise AssertionError("DAG 上边不可达，测试构造有误")
        prefix, cur = [], u
        while cur in parent:
            prev, em = parent[cur]
            prefix.append(em)
            cur = prev
        prefix.reverse()
        suffix, cur = [], v
        while cur not in sinks:
            nxt, em = rng.choice(out_edges[cur])
            suffix.append(em)
            cur = nxt
        for em in prefix + [mid] + suffix:
            readings[em] += 3

    for mid in direct:
        readings[mid] = 5
    assert all(v > 0 for v in readings.values())
    return readings


@pytest.mark.parametrize("seed,n_internal,n_extra,n_boundary", [
    (1, 6, 12, 4),
    (2, 15, 40, 6),
    (3, 30, 90, 8),
    (4, 50, 150, 4),
])
def test_dsu_basis_matches_fraction_oracle(seed, n_internal, n_extra, n_boundary):
    rng = random.Random(seed)
    nodes, meters, internal, sources, sinks = random_network(
        rng, n_internal, n_extra, n_boundary
    )
    candidates = sorted(m["meter_id"] for m in meters if not m["audit_keep"])

    dropped_new = select_independent_columns(meters, internal, candidates)
    dropped_old = fraction_oracle(meters, internal, candidates)
    assert dropped_new == dropped_old  # 同序同集合

    kept_new, dropped_policy = service.compute_retention_policy(meters, internal)
    assert dropped_policy == dropped_new
    assert set(kept_new) | set(dropped_new) == {m["meter_id"] for m in meters}
    assert not (set(kept_new) & set(dropped_new))

    ctx = service.build_context(nodes, meters)
    for _ in range(3):
        full = random_balanced(meters, sources, sinks, rng)
        assert not service.check_balance_fast(ctx, full)
        kept_readings = {mid: full[mid] for mid in kept_new}

        fast = service.reconstruct_full_ctx(ctx, kept_readings)
        exact = fraction_solve(meters, internal, dropped_new, kept_readings)
        assert fast == exact == full
        assert all(isinstance(v, int) and v >= 0 for v in fast.values())
