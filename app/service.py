"""核心业务：平衡校验、最少留存策略、整表复原、归档与勘误。

性能设计（旧版 Fraction 高斯消元在 800 节点/1201 管段上冷启动近 30 秒、
单次回读/勘误 5 秒左右）：

  - 留存策略：关联矩阵的列相关性等价于收缩图上的成环关系，用并查集贪心
    选极大无关列（app/linalg.py），O(m·α(n))，且与旧版高斯贪心同序同结果；
  - 整表复原：被丢弃列构成森林，启动时预计算"叶->根"消元顺序，
    请求时按顺序对每个内部节点做一次整数加减即可解出全部未知读数，O(n+m)；
  - 平衡校验：启动时预计算每节点的关联边系数（每边至多出现两次），O(n+m)；
  - 全部预计算结构随节点数与管段数之和线性增长，无稠密矩阵、无 Fraction。
"""

from dataclasses import dataclass

from .linalg import select_independent_columns


class DomainError(Exception):
    """业务规则冲突，由上层转成对应 HTTP 响应。"""

    def __init__(self, detail, status_code=400):
        super().__init__(str(detail))
        self.detail = detail
        self.status_code = status_code


@dataclass
class NetworkContext:
    nodes: dict           # node_id -> kind
    meters: list          # [{meter_id, from_node, to_node, audit_keep}]
    internal: list        # 内部节点 id（排序后）
    kept: list            # 每档必须留存的 meter_id（含全部审计必留表）
    dropped: list         # 每档可丢弃、可由平衡等式复原的 meter_id
    # ---- 以下为启动时一次性预计算的请求加速结构（合计 O(n+m) 内存）----
    incident: dict = None    # 内部节点 -> [(meter_id, 系数 +1 入 / -1 出)]
    parent_edge: dict = None # 内部节点 -> 丢弃森林中的父边 meter_id（根为 None）
    parent_coef: dict = None # 内部节点 -> 父边在该节点平衡方程中的系数
    peel_order: list = None  # 叶->根消元顺序（每个内部节点恰好一次）


def load_network(conn):
    nodes = {r["node_id"]: r["kind"] for r in conn.execute("SELECT node_id, kind FROM nodes")}
    meters = [
        {
            "meter_id": r["meter_id"],
            "from_node": r["from_node"],
            "to_node": r["to_node"],
            "audit_keep": bool(r["audit_keep"]),
        }
        for r in conn.execute(
            "SELECT meter_id, from_node, to_node, audit_keep FROM meters ORDER BY meter_id"
        )
    ]
    return nodes, meters


def internal_nodes(nodes):
    return sorted(n for n, kind in nodes.items() if kind == "internal")


def compute_retention_policy(meters, internal):
    """计算每档的 (kept, dropped) 划分。

    仅凭留存读数 + 平衡等式唯一复原整表 <=> 被丢弃列组成的子矩阵列满秩。
    条数最少 <=> 丢弃列数最多 = 非必留列张成空间的秩。
    审计必留表不参与候选因此全部留存；两端都是边界的管段是全零列，
    无法并入森林基，自动留在留存集。
    """
    candidates = sorted(m["meter_id"] for m in meters if not m["audit_keep"])
    dropped = select_independent_columns(meters, internal, candidates)
    dropped_set = set(dropped)
    kept = [m["meter_id"] for m in meters if m["meter_id"] not in dropped_set]
    return kept, dropped


def _incidence(meters, internal):
    """每个内部节点平衡方程里的关联边与系数：流入 +1、流出 -1。

    自环管段（from==to 为内部节点）在同一方程里 +1 与 -1 抵消，整条跳过。
    """
    internal_set = set(internal)
    incident = {n: [] for n in internal}
    for m in meters:
        mid, u, v = m["meter_id"], m["from_node"], m["to_node"]
        if u == v:
            continue
        if v in internal_set:
            incident[v].append((mid, 1))
        if u in internal_set:
            incident[u].append((mid, -1))
    return incident


