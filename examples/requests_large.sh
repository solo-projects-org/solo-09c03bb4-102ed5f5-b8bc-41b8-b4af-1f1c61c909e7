#!/usr/bin/env bash
# 城区旧库（800 内部节点 / 1201 管段 / 8 边界）可试跑请求序列。
# 前置：
#   python3 tools/generate_legacy_network.py --out data/legacy_800.db
#   docker compose -f docker-compose.yml -f docker-compose.legacy.yml up --build
set -euo pipefail

BASE="${BASE:-http://localhost:8000}"

pp() { if command -v jq >/dev/null 2>&1; then jq .; else python3 -m json.tool; fi; }
jget() { python3 -c 'import sys,json;d=json.load(sys.stdin);print(d[sys.argv[1]])' "$1"; }

echo "== 1. 管网规模与最少留存策略（kept=401, dropped=800）=="
curl -s "$BASE/network" | python3 -c '
import sys, json
d = json.load(sys.stdin)
p = d["retention_policy"]
print("nodes:", len(d["nodes"]), "internal:", len(d["internal_nodes"]),
      "meters:", p["total_meters"], "kept:", p["kept_count"],
      "dropped:", len(p["dropped_meter_ids"]))
'

echo
echo "== 2. 旧库预存档号一览（升级前写入的 3 个日档）=="
curl -s "$BASE/archives" | pp

echo
echo "== 3. 档号 1 的库内实际留存内容（401 条原始整数读数）=="
curl -s "$BASE/archives/1" | python3 -c '
import sys, json
d = json.load(sys.stdin)
print("archive_id:", d["archive_id"], "kind:", d["kind"], "kept_count:", d["kept_count"])
items = list(d["kept_readings"].items())[:3]
print("sample kept readings:", items)
'

echo
echo "== 4. 档号 1 整表回读：401 条 stored + 800 条 reconstructed，逐表整数还原 =="
FULL=$(curl -s "$BASE/archives/1/full")
echo "$FULL" | python3 -c '
import sys, json
d = json.load(sys.stdin)
src = d["source"]
stored = [m for m, s in src.items() if s == "stored"]
recon = [m for m, s in src.items() if s == "reconstructed"]
print("balanced:", d["balanced"], "total:", len(d["full_readings"]),
      "stored:", len(stored), "reconstructed:", len(recon))
print("all integers:", all(isinstance(v, int) for v in d["full_readings"].values()))
print("sample reconstructed:", {m: d["full_readings"][m] for m in recon[:3]})
'

echo
echo "== 5. 失衡勘误整批退回（单表 +1 必失衡，400 且不发新档号）=="
read -r BAD_METER BAD_VAL < <(echo "$FULL" | python3 -c '
import sys, json
d = json.load(sys.stdin)["full_readings"]
mid = next(iter(d))
print(mid, d[mid] + 1)
')
curl -s -w '\nHTTP %{http_code}\n' -X POST "$BASE/archives/1/corrections" \
  -H 'Content-Type: application/json' \
  -d "{\"readings\": {\"$BAD_METER\": $BAD_VAL}}" | head -c 400
echo

echo
echo "== 6. 配平勘误：取网络响应里第一条 source->sink 路径上的表统一 +3 =="
PATH_METERS=$(curl -s "$BASE/network" | python3 -c '
import sys, json
net = json.load(sys.stdin)
sources = {n["node_id"] for n in net["nodes"] if n["kind"] == "source"}
sinks = {n["node_id"] for n in net["nodes"] if n["kind"] == "sink"}
out = {}
for m in net["meters"]:
    out.setdefault(m["from_node"], []).append((m["to_node"], m["meter_id"]))
cur = next(iter(sources)); path = []
while cur not in sinks:
    nxt, mid = out[cur][0]
    path.append(mid); cur = nxt
print(" ".join(path))
')
BODY=$(python3 - "$PATH_METERS" <<PY
import json, sys, urllib.request
full = json.load(urllib.request.urlopen("$BASE/archives/1/full"))["full_readings"]
readings = {mid: full[mid] + 3 for mid in sys.argv[1].split()}
print(json.dumps({"readings": readings}))
PY
)
RESP=$(curl -s -X POST "$BASE/archives/1/corrections" -H 'Content-Type: application/json' -d "$BODY")
echo "$RESP" | python3 -c '
import sys, json
d = json.load(sys.stdin)
print("new archive_id:", d["archive_id"], "kind:", d["kind"],
      "parent_id:", d["parent_id"], "kept_count:", d["kept_count"])
'
CID=$(echo "$RESP" | jget archive_id)

echo
echo "== 7. 勘误档 $CID 完整回读（路径表 +3，其余沿用原值，全部整数）=="
curl -s "$BASE/archives/$CID/full" | python3 -c '
import sys, json
d = json.load(sys.stdin)
print("balanced:", d["balanced"], "meters:", len(d["full_readings"]),
      "all integers:", all(isinstance(v, int) for v in d["full_readings"].values()))
'

echo
echo "== 8. 原档 1 原样保留、可继续回读 =="
curl -s "$BASE/archives/1/full" | python3 -c '
import sys, json
d = json.load(sys.stdin)
print("archive 1 still balanced:", d["balanced"], "meters:", len(d["full_readings"]))
'
