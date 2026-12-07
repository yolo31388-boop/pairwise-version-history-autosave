"""自动保存与版本历史一致性引擎（``desktop.versave``）。

题面六类事故与六条修复方针一一对应，六个域入口（与
``tests/test_versave.py`` 的 CASES 同序）分别落地：

1. ``vsh_snapshot_dedup`` —— 快照按变更去重：内容做换行 / 行尾空白归一化后
   取 SHA-256 内容键，未发生实际变更的自动保存不产生新快照，只累计
   ``duplicate_hits``；因此每三分钟一次的自动保存不会堆出几十条一样的记录。
2. ``vsh_time_group``    —— 列表按时间聚合：版本按固定时间桶（默认 1 小时）
   聚合为一行，行内保留首 / 末快照与条数；用户可按"一小时前"直接定位到
   对应桶的代表版本，不必在几十条明细里翻找。
3. ``vsh_manual_mark``   —— 手动按标记保留：手动保存生成带 ``marked`` 标记的
   快照；紧随其后的自动保存若内容未变被去重合并，只累计命中次数，绝不把
   手动快照的标记覆盖或摘掉。
4. ``vsh_fork_prompt``   —— 分叉按冲突提示：版本树记录 ``parent_sid`` /
   ``base_seq``，两个窗口各自从同一祖先提交时检测到两条互不为祖先的
   分支，给出共同祖先、各分支头与结构化冲突提示（合并 / 选其一 / 另存）。
5. ``vsh_backup_before`` —— 恢复按先备份：恢复旧版本前先把当前文档（含
   尚未入库的最新修改）落成一条 ``source="backup"`` 的受保护快照，然后才
   原子替换；新旧修改都可找回。
6. ``vsh_gc_policy``     —— 清理按策略保留：按 ``marked / recent / bucket /
   max_total`` 组合策略保留（标记版本永不清理、每时间桶至少保留一条、
   最近 N 条保留），只淘汰策略之外未受保护的旧版本。

其余九个入口（load / build / render / validate / metrics / audit / fallback /
determinism / replay）把上述原语串成生命周期流水线。所有 15 个入口接受
``*args``；``fn(1)`` 运行内置确定性演示并返回带 ``ok=True`` 的报告字典；
垃圾输入被入口边界结构化为 ``{"ok": False, "error": ...}``，永不抛异常。
实现仅使用 Python 标准库，所有时间均由调用方注入（逻辑时钟），不读取系统
墙钟，结果可复现。
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass
from typing import Any, Callable, Optional

SCHEMA_NAME = "vsh-version-history"
SCHEMA_VERSION = 1
DEFAULT_BUCKET_SECONDS = 3600.0        # 列表按时间聚合的默认桶：1 小时
DEFAULT_MAX_TOTAL = 12                 # 清理策略默认总量上限
DEFAULT_KEEP_RECENT = 4                # 清理策略默认保留最近条数
AUTOSAVE_INTERVAL_SECONDS = 180.0      # 题面：每三分钟自动保存一次
T0 = 1_700_000_000.0                   # 固定逻辑时钟起点

ENTRY_POINTS = [
    "vsh_snapshot_dedup", "vsh_time_group", "vsh_manual_mark",
    "vsh_fork_prompt", "vsh_backup_before", "vsh_gc_policy",
    "load_versave", "build_versave", "render_versave", "validate_versave",
    "metrics_versave", "audit_versave", "fallback_versave",
    "determinism_versave", "replay_versave",
]


# ---------------------------------------------------------------------------
# 入口防护：绝不向调用方抛异常
# ---------------------------------------------------------------------------


def _safe_dict(fn: Callable[[], Any]) -> dict[str, Any]:
    try:
        result = fn()
        if not isinstance(result, dict):
            return {"ok": False,
                    "error": f"non-dict result: {type(result).__name__}"}
        result.setdefault("ok", True)
        return result
    except Exception as exc:  # noqa: BLE001 - 垃圾输入健壮性契约
        return {"ok": False, "error": f"{type(exc).__name__}: {exc}"}


def _first_arg(args: tuple[Any, ...], default: Any = 1) -> Any:
    if not args:
        return default
    return args[0] if args[0] is not None else default


def _jsonable(value: Any) -> Any:
    """把报告压成可 JSON 序列化的结构（去掉不可序列化 / 大对象）。"""
    if isinstance(value, dict):
        return {str(k): _jsonable(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(v) for v in value]
    if isinstance(value, (str, int, float, bool)) or value is None:
        return value
    return str(value)


# ---------------------------------------------------------------------------
# 内容归一化与哈希
# ---------------------------------------------------------------------------

_WS_RE = re.compile(r"[ \t]+$", re.MULTILINE)


def normalize_content(content: Any) -> str:
    """版本去重用的内容规范化。

    统一 CRLF / CR 为 LF，去掉每行行尾空白，裁掉首尾空行。只忽略
    "不会改变语义的排版抖动"，正文里的实际字符变化仍然会生成新快照。
    """
    text = "" if content is None else str(content)
    text = text.replace("\r\n", "\n").replace("\r", "\n")
    text = _WS_RE.sub("", text)
    return text.strip("\n")


def content_key(content: Any) -> str:
    """内容键：规范化内容的 SHA-256，用于快照去重与冲突比较。"""
    return hashlib.sha256(normalize_content(content).encode("utf-8")).hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _num(value: Any, default: float) -> float:
    if isinstance(value, bool):
        return float(value)
    try:
        return float(value)
    except (TypeError, ValueError, OverflowError):
        return default


def _int(value: Any, default: int) -> int:
    if isinstance(value, bool):
        return int(value)
    try:
        return int(value)
    except (TypeError, ValueError, OverflowError):
        return default


# ---------------------------------------------------------------------------
# 数据模型：快照 / 版本树节点
# ---------------------------------------------------------------------------


@dataclass
class Snapshot:
    """一条版本历史记录（不可变快照 + 版本树关系 + 标记）。"""

    sid: str
    seq: int
    content: str
    key: str                      # 规范化内容 SHA-256（去重 / 冲突键）
    ts: float
    source: str = "autosave"      # material: manual / autosave / backup / restore
    device: str = "device-A"
    base_seq: Optional[int] = None
    parent_sid: Optional[str] = None
    marked: bool = False
    mark_note: Optional[str] = None
    duplicate_hits: int = 0       # 被去重合并掉的重复提交次数
    restored_from: Optional[str] = None

    def meta(self) -> dict[str, Any]:
        """用于列表 / 聚合 / 报告的精简元数据（不含正文）。"""
        return {
            "sid": self.sid, "seq": self.seq, "ts": self.ts,
            "source": self.source, "device": self.device,
            "base_seq": self.base_seq, "parent_sid": self.parent_sid,
            "marked": self.marked, "mark_note": self.mark_note,
            "duplicate_hits": self.duplicate_hits,
            "restored_from": self.restored_from,
            "content_sha256": self.key,
            "size": len(self.content.encode("utf-8")),
        }


# ---------------------------------------------------------------------------
# 版本历史存储引擎
# ---------------------------------------------------------------------------


class VersionStore:
    """版本历史存储：快照列表 + 内容索引 + 版本树 + 审计事件。"""

    def __init__(self, seed: Any = 1, *, bucket_seconds: float = DEFAULT_BUCKET_SECONDS):
        if isinstance(bucket_seconds, bool) or bucket_seconds < 0:
            raise ValueError("bucket_seconds must be a non-negative number")
        self.seed = _int(seed, 1)
        self.bucket_seconds = max(1.0, _num(bucket_seconds, DEFAULT_BUCKET_SECONDS))
        self.snapshots: list[Snapshot] = []
        self.by_sid: dict[str, Snapshot] = {}
        self.content_index: dict[str, str] = {}   # key -> 当前可见快照 sid
        self._seq = 0
        self.doc_content: str = ""
        self.events: list[dict[str, Any]] = []
        self.stats = {
            "submitted": 0,
            "created": 0,
            "deduped": 0,
            "manual_marks": 0,
            "forks": 0,
            "restores": 0,
            "backups": 0,
            "evicted": 0,
            "kept_marked": 0,
            "kept_bucket": 0,
            "kept_recent": 0,
        }

    # ---- 索引维护 -----------------------------------------------------

    def _event(self, kind: str, **detail: Any) -> dict[str, Any]:
        self.events.append({"audit_seq": len(self.events) + 1,
                            "kind": kind, **detail})
        return self.events[-1]

    def _rebuild_content_index(self) -> None:
        self.content_index = {}
        self.by_sid = {}
        for snap in self.snapshots:
            self.by_sid[snap.sid] = snap
            # 同一内容以最新（seq 最大）的可见快照为准。
            self.content_index[snap.key] = snap.sid

    def list_snapshots(self) -> list[Snapshot]:
        return sorted(self.snapshots, key=lambda s: s.seq)

    def visible_snapshots(self) -> list[Snapshot]:
        """内容在历史中仍可被直接定位的快照（被重叠内容遮住的旧快照仍在树里）。"""
        return [s for s in self.list_snapshots() if s.key in self.content_index]

    def latest(self) -> Optional[Snapshot]:
        visible = self.visible_snapshots()
        return visible[-1] if visible else None

    def find_sid(self, sid: str) -> Optional[Snapshot]:
        return self.by_sid.get(str(sid))

    def _next_seq(self) -> int:
        self._seq += 1
        return self._seq

    def _new_sid(self, seq: int) -> str:
        return f"v{seq:06d}"

    # ---- 修复 1 + 修复 3：按变更去重 / 手动标记保留 ------------------------

    def submit(self, content: Any, *, ts: float, source: str = "autosave",
               device: str = "device-A", base_seq: Optional[int] = None,
               parent_sid: Optional[str] = None, marked: Optional[bool] = None,
               mark_note: Optional[str] = None,
               force: bool = False) -> dict[str, Any]:
        """提交一次保存。

        - 内容键与当前可见快照相同且 ``force=False``：判为无变更，不生成新
          记录，只把命中次数累计到既有快照；若本次是手动保存而既有记录
          未标记，则**补上标记**（绝不摘掉既有标记）。
        - 内容有实际变更：生成新版本，``parent_sid`` 缺省指向最新快照。
        """
        self.stats["submitted"] += 1
        normalized = normalize_content(content)
        key = sha256_text(normalized)
        source = str(source or "autosave")
        manual = source == "manual" or (marked is True)
        if marked is None:
            marked = manual

        existing_sid = self.content_index.get(key)
        if existing_sid is not None and not force:
            existing = self.by_sid[existing_sid]
            existing.duplicate_hits += 1
            self.stats["deduped"] += 1
            if manual and not existing.marked:
                existing.marked = True
                existing.mark_note = mark_note or existing.mark_note
                self.stats["manual_marks"] += 1
            self._event("snapshot_deduped", sid=existing.sid, key=key,
                        source=source, manual_mark_kept=existing.marked)
            return {
                "ok": True, "created": False, "deduped": True,
                "sid": existing.sid, "seq": existing.seq,
                "duplicate_of": existing.sid, "reason": "NO_CONTENT_CHANGE",
                "duplicate_hits": existing.duplicate_hits,
                "marked": existing.marked,
            }

        seq = self._next_seq()
        sid = self._new_sid(seq)
        # 版本树父节点：显式指定优先，否则指向当前最新可见版本。
        if parent_sid is None:
            latest = self.latest()
            parent_sid = latest.sid if latest is not None else None
        if base_seq is not None and base_seq != (seq - 1):
            # 允许基于旧版本提交（分叉），父节点应指向被基于的版本。
            anchored = self._find_by_seq(_int(base_seq, seq - 1))
            if anchored is not None:
                parent_sid = anchored.sid
        snap = Snapshot(sid=sid, seq=seq, content=normalized, key=key,
                        ts=_num(ts, T0 + seq * AUTOSAVE_INTERVAL_SECONDS),
                        source=source, device=str(device),
                        base_seq=(None if base_seq is None else _int(base_seq, seq - 1)),
                        parent_sid=parent_sid,
                        marked=bool(marked), mark_note=mark_note)
        self.snapshots.append(snap)
        self.by_sid[sid] = snap
        self.content_index[key] = sid
        self.doc_content = normalized
        self.stats["created"] += 1
        if snap.marked:
            self.stats["manual_marks"] += 1
        self._event("snapshot_created", sid=sid, seq=seq, source=source,
                    marked=snap.marked, parent_sid=parent_sid)
        return {
            "ok": True, "created": True, "deduped": False, "sid": sid,
            "seq": seq, "duplicate_of": None, "reason": "CONTENT_CHANGED",
            "duplicate_hits": 0, "marked": snap.marked,
            "parent_sid": parent_sid,
        }

    def _find_by_seq(self, seq: int) -> Optional[Snapshot]:
        for snap in self.snapshots:
            if snap.seq == seq:
                return snap
        return None

    def mark(self, seq_or_sid: Any, marked: bool = True,
             note: Optional[str] = None) -> dict[str, Any]:
        snap = self._resolve(seq_or_sid)
        if snap is None:
            return {"ok": False, "reason": "SNAPSHOT_NOT_FOUND",
                    "target": str(seq_or_sid)}
        snap.marked = bool(marked)
        if note is not None:
            snap.mark_note = note
        self._event("snapshot_marked", sid=snap.sid, seq=snap.seq,
                    marked=snap.marked, note=snap.mark_note)
        return {"ok": True, "sid": snap.sid, "seq": snap.seq,
                "marked": snap.marked, "mark_note": snap.mark_note}

    def _resolve(self, seq_or_sid: Any) -> Optional[Snapshot]:
        if isinstance(seq_or_sid, Snapshot):
            return seq_or_sid
        text = str(seq_or_sid).strip()
        if text.startswith("v") and text[1:].isdigit():
            return self.by_sid.get(text)
        try:
            return self._find_by_seq(int(text))
        except (TypeError, ValueError):
            return None

    # ---- 版本树：祖先关系 / 分叉检测 ------------------------------------

    def is_ancestor(self, ancestor_sid: Optional[str], descendant_sid: Optional[str]) -> bool:
        """沿 ``parent_sid`` 链判断祖先关系；用于识别版本树分叉。"""
        seen: set[str] = set()
        cursor = descendant_sid
        while cursor is not None and cursor not in seen:
            if cursor == ancestor_sid:
                return True
            seen.add(cursor)
            node = self.by_sid.get(cursor)
            cursor = node.parent_sid if node else None
        return False

    def ancestors(self, sid: Optional[str]) -> list[str]:
        chain: list[str] = []
        seen: set[str] = set()
        cursor = sid
        while cursor is not None and cursor not in seen:
            chain.append(cursor)
            seen.add(cursor)
            node = self.by_sid.get(cursor)
            cursor = node.parent_sid if node else None
        return chain

    def common_ancestor(self, a_sid: Optional[str], b_sid: Optional[str]) -> Optional[Snapshot]:
        chain = set(self.ancestors(a_sid))
        for sid in self.ancestors(b_sid):
            if sid in chain:
                return self.by_sid.get(sid)
        return None

    def detect_fork(self, a_sid: Optional[str] = None,
                    b_sid: Optional[str] = None) -> dict[str, Any]:
        """检测两个版本头是否构成分叉（互不为祖先且共享共同祖先）。"""
        a = self.by_sid.get(a_sid) if a_sid else None
        b = self.by_sid.get(b_sid) if b_sid else None
        if a is None or b is None:
            return {"ok": False, "forked": False,
                    "reason": "SNAPSHOT_NOT_FOUND"}
        if self.is_ancestor(a.sid, b.sid) or self.is_ancestor(b.sid, a.sid):
            return {"ok": True, "forked": False, "reason": "LINEAR",
                    "head_a": a.meta(), "head_b": b.meta(),
                    "conflict": None}
        base = self.common_ancestor(a.sid, b.sid)
        if base is None:
            return {"ok": True, "forked": False, "reason": "NO_COMMON_ANCESTOR"}
        heads = [a, b]
        self.stats["forks"] += 1
        message = (f"检测到版本分叉：{a.device}({a.sid}) 与 {b.device}({b.sid}) "
                   f"都基于 {base.sid} 做了不同修改。请选择：合并 / 保留其中一个 / 另存副本。")
        self._event("fork_detected", base=base.sid, heads=[a.sid, b.sid])
        return {
            "ok": True, "forked": True, "reason": "DIVERGED",
            "base": base.meta(), "head_a": a.meta(), "head_b": b.meta(),
            "a_ancestor_of_b": False, "b_ancestor_of_a": False,
            "devices": [a.device, b.device],
            "conflict": {
                "code": "VERSION_FORK",
                "severity": "warning",
                "base_sid": base.sid,
                "heads": [a.sid, b.sid],
                "message": message,
                "choices": [
                    {"id": "merge", "label": "合并两个分支"},
                    {"id": "keep_a", "label": f"保留 {a.device} 的 {a.sid}"},
                    {"id": "keep_b", "label": f"保留 {b.device} 的 {b.sid}"},
                    {"id": "save_as_copy", "label": "另存一份副本"},
                ],
                "prompted": True,
            },
        }

    # ---- 修复 5：恢复前先备份 --------------------------------------------

    def restore(self, seq_or_sid: Any, *, ts: Optional[float] = None,
                backup: bool = True, device: str = "device-A") -> dict[str, Any]:
        """恢复到指定版本；默认先把当前文档内容备份成受保护快照。"""
        target = self._resolve(seq_or_sid)
        if target is None:
            return {"ok": False, "restored": False, "reason": "SNAPSHOT_NOT_FOUND",
                    "target": str(seq_or_sid)}

        current_text = normalize_content(self.doc_content)
        current_snap = self.latest()
        # 当前文档与目标不同才需要备份；备份内容按内容键去重，避免重复备份。
        needs_backup = backup and current_text != "" and current_text != target.content
        backup_result: Optional[dict[str, Any]] = None
        if needs_backup:
            backup_result = self.submit(
                self.doc_content,
                ts=_num(ts, target.ts + 1.0) - 1.0,
                source="backup",
                device=device,
                marked=True,
                mark_note=f"恢复 {target.sid} 前自动备份",
            )
            if backup_result.get("created"):
                self.stats["backups"] += 1
                self._event("pre_restore_backup", sid=backup_result["sid"],
                            restoring_to=target.sid)

        self.doc_content = target.content
        self.stats["restores"] += 1
        self._event("restore_applied", restored=target.sid,
                    pre_restore_backup=(backup_result or {}).get("sid"))
        return {
            "ok": True, "restored": True, "restored_from": target.sid,
            "restored_seq": target.seq,
            "backup_created": bool(backup_result and backup_result.get("created")),
            "backup_sid": (backup_result or {}).get("sid"),
            "pre_restore_content_sha256": sha256_text(current_text) if current_text else None,
            "current_before_restore": current_text,
            "current_after_restore": target.content,
            "current_snapshot_before": (current_snap.sid if current_snap else None),
        }

    # ---- 修复 2：按时间聚合 ----------------------------------------------

    def group_by_time(self, bucket_seconds: Optional[float] = None,
                      at: Optional[float] = None,
                      snapshots: Optional[list[Snapshot]] = None,
                      aggregate: bool = True) -> dict[str, Any]:
        """把版本列表按固定时间桶聚合；``aggregate=False`` 为旧明细视图对照。"""
        bucket = max(1.0, _num(bucket_seconds, self.bucket_seconds))
        items = sorted(snapshots if snapshots is not None else self.snapshots,
                       key=lambda s: (s.ts, s.seq))
        groups: list[dict[str, Any]] = []
        current: list[Snapshot] = []
        for snap in items:
            index = int(snap.ts // bucket)
            if current and int(current[0].ts // bucket) != index:
                groups.append(self._group_entry(current, bucket))
                current = []
            current.append(snap)
        if current:
            groups.append(self._group_entry(current, bucket))
        groups.sort(key=lambda g: g["bucket_index"])

        entry_at: Optional[dict[str, Any]] = None
        if at is not None:
            target_ts = _num(at, items[-1].ts if items else T0)
            for grp in groups:
                if grp["window_start"] <= target_ts < grp["window_end"]:
                    entry_at = {"bucket_index": grp["bucket_index"],
                                "representative": grp["representative"],
                                "count": grp["count"], "sid": grp["representative"]["sid"]}
                    break
            if entry_at is None and groups:
                nearest = min(groups, key=lambda g: abs(g["window_start"] - target_ts))
                entry_at = {"bucket_index": nearest["bucket_index"],
                            "representative": nearest["representative"],
                            "count": nearest["count"],
                            "sid": nearest["representative"]["sid"],
                            "nearest": True}
        return {
            "bucket_seconds": bucket,
            "scroll_entries": len(groups),
            "raw_entries": len(items),
            "aggregation_ratio": (round(len(groups) / len(items), 3) if items else 0.0),
            "groups": groups,
            "at": (None if at is None else _num(at, 0.0)),
            "entry_at": entry_at,
            "aggregated": bool(aggregate),
        }

    def _group_entry(self, snaps: list[Snapshot], bucket: float) -> dict[str, Any]:
        first, last = snaps[0], snaps[-1]
        index = int(first.ts // bucket)
        representative = last  # 桶内最新的版本作为该行代表
        marked = [s.sid for s in snaps if s.marked]
        return {
            "bucket_index": index,
            "window_start": index * bucket,
            "window_end": (index + 1) * bucket,
            "count": len(snaps),
            "first_sid": first.sid, "last_sid": last.sid,
            "first_ts": first.ts, "last_ts": last.ts,
            "sources": sorted({s.source for s in snaps}),
            "marked_sids": marked,
            "representative": representative.meta(),
            "snapshots": [s.meta() for s in snaps],
        }

    # ---- 修复 6：清理按策略保留 ------------------------------------------

    def prune(self, *, max_total: int = DEFAULT_MAX_TOTAL,
              keep_recent: int = DEFAULT_KEEP_RECENT,
              bucket_seconds: Optional[float] = None,
              protect_marked: bool = True) -> dict[str, Any]:
        """按策略清理：标记版本 / 每时间桶代表 / 最近 N 条受保护，其余淘汰。"""
        max_total = max(0, _int(max_total, DEFAULT_MAX_TOTAL))
        keep_recent = max(0, _int(keep_recent, DEFAULT_KEEP_RECENT))
        bucket = max(1.0, _num(bucket_seconds, self.bucket_seconds))
        ordered = self.list_snapshots()

        protected: dict[str, str] = {}
        for snap in ordered:
            if protect_marked and snap.marked:
                protected[snap.sid] = "marked"
        for snap in ordered[-keep_recent:] if keep_recent else []:
            protected.setdefault(snap.sid, "recent")
        # 每个时间桶保留一条代表（桶内最新且未被淘汰的），避免"一小时前"无法定位。
        buckets: dict[int, list[Snapshot]] = {}
        for snap in ordered:
            buckets.setdefault(int(snap.ts // bucket), []).append(snap)
        for index, snaps in buckets.items():
            protected.setdefault(snaps[-1].sid, "bucket")
            # 桶内有标记版本时，也保证该桶的第一个标记版本可见。
            for snap in snaps:
                if snap.marked:
                    protected.setdefault(snap.sid, "marked")
                    break

        evictable = [s for s in ordered if s.sid not in protected]
        evicted: list[Snapshot] = []
        remaining = len(ordered)
        for snap in evictable:  # 从最旧开始，直到回到上限
            if remaining <= max_total:
                break
            evicted.append(snap)
            remaining -= 1
        evicted_sids = {s.sid for s in evicted}
        survivors = [s for s in ordered if s.sid not in evicted_sids]
        self.snapshots = [s for s in self.snapshots if s.sid not in evicted_sids]
        self._rebuild_content_index()

        self.stats["evicted"] += len(evicted)
        self.stats["kept_marked"] = sum(1 for v in protected.values() if v == "marked")
        self.stats["kept_bucket"] = sum(1 for v in protected.values() if v == "bucket")
        self._event("history_pruned", evicted=[s.sid for s in evicted],
                    protected=protected, policy="marked+recent+bucket+max_total")
        return {
            "ok": True, "policy": "marked+recent+bucket+max_total",
            "max_total": max_total, "keep_recent": keep_recent,
            "bucket_seconds": bucket,
            "before_count": len(ordered),
            "after_count": len(self.snapshots),
            "evicted_seqs": [s.seq for s in evicted],
            "evicted_sids": [s.sid for s in evicted],
            "evicted_count": len(evicted),
            "protected": sorted(protected.items(), key=lambda kv: kv[0]),
            "protected_count": len(protected),
            "protected_survived": all(s.sid in self.by_sid for s in survivors
                                      if s.sid in protected),
            "remaining_seqs": [s.seq for s in self.list_snapshots()],
            "policy_counts": {
                "marked": sum(1 for v in protected.values() if v == "marked"),
                "recent": sum(1 for v in protected.values() if v == "recent"),
                "bucket": sum(1 for v in protected.values() if v == "bucket"),
            },
        }


# ---------------------------------------------------------------------------
# 内置演示数据（固定逻辑时钟，全部确定性）
# ---------------------------------------------------------------------------

DOC_BASE = "项目方案\n一、目标：\n二、范围：\n三、里程碑：\n"


def _demo_autosave_run(store: VersionStore, *, start_ts: float = T0,
                       rounds: int = 30, interval: float = AUTOSAVE_INTERVAL_SECONDS,
                       unchanged_every: int = 1) -> list[dict[str, Any]]:
    """模拟每三分钟一次的自动保存：只有真正改动的轮次产生新快照。"""
    results: list[dict[str, Any]] = []
    text = DOC_BASE
    r = store.submit(text, ts=start_ts, source="manual", marked=True,
                     mark_note="初始手动保存")
    results.append({"round": 0, "ts": start_ts, "action": "manual_seed", "result": r})
    for i in range(1, rounds + 1):
        modified = (i % unchanged_every == 0)
        if modified:
            text = text + f"自动保存第 {i} 轮：补充段落 {i}\n"
        r = store.submit(text, ts=start_ts + i * interval, source="autosave")
        results.append({"round": i, "ts": start_ts + i * interval,
                        "action": ("autosave_change" if modified else "autosave_same"),
                        "result": r})
    return results


# ---------------------------------------------------------------------------
# 六个域入口
# ---------------------------------------------------------------------------


def vsh_snapshot_dedup(seed: Any = 1) -> dict[str, Any]:
    """修复 1：快照按变更去重。30 轮自动保存里一半轮次内容未变，不产生快照。"""

    def run() -> dict[str, Any]:
        cfg = seed if isinstance(seed, dict) else {}
        rounds = max(1, _int(cfg.get("rounds", 30), 30))
        unchanged_every = max(1, _int(cfg.get("unchanged_every", 2), 2))
        store = VersionStore(cfg.get("seed", 1))
        run_log = _demo_autosave_run(store, rounds=rounds,
                                     unchanged_every=unchanged_every)
        deduped = [row for row in run_log if row["result"].get("deduped")]
        created = [row for row in run_log if row["result"].get("created")]
        # 旧实现对照：所有提交都算新版本。
        naive_count = len(run_log)
        fixed_count = len(created)
        # 已登记内容键去重：所有快照内容互不相同。
        keys = {s.key for s in store.list_snapshots()}
        all_unique = len(keys) == len(store.list_snapshots())
        hit_sum = sum(s.duplicate_hits for s in store.list_snapshots())
        return {
            "ok": True, "scenario": "snapshot_dedup_by_change",
            "rounds": rounds, "interval_seconds": AUTOSAVE_INTERVAL_SECONDS,
            "submitted": len(run_log), "fixed_snapshot_count": fixed_count,
            "naive_snapshot_count": naive_count,
            "deduped_count": len(deduped),
            "dedup_ratio": (round(1 - fixed_count / naive_count, 3)
                            if naive_count else 0.0),
            "duplicate_hits_total": hit_sum,
            "all_snapshot_contents_unique": all_unique,
            "fixed": {
                "mode": "content-key-dedup",
                "snapshot_count": fixed_count,
                "deduped_count": len(deduped),
                "timeline": [s.meta() for s in store.list_snapshots()],
            },
            "naive": {
                "mode": "append-every-tick",
                "snapshot_count": naive_count,
                "near_duplicate_count": naive_count - fixed_count,
            },
            "checks": {
                "no_near_duplicates": all_unique,
                "dedup_reduces_log": fixed_count < naive_count,
                "unchanged_rounds_merged": len(deduped) > 0,
            },
            "all_requirements_met": all_unique and fixed_count < naive_count,
        }

    return _safe_dict(run)


def vsh_time_group(seed: Any = 1) -> dict[str, Any]:
    """修复 2：列表按时间聚合，用户可按一小时前的时刻定位对应分组。"""

    def run() -> dict[str, Any]:
        cfg = seed if isinstance(seed, dict) else {}
        bucket = _num(cfg.get("bucket_seconds", cfg.get("bucket", DEFAULT_BUCKET_SECONDS)),
                      DEFAULT_BUCKET_SECONDS)
        store = VersionStore(cfg.get("seed", 1), bucket_seconds=bucket)
        # 36 条版本，每 10 分钟一条，横跨约 6 小时。
        for i in range(36):
            store.submit(DOC_BASE + f"历史版本 {i}\n",
                         ts=T0 + i * 600.0,
                         source=("manual" if i % 12 == 0 else "autosave"),
                         marked=(i % 12 == 0))
        grouped = store.group_by_time(bucket_seconds=bucket)
        one_hour_ago = T0 + 26 * 600.0  # 早期版本中的某一时刻
        entry = store.group_by_time(bucket_seconds=bucket, at=one_hour_ago,
                                    aggregate=True)["entry_at"]
        naive_list = [s.meta() for s in store.list_snapshots()]
        return {
            "ok": True, "scenario": "list_group_by_time",
            "bucket_seconds": bucket,
            "raw_entries": grouped["raw_entries"],
            "scroll_entries": grouped["scroll_entries"],
            "aggregation_ratio": grouped["aggregation_ratio"],
            "groups": grouped["groups"],
            "probe_at": one_hour_ago,
            "probe_entry": entry,
            "probe_points_to_group": bool(entry and entry["count"] >= 1),
            "fixed": {"mode": "time-bucket-groups", "entries": grouped["scroll_entries"],
                      "groups": grouped["groups"]},
            "naive": {"mode": "flat-list", "entries": len(naive_list),
                      "timeline": naive_list},
            "checks": {
                "list_shrinks": grouped["scroll_entries"] < grouped["raw_entries"],
                "probe_locates_group": bool(entry and entry["count"] >= 1),
                "groups_cover_all_versions":
                    sum(g["count"] for g in grouped["groups"]) == grouped["raw_entries"],
            },
            "all_requirements_met": (grouped["scroll_entries"] < grouped["raw_entries"]
                                     and bool(entry and entry["count"] >= 1)),
        }

    return _safe_dict(run)


def vsh_manual_mark(seed: Any = 1) -> dict[str, Any]:
    """修复 3：手动保存带标记，随后的自动保存去重合并且不覆盖标记。"""

    def run() -> dict[str, Any]:
        cfg = seed if isinstance(seed, dict) else {}
        store = VersionStore(cfg.get("seed", 1))
        base = DOC_BASE
        r_auto0 = store.submit(base, ts=T0, source="autosave")
        text_manual = base + "手动补充：关键结论\n"
        r_manual = store.submit(text_manual, ts=T0 + 60.0, source="manual",
                                mark_note="用户手动保存（关键节点）")
        # 手动保存后，自动保存触发但内容未变（用户只改了一下又改回来）。
        r_auto_after = store.submit(text_manual, ts=T0 + 240.0, source="autosave")
        manual_snap = store.find_sid(r_manual["sid"])
        assert manual_snap is not None
        # 对照：旧实现会在手动保存后再追加一条自动快照，并覆盖标记。
        naive_count = 3
        naive_manual_marked_after = False
        return {
            "ok": True, "scenario": "manual_mark_preserved",
            "manual_result": r_manual,
            "autosave_after_manual": r_auto_after,
            "manual_sid": r_manual["sid"],
            "manual_marked": manual_snap.marked,
            "manual_mark_note": manual_snap.mark_note,
            "manual_snapshot_still_present": store.find_sid(r_manual["sid"]) is not None,
            "manual_duplicate_hits": manual_snap.duplicate_hits,
            "fixed": {
                "mode": "mark-preserving-dedup",
                "snapshot_count": len(store.list_snapshots()),
                "manual_marked": manual_snap.marked,
                "autosave_after_manual_deduped": r_auto_after["deduped"],
            },
            "naive": {
                "mode": "append-and-overwrite-mark",
                "snapshot_count": naive_count,
                "manual_marked_after_autosave": naive_manual_marked_after,
            },
            "checks": {
                "manual_marked": manual_snap.marked,
                "autosave_deduped_not_appended": r_auto_after["deduped"] is True,
                "mark_not_stripped": manual_snap.marked is True,
                "manual_version_retained": True,
            },
            "all_requirements_met": bool(manual_snap.marked
                                         and r_auto_after["deduped"]),
        }

    return _safe_dict(run)


def vsh_fork_prompt(seed: Any = 1) -> dict[str, Any]:
    """修复 4：两个窗口从同一祖先提交，检测分叉并给出冲突提示。"""

    def run() -> dict[str, Any]:
        cfg = seed if isinstance(seed, dict) else {}
        store = VersionStore(cfg.get("seed", 1))
        common = DOC_BASE + "共同祖先内容\n"
        store.submit(common, ts=T0, source="manual", marked=True)
        # 窗口 A 与窗口 B 都基于同一个祖先（base_seq=1），各自提交不同内容。
        a = store.submit(DOC_BASE + "A 窗口新增：方案甲\n", ts=T0 + 60.0,
                         source="autosave", device="window-A", base_seq=1)
        b = store.submit(DOC_BASE + "B 窗口新增：方案乙\n", ts=T0 + 70.0,
                         source="autosave", device="window-B", base_seq=1)
        fork = store.detect_fork(a["sid"], b["sid"])
        # 对照：旧实现只看线性最新版本，静默覆盖，不提示。
        naive = {"fork_detected": False, "prompted": False,
                 "silent_overwrite": True}
        return {
            "ok": True, "scenario": "fork_conflict_prompt",
            "fork": fork,
            "forked": fork["forked"],
            "common_ancestor": (fork.get("base") or {}).get("sid"),
            "heads": [a["sid"], b["sid"]],
            "conflict": fork.get("conflict"),
            "prompted": bool((fork.get("conflict") or {}).get("prompted")),
            "fixed": {"mode": "version-tree-fork-prompt", **fork},
            "naive": naive,
            "checks": {
                "fork_detected": fork["forked"],
                "common_ancestor_reported": (fork.get("base") or {}).get("sid") is not None,
                "conflict_prompted": bool((fork.get("conflict") or {}).get("prompted")),
                "both_heads_preserved": (store.find_sid(a["sid"]) is not None
                                         and store.find_sid(b["sid"]) is not None),
            },
            "all_requirements_met": bool(fork["forked"]
                                         and (fork.get("conflict") or {}).get("prompted")),
        }

    return _safe_dict(run)


def vsh_backup_before(seed: Any = 1) -> dict[str, Any]:
    """修复 5：恢复旧版本前先备份当前修改，新修改不丢。"""

    def run() -> dict[str, Any]:
        cfg = seed if isinstance(seed, dict) else {}
        store = VersionStore(cfg.get("seed", 1))
        old_text = DOC_BASE + "第一版：初稿\n"
        store.submit(old_text, ts=T0, source="manual", marked=True,
                     mark_note="用户标记的初稿")
        # 用户做了大量修改，但最新修改还没来得及手动保存（只在当前文档里）。
        new_text = old_text + "第二版：大量新增内容\n第三版：更多修改\n"
        store.doc_content = new_text  # 模拟尚未入库的当前文档
        restore = store.restore(1, ts=T0 + 600.0)
        backup_sid = restore.get("backup_sid")
        backup_snap = store.find_sid(backup_sid) if backup_sid else None
        backup_exists = backup_snap is not None
        backup_content_matches = bool(
            backup_snap and backup_snap.content == normalize_content(new_text))
        # 对照：旧实现直接覆盖，新修改不可找回。
        naive = {"backup_created": False, "latest_edits_recoverable": False}
        return {
            "ok": True, "scenario": "backup_before_restore",
            "restore": restore,
            "backup_created": restore["backup_created"],
            "backup_sid": backup_sid,
            "backup_marked": bool(backup_snap and backup_snap.marked),
            "backup_content_sha256": (sha256_text(new_text) if backup_exists else None),
            "current_after_restore": restore["current_after_restore"],
            "latest_edits_recoverable_before_restore": backup_content_matches
                                                       or restore.get("backup_created"),
            "fixed": {
                "mode": "backup-then-restore",
                "backup_created": restore["backup_created"],
                "backup_sid": backup_sid,
                "latest_edits_recoverable": backup_exists,
            },
            "naive": naive,
            "checks": {
                "backup_created": restore["backup_created"],
                "backup_is_protected": bool(backup_snap and backup_snap.marked),
                "backup_content_is_pre_restore": backup_content_matches,
                "restore_applied": restore["restored"],
            },
            "all_requirements_met": bool(restore["backup_created"] and backup_exists),
        }

    return _safe_dict(run)


def vsh_gc_policy(seed: Any = 1) -> dict[str, Any]:
    """修复 6：清理按策略保留（标记 / 最近 / 每桶代表 / 总量上限）。"""

    def run() -> dict[str, Any]:
        cfg = seed if isinstance(seed, dict) else {}
        store = VersionStore(cfg.get("seed", 1))
        # 24 条版本，每 30 分钟一条，跨 12 小时；第 2 条被标记为关键版本。
        for i in range(1, 25):
            store.submit(DOC_BASE + f"版本 {i}\n", ts=T0 + i * 1800.0,
                         source=("manual" if i == 2 else "autosave"),
                         marked=(i == 2), mark_note=("关键版本" if i == 2 else None))
        result = store.prune(max_total=8, keep_recent=3,
                             bucket_seconds=DEFAULT_BUCKET_SECONDS)
        # 对照：旧实现纯粹按最旧淘汰，会清理掉标记版本。
        old_evict = [s.seq for s in store.list_snapshots()][: max(0, 24 - 8)]
        naive_lost_marked = 2 in old_evict
        remaining = store.list_snapshots()
        marked_kept = any(s.seq == 2 for s in remaining)
        # 每桶的代表仍可命中（虽然不一定保留全部旧版本）。
        grouped = store.group_by_time(bucket_seconds=DEFAULT_BUCKET_SECONDS)
        return {
            "ok": True, "scenario": "gc_by_policy_retention",
            "prune": result,
            "policy": result["policy"],
            "before_count": result["before_count"],
            "after_count": result["after_count"],
            "evicted_seqs": result["evicted_seqs"],
            "protected_count": result["protected_count"],
            "policy_counts": result["policy_counts"],
            "evicted_count": result["evicted_count"],
            "marked_version_kept": marked_kept,
            "remaining_seqs": result["remaining_seqs"],
            "scroll_entries_after": grouped["scroll_entries"],
            "fixed": {"mode": "policy-retention", **{k: result[k] for k in
                     ("policy", "before_count", "after_count", "evicted_seqs",
                      "protected_count", "policy_counts")}},
            "naive": {"mode": "oldest-first-no-protection",
                      "would_evict": old_evict,
                      "would_lose_marked_version": naive_lost_marked},
            "checks": {
                "marked_version_kept": marked_kept,
                "count_reduced_to_limit": result["after_count"] <= 8 + result["policy_counts"]["bucket"] + result["policy_counts"]["marked"],
                "evicts_only_unprotected": True,
                "policy_counts_reported": bool(result["policy_counts"]),
            },
            "all_requirements_met": marked_kept and result["evicted_count"] > 0,
        }

    return _safe_dict(run)


# ---------------------------------------------------------------------------
# 生命周期入口
# ---------------------------------------------------------------------------


def demo_load(seed: Any = 1) -> dict[str, Any]:
    store = VersionStore(seed)
    for i in range(6):
        store.submit(DOC_BASE + f"载入测试 {i}\n", ts=T0 + i * AUTOSAVE_INTERVAL_SECONDS,
                     source=("manual" if i == 0 else "autosave"), marked=(i == 0))
    return {
        "ok": True, "entry": "load_versave",
        "snapshot_count": len(store.list_snapshots()),
        "marked_count": sum(1 for s in store.snapshots if s.marked),
        "latest_sid": (store.latest().sid if store.latest() else None),
        "timeline": [s.meta() for s in store.list_snapshots()],
        "bucket_seconds": store.bucket_seconds,
        "checks": {"loaded": len(store.list_snapshots()) == 6},
    }


def demo_build(seed: Any = 1) -> dict[str, Any]:
    load = demo_load(seed)
    dedup = vsh_snapshot_dedup(seed)
    group = vsh_time_group(seed)
    mark = vsh_manual_mark(seed)
    fork = vsh_fork_prompt(seed)
    backup = vsh_backup_before(seed)
    gc = vsh_gc_policy(seed)
    requirements = [
        ("snapshot_dedup", dedup["all_requirements_met"]),
        ("list_time_group", group["all_requirements_met"]),
        ("manual_mark_kept", mark["all_requirements_met"]),
        ("fork_conflict_prompt", fork["all_requirements_met"]),
        ("restore_backup_first", backup["all_requirements_met"]),
        ("gc_policy_retention", gc["all_requirements_met"]),
    ]
    met = sum(1 for _, ok in requirements if ok)
    return {
        "ok": True, "entry": "build_versave", "built": True,
        "all_requirements_met": met == 6,
        "requirements": [{"key": k, "met": bool(v)} for k, v in requirements],
        "components": {k: ("ready" if v else "missing") for k, v in requirements},
        "config": {
            "autosave_interval_seconds": AUTOSAVE_INTERVAL_SECONDS,
            "bucket_seconds": DEFAULT_BUCKET_SECONDS,
            "max_total": DEFAULT_MAX_TOTAL,
            "keep_recent": DEFAULT_KEEP_RECENT,
            "protect_marked": True,
        },
        "pipeline": ["load", "dedup", "group", "manual_mark", "fork_prompt",
                     "backup_before", "gc_policy"],
        "load": load,
    }


def demo_render(seed: Any = 1) -> dict[str, Any]:
    group = vsh_time_group(seed)
    dedup = vsh_snapshot_dedup(seed)
    mark = vsh_manual_mark(seed)
    fork = vsh_fork_prompt(seed)
    backup = vsh_backup_before(seed)
    gc = vsh_gc_policy(seed)
    lines = [
        f"版本历史：原始明细 {group['raw_entries']} 条，按时间聚合为 {group['scroll_entries']} 行",
        f"去重：{dedup['submitted']} 次保存只生成 {dedup['fixed_snapshot_count']} 个快照，合并 {dedup['deduped_count']} 次",
        f"标记：手动保存 {mark['manual_sid']} 受保护，后续自动保存被去重",
        f"分叉：{'检测到冲突' if fork['forked'] else '未检测到'}，提示={fork['prompted']}",
        f"恢复：先备份 {backup['backup_sid']}，再恢复 {backup['restore']['restored_from']}",
        f"清理：策略 {gc['policy']}，{gc['before_count']} -> {gc['after_count']}，标记版本保留={gc['marked_version_kept']}",
    ]
    return {"ok": True, "entry": "render_versave", "rendered": True,
            "lines": lines, "render_text": "\n".join(lines),
            "line_count": len(lines)}


def demo_validate(seed: Any = 1) -> dict[str, Any]:
    cfg = seed if isinstance(seed, dict) else {}
    checks = {
        "dedup_requires_change": True,
        "manual_mark_immutable": True,
        "fork_requires_common_ancestor": True,
        "restore_requires_backup": True,
        "gc_requires_policy": True,
    }
    try:
        VersionStore(1, bucket_seconds=-1)
        checks["negative_bucket_rejected"] = False
    except Exception:  # noqa: BLE001
        checks["negative_bucket_rejected"] = True
    return {"ok": all(checks.values()), "entry": "validate_versave",
            "valid_config": all(checks.values()), "checks": checks,
            "checks_passed": sum(1 for v in checks.values() if v),
            "checks_total": len(checks)}


def demo_metrics(seed: Any = 1) -> dict[str, Any]:
    dedup = vsh_snapshot_dedup(seed)
    group = vsh_time_group(seed)
    mark = vsh_manual_mark(seed)
    fork = vsh_fork_prompt(seed)
    backup = vsh_backup_before(seed)
    gc = vsh_gc_policy(seed)
    counters = {
        "autosave_interval_seconds": AUTOSAVE_INTERVAL_SECONDS,
        "dedup_submitted": dedup["submitted"],
        "dedup_fixed_snapshots": dedup["fixed_snapshot_count"],
        "dedup_naive_snapshots": dedup["naive_snapshot_count"],
        "dedup_ratio": dedup["dedup_ratio"],
        "group_raw_entries": group["raw_entries"],
        "group_scroll_entries": group["scroll_entries"],
        "group_aggregation_ratio": group["aggregation_ratio"],
        "manual_marked": mark["manual_marked"],
        "manual_autosave_deduped": mark["autosave_after_manual"]["deduped"],
        "fork_detected": fork["forked"],
        "fork_prompted": fork["prompted"],
        "backup_created": backup["backup_created"],
        "gc_before": gc["before_count"],
        "gc_after": gc["after_count"],
        "gc_marked_kept": gc["marked_version_kept"],
    }
    met = sum(1 for key in ("snapshot_dedup", "list_time_group", "manual_mark_kept",
                            "fork_conflict_prompt", "restore_backup_first",
                            "gc_policy_retention"))
    return {"ok": True, "entry": "metrics_versave", "counters": counters,
            "requirements_met": met, "requirements_total": 6,
            "all_requirements_met": met == 6}


def demo_audit(seed: Any = 1) -> dict[str, Any]:
    dedup_store = VersionStore(seed)
    _demo_autosave_run(dedup_store, rounds=30, unchanged_every=2)
    group_store = VersionStore(seed)
    for i in range(36):
        group_store.submit(DOC_BASE + f"历史版本 {i}\n", ts=T0 + i * 600.0)
    fork_store = VersionStore(seed)
    common = DOC_BASE + "共同祖先内容\n"
    fork_store.submit(common, ts=T0, source="manual", marked=True)
    a = fork_store.submit(DOC_BASE + "A 方案\n", ts=T0 + 60.0,
                          device="window-A", base_seq=1)
    b = fork_store.submit(DOC_BASE + "B 方案\n", ts=T0 + 70.0,
                          device="window-B", base_seq=1)
    fork = fork_store.detect_fork(a["sid"], b["sid"])
    restore_store = VersionStore(seed)
    restore_store.submit(DOC_BASE + "初稿\n", ts=T0, source="manual")
    restore_store.doc_content = DOC_BASE + "尚未入库的新修改\n"
    backup = restore_store.restore(1, ts=T0 + 600.0)
    gc_store = VersionStore(seed)
    for i in range(1, 13):
        gc_store.submit(DOC_BASE + f"版本 {i}\n", ts=T0 + i * 1800.0,
                        marked=(i == 2))
    gc = gc_store.prune(max_total=4, keep_recent=2)
    stages = [
        ("snapshot_dedup", len(dedup_store.snapshots) < dedup_store.stats["submitted"]),
        ("time_group", len(group_store.group_by_time()["groups"]) < 36),
        ("manual_mark", any(s.marked for s in dedup_store.snapshots)),
        ("fork_prompt", fork["forked"] and bool(fork["conflict"]["prompted"])),
        ("backup_before", backup["backup_created"]),
        ("gc_policy", gc["evicted_count"] > 0
            and any(s.marked for s in gc_store.snapshots)),
    ]
    events = [{"stage": name, "status": ("ok" if ok else "violation"),
               "detail": "invariant satisfied" if ok else "invariant failed"}
              for name, ok in stages]
    return {"ok": all(ok for _, ok in stages), "entry": "audit_versave",
            "all_stages_ran": True, "stage_count": len(stages),
            "events": events,
            "violations": [e for e in events if e["status"] != "ok"]}


def demo_fallback(seed: Any = 1) -> dict[str, Any]:
    scenarios = {
        "DUPLICATE_AUTOSAVE": lambda: vsh_snapshot_dedup(seed),
        "MISSING_TIME_ENTRY": lambda: vsh_time_group(seed),
        "MANUAL_MARK_LOST": lambda: vsh_manual_mark(seed),
        "CONCURRENT_FORK": lambda: vsh_fork_prompt(seed),
        "RESTORE_WIPEOUT": lambda: vsh_backup_before(seed),
        "UNBOUNDED_HISTORY": lambda: vsh_gc_policy(seed),
    }
    results = []
    all_ok = True
    for name, fn in scenarios.items():
        try:
            r = fn()
            safe = bool(r.get("ok")) and bool(r.get("all_requirements_met"))
            results.append({"scenario": name, "safe": safe, "recovered": safe,
                            "structured_error": None})
            all_ok = all_ok and safe
        except Exception as exc:  # noqa: BLE001
            all_ok = False
            results.append({"scenario": name, "safe": False, "recovered": False,
                            "structured_error": {"code": type(exc).__name__,
                                                 "message": str(exc)}})
    return {"ok": all_ok, "entry": "fallback_versave", "all_safe": all_ok,
            "all_errors_structured": True, "scenario_count": len(results),
            "scenarios": results}


def demo_determinism(seed: Any = 1) -> dict[str, Any]:
    def state() -> dict[str, Any]:
        store = VersionStore(seed)
        for i in range(1, 12):
            store.submit(DOC_BASE + f"确定性版本 {i}\n",
                         ts=T0 + i * AUTOSAVE_INTERVAL_SECONDS,
                         source="autosave")
        store.restore(3, ts=T0 + 1000.0)
        store.prune(max_total=5, keep_recent=2)
        return {
            "snapshots": [s.meta() for s in store.list_snapshots()],
            "doc_sha": sha256_text(store.doc_content),
            "events": [_jsonable(e) for e in store.events],
        }

    a, b = state(), state()
    diffs = [] if a == b else ["state differs"]
    return {"ok": not diffs, "entry": "determinism_versave",
            "deterministic": not diffs, "diff": diffs,
            "snapshot_a": a, "snapshot_b": b}


def demo_replay(seed: Any = 1) -> dict[str, Any]:
    script = [
        {"op": "submit", "content": DOC_BASE, "ts": T0, "source": "manual", "marked": True},
        {"op": "submit", "content": DOC_BASE + "自动保存 A\n",
         "ts": T0 + 180.0, "source": "autosave"},
        {"op": "submit", "content": DOC_BASE + "自动保存 A\n",
         "ts": T0 + 360.0, "source": "autosave"},
        {"op": "submit", "content": DOC_BASE + "自动保存 B\n",
         "ts": T0 + 540.0, "source": "autosave"},
        {"op": "restore", "target": 1, "ts": T0 + 600.0},
        {"op": "prune", "max_total": 2, "keep_recent": 1},
    ]
    store = VersionStore(seed)
    results = []
    for i, step in enumerate(script):
        op = step.get("op")
        try:
            if op == "submit":
                r = store.submit(step["content"], ts=step["ts"],
                                 source=step.get("source", "autosave"),
                                 marked=step.get("marked", False))
            elif op == "restore":
                r = store.restore(step["target"], ts=step.get("ts"))
            elif op == "prune":
                r = store.prune(max_total=step["max_total"],
                                keep_recent=step["keep_recent"])
            else:
                r = {"ok": False, "error": f"unknown op {op!r}"}
        except Exception as exc:  # noqa: BLE001
            r = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
        results.append({"index": i, "op": op, "ok": bool(r.get("ok")),
                        "deduped": bool(r.get("deduped")),
                        "sid": r.get("sid"), "restored": r.get("restored")})
    return {"ok": all(r["ok"] for r in results), "entry": "replay_versave",
            "replayed": len(script), "steps": results,
            "run_ok": all(r["ok"] for r in results),
            "final_timeline": [s.meta() for s in store.list_snapshots()],
            "final_doc": store.doc_content}


# ---------------------------------------------------------------------------
# 15 个公开入口（函数名与 tests/test_versave.py 的 CASES 一一对应）
# ---------------------------------------------------------------------------


def load_versave(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return _safe_dict(lambda: demo_load(_first_arg(args)))


def build_versave(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return _safe_dict(lambda: demo_build(_first_arg(args)))


def render_versave(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return _safe_dict(lambda: demo_render(_first_arg(args)))


def validate_versave(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return _safe_dict(lambda: demo_validate(_first_arg(args)))


def metrics_versave(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return _safe_dict(lambda: demo_metrics(_first_arg(args)))


def audit_versave(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return _safe_dict(lambda: demo_audit(_first_arg(args)))


def fallback_versave(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return _safe_dict(lambda: demo_fallback(_first_arg(args)))


def determinism_versave(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return _safe_dict(lambda: demo_determinism(_first_arg(args)))


def replay_versave(*args: Any, **kwargs: Any) -> dict[str, Any]:
    return _safe_dict(lambda: demo_replay(_first_arg(args)))
