"""整数域上的图论线性代数（替代旧版 fractions.Fraction 高斯消元）。

平衡方程的系数矩阵是有向图的关联矩阵（每列至多两个非零元 0/±1），
其列向量的线性相关性有精确的图论刻画：把所有对外边界收缩成一个超点后，
一组列线性无关 当且仅当 对应边构成森林（无环）。

因此"极大线性无关列组"等价于图拟阵的一组基，可按固定候选顺序用
并查集贪心（Kruskal 式）选出，全程只有整数与指针运算：

  - 时间 O(m · α(n))，额外内存 O(n + m)，随节点数与管段数线性增长；
  - 与旧版 Fraction 高斯贪心在同一候选顺序下产出完全相同的列组
    （拟阵贪心对任意独立性预言机都给出唯一的按序极大无关组），
    tests/test_linalg_equivalence.py 用旧预言机对随机管网做了交叉验证。
"""


class _DSU:
    """带路径压缩的并查集；元素为内部节点 id 加一个边界超点。"""

    BOUNDARY = "__boundary_supernode__"

    def __init__(self, internal_nodes):
        self.parent = {n: n for n in internal_nodes}
        self.parent[self.BOUNDARY] = self.BOUNDARY

    def find(self, x):
        parent = self.parent
        root = x
        while parent[root] != root:
            root = parent[root]
        while parent[x] != x:
            parent[x], x = root, parent[x]
        return root

    def union(self, a, b):
        ra, rb = self.find(a), self.find(b)
        if ra == rb:
            return False
        self.parent[rb] = ra
        return True


def _endpoint(node, internal_index):
    """边界节点统一映射到超点，内部节点映射到自身。"""
    return node if node in internal_index else _DSU.BOUNDARY


def select_independent_columns(meters, internal_nodes, candidate_ids):
    """从 candidate_ids（按 meter 顺序给定）贪心选出极大线性无关列组。

    meters: [{meter_id, from_node, to_node, audit_keep}, ...]
    internal_nodes: 内部节点 id 列表
    candidate_ids: 候选 meter_id（调用方负责排除审计必留表，顺序即贪心顺序）

    一条边的两个端点已连通时再加入就成环（列线性相关），跳过；
    否则它独立于已选列，纳入基。返回的列组与候选同序。
    """
    internal_index = {n: None for n in internal_nodes}
    candidate = set(candidate_ids)
    dsu = _DSU(internal_nodes)
    chosen = []
    for m in meters:
        mid = m["meter_id"]
        if mid not in candidate:
            continue
        a = _endpoint(m["from_node"], internal_index)
        b = _endpoint(m["to_node"], internal_index)
        if dsu.union(a, b):
            chosen.append(mid)
    return chosen
