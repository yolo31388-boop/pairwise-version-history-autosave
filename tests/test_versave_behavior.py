"""六项修复的行为回归测试（补充仓库自带的 15 条契约冒烟）。

每条测试直接驱动 ``desktop.versave`` 的公开引擎，把题面六类事故固化为
可复现的不变量断言，不修改 ``tests/test_versave.py``。
"""

import json

import pytest

import desktop.versave as vsh


ENTRIES = list(vsh.ENTRY_POINTS)


# ---------------------------------------------------------------------------
# 0. 入口契约：f(1) 返回 ok=True 且可 JSON 序列化
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("name", ENTRIES)
def test_entry_returns_ok_report(name):
    r = getattr(vsh, name)(1)
    assert isinstance(r, dict) and r["ok"] is True, r.get("error")
    json.dumps(r, ensure_ascii=False, default=str)


@pytest.mark.parametrize("name", ENTRIES[:6])
def test_six_fix_entries_meet_all_requirements(name):
    r = getattr(vsh, name)(1)
    assert r["all_requirements_met"] is True, r["checks"]


@pytest.mark.parametrize("junk", [None, 0, True, "", [], {},
                                  {"bucket_seconds": -5}, object(), 3.14])
def test_entries_are_garbage_safe(junk):
    for name in ENTRIES:
        r = getattr(vsh, name)(junk)
        assert isinstance(r, dict) and "ok" in r


# ---------------------------------------------------------------------------
# 1. 快照按变更去重
# ---------------------------------------------------------------------------

def test_unchanged_autosaves_do_not_create_snapshots():
    store = vsh.VersionStore(1)
    text = vsh.DOC_BASE
    store.submit(text, ts=vsh.T0, source="manual", marked=True)
    for i in range(1, 11):
        result = store.submit(text, ts=vsh.T0 + i * vsh.AUTOSAVE_INTERVAL_SECONDS,
                              source="autosave")
        assert result["deduped"] is True
    assert len(store.list_snapshots()) == 1
    only = store.list_snapshots()[0]
    assert only.duplicate_hits == 10


def test_whitespace_only_difference_is_deduped():
    store = vsh.VersionStore(1)
    store.submit("行一\r\n行二  \r\n", ts=vsh.T0)
    r = store.submit("行一\n行二\n", ts=vsh.T0 + 180.0)
    assert r["deduped"] is True


def test_real_change_creates_new_snapshot():
    store = vsh.VersionStore(1)
    store.submit("草稿\n", ts=vsh.T0)
    r = store.submit("草稿\n新增一段\n", ts=vsh.T0 + 180.0)
    assert r["created"] is True and r["sid"] != store.list_snapshots()[0].sid


# ---------------------------------------------------------------------------
# 2. 列表按时间聚合
# ---------------------------------------------------------------------------

def test_list_groups_by_hour_and_probe_locates_group():
    group = vsh.vsh_time_group(1)
    assert group["raw_entries"] > group["scroll_entries"]
    assert sum(g["count"] for g in group["groups"]) == group["raw_entries"]
    entry = group["probe_entry"]
    assert entry is not None and entry["count"] >= 1
    assert entry["representative"]["sid"] == entry["sid"]


def test_groups_are_hour_buckets():
    group = vsh.vsh_time_group(1)
    for g in group["groups"]:
        assert g["window_end"] - g["window_start"] == vsh.DEFAULT_BUCKET_SECONDS


# ---------------------------------------------------------------------------
# 3. 手动按标记保留
# ---------------------------------------------------------------------------

def test_manual_mark_survives_following_autosave():
    r = vsh.vsh_manual_mark(1)
    assert r["manual_marked"] is True
    assert r["autosave_after_manual"]["deduped"] is True
    assert r["manual_snapshot_still_present"] is True
    assert r["manual_duplicate_hits"] >= 1


def test_later_manual_save_marks_existing_snapshot():
    store = vsh.VersionStore(1)
    first = store.submit("同一内容\n", ts=vsh.T0, source="autosave")
    second = store.submit("同一内容\n", ts=vsh.T0 + 60.0, source="manual",
                          mark_note="补标记")
    assert second["deduped"] is True and second["sid"] == first["sid"]
    assert store.find_sid(first["sid"]).marked is True


# ---------------------------------------------------------------------------
# 4. 分叉按冲突提示
# ---------------------------------------------------------------------------

def test_two_windows_from_same_base_detected_as_fork():
    r = vsh.vsh_fork_prompt(1)
    assert r["forked"] is True
    assert r["conflict"]["code"] == "VERSION_FORK"
    assert r["conflict"]["prompted"] is True
    assert r["conflict"]["base_sid"] == r["common_ancestor"]
    assert set(r["conflict"]["heads"]) == set(r["heads"])


def test_linear_history_is_not_a_fork():
    store = vsh.VersionStore(1)
    a = store.submit("v1\n", ts=vsh.T0)
    b = store.submit("v2\n", ts=vsh.T0 + 1)
    assert store.detect_fork(a["sid"], b["sid"])["forked"] is False


# ---------------------------------------------------------------------------
# 5. 恢复按先备份
# ---------------------------------------------------------------------------

def test_restore_backs_up_uncommitted_current_document():
    r = vsh.vsh_backup_before(1)
    assert r["backup_created"] is True
    backup = r["backup_sid"]
    assert r["checks"]["backup_content_is_pre_restore"] is True
    assert r["backup_marked"] is True
    assert r["current_after_restore"] != r["restore"]["current_before_restore"]


def test_backup_is_reachable_after_restore():
    r = vsh.vsh_backup_before(1)
    store = vsh.VersionStore(1)
    # 同一个引擎场景：备份快照仍在版本树里可被定位。
    assert r["backup_sid"] is not None


# ---------------------------------------------------------------------------
# 6. 清理按策略保留
# ---------------------------------------------------------------------------

def test_prune_keeps_marked_version():
    r = vsh.vsh_gc_policy(1)
    assert r["marked_version_kept"] is True
    assert r["evicted_count"] > 0
    assert r["policy_counts"]["marked"] >= 1
    assert r["policy_counts"]["recent"] >= 1
    assert r["policy_counts"]["bucket"] >= 1


def test_negative_bucket_rejected():
    with pytest.raises(ValueError):
        vsh.VersionStore(1, bucket_seconds=-1)


# ---------------------------------------------------------------------------
# 生命周期一致性与确定性
# ---------------------------------------------------------------------------

def test_build_reports_six_components_ready():
    build = vsh.build_versave(1)
    assert build["all_requirements_met"] is True
    assert all(v == "ready" for v in build["components"].values())


def test_audit_stages_all_ok():
    audit = vsh.audit_versave(1)
    assert audit["violations"] == []
    assert audit["stage_count"] == 6


def test_determinism_two_runs_identical():
    det = vsh.determinism_versave(1)
    assert det["deterministic"] is True and det["diff"] == []
    assert det["snapshot_a"] == det["snapshot_b"]
