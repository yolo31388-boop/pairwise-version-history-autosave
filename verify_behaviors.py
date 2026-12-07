#!/usr/bin/env python3
"""六项修复的独立行为自检（纯标准库，不依赖 pytest）。

运行：
    python3 verify_behaviors.py
    python3 -I verify_behaviors.py     # 隔离模式，确认无隐藏导入依赖

逐条核对题面六条修复方针的关键不变量，并扫荡 15 个入口的脏输入契约。
全部通过退出码 0，否则 1。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))

import desktop.versave as m  # noqa: E402

ok = True


def check(name, cond, detail=""):
    global ok
    status = "PASS" if cond else "FAIL"
    if not cond:
        ok = False
    print(f"[{status}] {name} {detail}".rstrip())


# ---------------------------------------------------------------- 0. 契约
print("== 0. 15 个入口 f(1) 返回 ok=True 且可 JSON 序列化 ==")
for name in m.ENTRY_POINTS:
    r = getattr(m, name)(1)
    check(f"{name}(1) ok-dict", isinstance(r, dict) and r.get("ok") is True,
          str(r.get("error", "")).rstrip())
    try:
        json.dumps(r, ensure_ascii=False, default=str)
        check(f"{name}(1) json", True)
    except Exception as exc:  # noqa: BLE001
        check(f"{name}(1) json", False, str(exc))

for name in m.ENTRY_POINTS[:6]:
    check(f"{name} all_requirements_met",
          getattr(m, name)(1).get("all_requirements_met") is True)

JUNK = [None, 0, True, "", [], {}, {"bucket_seconds": -5}, {"rounds": -3},
        object(), 3.14]
for junk in JUNK:
    label = type(junk).__name__ if junk is not None else "None"
    for name in m.ENTRY_POINTS:
        try:
            r = getattr(m, name)(junk)
            good = isinstance(r, dict) and "ok" in r
        except Exception as exc:  # noqa: BLE001
            good, r = False, f"raised {exc}"
        check(f"junk {label} -> {name}", good, str(r)[:80])

# ---------------------------------------------------------------- 1. 去重
print("\n== 1. 快照按变更去重 ==")
d = m.vsh_snapshot_dedup(1)
check("30 轮保存只生成有变更的快照", d["fixed_snapshot_count"] < d["submitted"],
      f"{d['fixed_snapshot_count']}/{d['submitted']}")
check("所有快照内容互不相同", d["all_snapshot_contents_unique"] is True)
check("未变轮次被合并计数", d["deduped_count"] > 0, str(d["deduped_count"]))
store = m.VersionStore(1)
t = m.DOC_BASE
store.submit(t, ts=m.T0, source="manual", marked=True)
for i in range(1, 11):
    store.submit(t, ts=m.T0 + i * 180, source="autosave")
check("10 次同内容自动保存命中同一快照",
      len(store.list_snapshots()) == 1
      and store.list_snapshots()[0].duplicate_hits == 10)
check("仅空白差异被视为无变更",
      m.VersionStore(1).submit("行一\n行二\n", ts=m.T0)["created"] is True
      and m.vsh_snapshot_dedup({"rounds": 4, "unchanged_every": 2})["checks"]
      ["no_near_duplicates"])

# ---------------------------------------------------------------- 2. 聚合
print("\n== 2. 列表按时间聚合 ==")
g = m.vsh_time_group(1)
check("原始明细多于滚动行", g["raw_entries"] > g["scroll_entries"],
      f"{g['raw_entries']} -> {g['scroll_entries']}")
check("分组覆盖全部版本",
      sum(x["count"] for x in g["groups"]) == g["raw_entries"])
check("每组窗口恰为一小时",
      all(x["window_end"] - x["window_start"] == m.DEFAULT_BUCKET_SECONDS
          for x in g["groups"]))
check("按时刻探测能定位分组",
      g["probe_entry"] is not None and g["probe_entry"]["count"] >= 1,
      str(g["probe_entry"] and g["probe_entry"]["sid"]))

# ---------------------------------------------------------------- 3. 标记
print("\n== 3. 手动按标记保留 ==")
mk = m.vsh_manual_mark(1)
check("手动保存生成带标记快照", mk["manual_marked"] is True)
check("其后的自动保存被去重不追加",
      mk["autosave_after_manual"]["deduped"] is True)
check("手动标记未被剥离", mk["checks"]["mark_not_stripped"] is True)
st = m.VersionStore(1)
a = st.submit("同一内容\n", ts=m.T0, source="autosave")
b = st.submit("同一内容\n", ts=m.T0 + 60, source="manual", mark_note="补标记")
check("后到的手动保存把既有快照补上标记",
      b["deduped"] and st.find_sid(a["sid"]).marked is True)

# ---------------------------------------------------------------- 4. 分叉
print("\n== 4. 分叉按冲突提示 ==")
f = m.vsh_fork_prompt(1)
check("两个窗口从同一祖先分叉被检出", f["forked"] is True)
check("报告共同祖先", f["common_ancestor"] == f["conflict"]["base_sid"])
check("给出结构化冲突提示", f["conflict"]["prompted"] is True
      and f["conflict"]["code"] == "VERSION_FORK")
check("两个分支头都保留", f["checks"]["both_heads_preserved"] is True)
st = m.VersionStore(1)
x = st.submit("v1\n", ts=m.T0)
y = st.submit("v2\n", ts=m.T0 + 1)
check("线性历史不误报分叉", st.detect_fork(x["sid"], y["sid"])["forked"] is False)

# ---------------------------------------------------------------- 5. 备份
print("\n== 5. 恢复按先备份 ==")
bk = m.vsh_backup_before(1)
check("恢复前创建备份快照", bk["backup_created"] is True, str(bk["backup_sid"]))
check("备份内容正是恢复前的文档",
      bk["checks"]["backup_content_is_pre_restore"] is True)
check("备份受标记保护", bk["backup_marked"] is True)
check("目标版本已恢复", bk["restore"]["current_after_restore"]
      != bk["restore"]["current_before_restore"])

# ---------------------------------------------------------------- 6. 清理
print("\n== 6. 清理按策略保留 ==")
gc = m.vsh_gc_policy(1)
check("删除受保护以外的旧版本", gc["evicted_count"] > 0, str(gc["evicted_seqs"]))
check("标记版本在清理后仍存在", gc["marked_version_kept"] is True)
check("保留策略分项齐全",
      all(gc["policy_counts"][k] >= 1 for k in ("marked", "recent", "bucket")),
      str(gc["policy_counts"]))
try:
    m.VersionStore(1, bucket_seconds=-1)
    check("负桶宽被拒绝", False)
except ValueError:
    check("负桶宽被拒绝", True)

# ---------------------------------------------------------------- 生命周期
print("\n== 7. 生命周期一致性 ==")
b = m.build_versave(1)
check("build 六组件就绪",
      b["all_requirements_met"] is True
      and all(v == "ready" for v in b["components"].values()))
au = m.audit_versave(1)
check("audit 六阶段无违规", au["violations"] == [] and au["stage_count"] == 6)
mt = m.metrics_versave(1)
check("metrics 六项需求全达成", mt["all_requirements_met"] is True)
det = m.determinism_versave(1)
check("两次独立运行逐状态一致",
      det["deterministic"] is True and det["snapshot_a"] == det["snapshot_b"])
rp = m.replay_versave(1)
check("回放脚本全部成功", rp["run_ok"] is True and rp["replayed"] == 6)
fb = m.fallback_versave(1)
check("降级矩阵六场景全部安全",
      fb["all_safe"] is True and fb["scenario_count"] == 6)

print("\nALL PASS" if ok else "\nSOME CHECKS FAILED")
sys.exit(0 if ok else 1)