def _forest_structure(meters, internal, dropped):
    """把 dropped 边（收缩边界超点后必为森林）整理成带根树，并给出叶->根顺序。

    边界统一视为虚拟超点 B：连边界的丢弃边登记为内部根节点的父边，
    其值在叶消元的最后一步由根节点的平衡方程解出。
    返回 (parent_edge, parent_coef, peel_order)。
    不接边界的纯内部树取任意根，其根方程在子树消元后自动成立。
    """
    internal_set = set(internal)
    meter_of = {m["meter_id"]: m for m in meters}

    adj = {n: [] for n in internal}        # 内部邻接（丢弃森林的内部-内部边）
    parent_edge, parent_coef, parent_node = {}, {}, {}
    for n in internal:
        parent_edge[n], parent_coef[n], parent_node[n] = None, None, None

    for mid in dropped:
        m = meter_of[mid]
        u, v = m["from_node"], m["to_node"]
        u_in, v_in = u in internal_set, v in internal_set
        if u_in and v_in:
            adj[u].append((v, mid))
            adj[v].append((u, mid))
        elif v_in and not u_in:            # 边界 -> 内部：该内部节点是根，mid 为其父边
            parent_edge[v], parent_coef[v] = mid, 1   # 进入根，系数 +1
        elif u_in and not v_in:            # 内部 -> 边界：根，mid 为其父边
            parent_edge[u], parent_coef[u] = mid, -1  # 离开根，系数 -1
        # 两端都是边界的边是全零列，不可能进入 dropped

    children = {n: [] for n in internal}
    seen = set()

    def walk(root):
        """从 root 沿内部邻接 BFS，给这棵树的其余节点指定父边（root 保持预设父边）。"""
        queue = [root]
        seen.add(root)
        head = 0
        while head < len(queue):
            n = queue[head]
            head += 1
            for nb, mid in adj[n]:
                if nb in seen:
                    continue
                seen.add(nb)
                m = meter_of[mid]
                # 父边 mid 在子节点 nb 的方程中的系数：进入 nb 为 +1，离开为 -1
                coef = (1 if m["to_node"] == nb else 0) - (1 if m["from_node"] == nb else 0)
                parent_node[nb], parent_edge[nb], parent_coef[nb] = n, mid, coef
                children[n].append(nb)
                queue.append(nb)

    # 先从带边界父边的根出发；它们覆盖所有接边界的树
    for n in internal:
        if parent_edge[n] is not None:
            walk(n)
    # 纯内部树（无边界边）兜底：任选未访问节点作根（父边保持 None）
    for n in internal:
        if n not in seen:
            walk(n)

    # 叶->根剥皮顺序：子度数为 0 的先处理
    remaining_children = {n: len(children[n]) for n in internal}
    leaves = [n for n in internal if remaining_children[n] == 0]
    peel_order = []
    while leaves:
        n = leaves.pop()
        peel_order.append(n)
        p = parent_node[n]
        if p is not None:
            remaining_children[p] -= 1
            if remaining_children[p] == 0:
                leaves.append(p)
    if len(peel_order) != len(internal):
        raise DomainError(
            {"error": "retention forest is malformed; cannot schedule reconstruction"},
            status_code=500,
        )
    return parent_edge, parent_coef, peel_order


def build_context(nodes, meters):
    """启动时一次性构建网络上下文与全部请求加速结构。"""
    internal = internal_nodes(nodes)
    kept, dropped = compute_retention_policy(meters, internal)
    incident = _incidence(meters, internal)
    parent_edge, parent_coef, peel_order = _forest_structure(meters, internal, dropped)
    return NetworkContext(
        nodes=nodes,
        meters=meters,
        internal=internal,
        kept=kept,
        dropped=dropped,
        incident=incident,
        parent_edge=parent_edge,
        parent_coef=parent_coef,
        peel_order=peel_order,
    )


def check_balance(meters, internal, readings):
    """逐内部节点校验 流入 == 流出，返回失衡明细（空列表表示配平）。"""
    problems = []
    for n in internal:
        inflow = sum(readings[m["meter_id"]] for m in meters if m["to_node"] == n)
        outflow = sum(readings[m["meter_id"]] for m in meters if m["from_node"] == n)
        if inflow != outflow:
            problems.append(
                {
                    "node": n,
                    "inflow": inflow,
                    "outflow": outflow,
                    "deficit": inflow - outflow,
                }
            )
    return problems


