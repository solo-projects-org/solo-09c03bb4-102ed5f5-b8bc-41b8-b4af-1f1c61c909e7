"""特殊管网结构的回归测试：自环、边界直达边、不接边界的纯内部树、平行边。"""

from app import service


def _ctx(nodes_spec, meters_spec):
    nodes = {n: k for n, k in nodes_spec}
    meters = [
        {"meter_id": mid, "from_node": u, "to_node": v, "audit_keep": keep}
        for mid, u, v, keep in meters_spec
    ]
    return nodes, meters, service.build_context(nodes, meters)


def test_self_loop_and_boundary_direct_edges_always_kept():
    # S 源、K 汇；J1/J2 内部；M3 自环（全零列）、M4 边界直达（全零列）
    nodes_spec = [("S", "source"), ("K", "sink"), ("J1", "internal"), ("J2", "internal")]
    meters_spec = [
        ("M1", "S", "J1", False),
        ("M2", "J1", "J2", False),
        ("M3", "J1", "J1", False),     # 自环：关联列全 0
        ("M4", "S", "K", False),       # 边界直达：关联列全 0
        ("M5", "J2", "K", True),       # 审计必留
    ]
    nodes, meters, ctx = _ctx(nodes_spec, meters_spec)
    # 秩 = 2（两个内部节点都接边界）；自环、边界直达、必留表都不能丢
    assert len(ctx.dropped) == 2
    assert "M3" in ctx.kept and "M4" in ctx.kept and "M5" in ctx.kept
    assert set(ctx.kept) | set(ctx.dropped) == {m["meter_id"] for m in meters}

    # J1: M1 = M2（自环 M3 进出抵消）；J2: M2 = M5
    readings = {"M1": 10, "M2": 10, "M3": 99, "M4": 3, "M5": 10}
    assert not service.check_balance_fast(ctx, readings)
    kept_readings = {mid: readings[mid] for mid in ctx.kept}
    full = service.reconstruct_full_ctx(ctx, kept_readings)
    assert full == readings


def test_pure_internal_tree_component_reconstructs():
    # J1/J2 先构成纯内部树（M3），再经 M4 接入带边界的 J3：整图内部子图为树。
    nodes_spec = [
        ("S", "source"), ("K", "sink"),
        ("J1", "internal"), ("J2", "internal"), ("J3", "internal"),
    ]
    meters_spec = [
        ("M1", "S", "J3", False),
        ("M2", "J3", "K", False),
        ("M3", "J1", "J2", False),    # 纯内部树边
        ("M4", "J2", "J3", False),    # 接入边界侧后整图连通且无环
        ("M5", "S", "J1", False),     # J1 的进水边，让 M3 可取非零值
    ]
    nodes, meters, ctx = _ctx(nodes_spec, meters_spec)
    assert len(ctx.dropped) == 3 and len(ctx.kept) == 2
    # J1: M5=M3；J2: M3=M4；J3: M1+M4=M2
    readings = {"M1": 5, "M2": 7, "M3": 2, "M4": 2, "M5": 2}
    assert not service.check_balance_fast(ctx, readings)
    kept_readings = {mid: readings[mid] for mid in ctx.kept}
    full = service.reconstruct_full_ctx(ctx, kept_readings)
    assert full == readings
    assert all(isinstance(v, int) for v in full.values())


def test_parallel_edges_are_distinct_meters_and_reconstruct():
    nodes_spec = [("S", "source"), ("K", "sink"), ("J1", "internal")]
    meters_spec = [
        ("M1", "S", "J1", False),
        ("M2", "S", "J1", False),   # 与 M1 平行
        ("M3", "J1", "K", False),
        ("M4", "J1", "K", False),   # 与 M3 平行
    ]
    nodes, meters, ctx = _ctx(nodes_spec, meters_spec)
    # 秩 1：只能丢 1 只，其余 3 只留存
    assert len(ctx.dropped) == 1 and len(ctx.kept) == 3
    readings = {"M1": 4, "M2": 6, "M3": 3, "M4": 7}  # J1: 4+6 = 3+7
    assert not service.check_balance_fast(ctx, readings)
    kept_readings = {mid: readings[mid] for mid in ctx.kept}
    assert service.reconstruct_full_ctx(ctx, kept_readings) == readings