def check_balance_fast(ctx: NetworkContext, readings):
    """用预计算关联结构做 O(n+m) 平衡校验，返回失衡明细。"""
    problems = []
    for n in ctx.internal:
        residual = 0
        inflow = outflow = 0
        for mid, coef in ctx.incident[n]:
            value = readings[mid]
            residual += coef * value
            if coef == 1:
                inflow += value
            else:
                outflow += value
        if residual:
            problems.append(
                {"node": n, "inflow": inflow, "outflow": outflow, "deficit": residual}
            )
    return problems


def reconstruct_full(meters, internal, dropped, kept_readings):
    """兼容旧签名的复原入口（测试与离线工具使用）：现场构建一次性结构。"""
    nodes = {n: "internal" for n in internal}
    for m in meters:
        nodes.setdefault(m["from_node"], "source")
        nodes.setdefault(m["to_node"], "sink")
    ctx = build_context(nodes, meters)
    return reconstruct_full_ctx(ctx, kept_readings)


def reconstruct_full_ctx(ctx: NetworkContext, kept_readings):
    """仅凭留存读数 + 内部节点平衡等式，用整数叶消元复原全套读数。

    对每个内部节点按叶->根顺序，其平衡方程中至多有一个未知量——
    通向父节点的丢弃边；其余关联边要么是已知留存读数，要么是已解出的
    子树丢弃边。故每步仅一次整数加减，解天然是整数立方米。
    """
    full = dict(kept_readings)
    incident, parent_edge, parent_coef, peel_order = (
        ctx.incident, ctx.parent_edge, ctx.parent_coef, ctx.peel_order
    )
    for n in peel_order:
        pe = parent_edge[n]
        if pe is None:
            continue  # 根节点：父边是留存边（或纯内部树），其方程在子树消元后自动成立
        known = 0
        for mid, coef in incident[n]:
            if mid == pe:
                continue
            known += coef * full[mid]
        # parent_coef * x_pe + known = 0；系数只可能是 ±1
        x = -known // parent_coef[n]
        if -known % parent_coef[n] != 0:
            raise DomainError(
                {"error": "reconstruction produced a non-integer reading", "meter_id": pe},
                status_code=500,
            )
        if x < 0:
            raise DomainError(
                {"error": "reconstruction produced a negative reading", "meter_id": pe},
                status_code=500,
            )
        full[pe] = x

    # 根节点残差校验：配平数据应全部为 0（同时覆盖纯内部树的根方程）
    for n in ctx.internal:
        if parent_edge[n] is not None:
            continue
        residual = sum(coef * full[mid] for mid, coef in incident[n])
        if residual:
            raise DomainError(
                {"error": "stored readings are inconsistent with balance equations",
                 "node": n, "residual": residual},
                status_code=500,
            )

    if len(full) != len(ctx.meters):
        missing = [m["meter_id"] for m in ctx.meters if m["meter_id"] not in full]
        raise DomainError(
            {"error": "reconstruction left meters unresolved", "meter_ids": missing},
            status_code=500,
        )
    return full


def create_archive(conn, ctx: NetworkContext, archive_date, kind, full_readings, parent_id=None):
    """校验平衡后入档；只写留存读数。失衡则抛 DomainError，什么都不写。"""
    problems = check_balance_fast(ctx, full_readings)
    if problems:
        raise DomainError(
            {"error": "flow imbalance at internal nodes; archive rejected", "imbalances": problems}
        )
    with conn:  # 事务：归档头与读数要么都写、要么都不写
        cur = conn.execute(
            "INSERT INTO archives(archive_date, kind, parent_id) VALUES (?, ?, ?)",
            (archive_date, kind, parent_id),
        )
        archive_id = cur.lastrowid
        conn.executemany(
            "INSERT INTO archive_readings(archive_id, meter_id, value) VALUES (?, ?, ?)",
            [(archive_id, mid, full_readings[mid]) for mid in ctx.kept],
        )
    return archive_id


def get_archive(conn, archive_id):
    meta = conn.execute("SELECT * FROM archives WHERE archive_id = ?", (archive_id,)).fetchone()
    if meta is None:
        raise DomainError({"error": f"archive {archive_id} not found"}, status_code=404)
    kept = {
        r["meter_id"]: r["value"]
        for r in conn.execute(
            "SELECT meter_id, value FROM archive_readings WHERE archive_id = ? ORDER BY meter_id",
            (archive_id,),
        )
    }
    return dict(meta), kept
