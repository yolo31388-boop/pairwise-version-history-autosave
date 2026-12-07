# pairwise-version-history-autosave

## 领域

应用开发

## 主题

自动保存与版本历史

## 说明

快照按变更去重、列表按时间聚合、手动按标记保留、分叉按冲突提示、
恢复按先备份、清理按策略保留。

## 目录

- `desktop/__init__.py`
- `desktop/versave.py`：版本历史引擎 + 15 个公开入口（6 个 `vsh_*` 修复入口
  + `load/build/render/validate/metrics/audit/fallback/determinism/replay`
  九个生命周期入口），全部仅用 Python 标准库
- `tests/test_versave.py`：题目自带 15 个契约冒烟用例（`fn(1) is not None`）
- `tests/test_versave_behavior.py`：46 个行为回归用例（六项修复不变量）
- `verify_behaviors.py`：不依赖 pytest 的独立行为自检（退出码 0/1）
- `conftest.py`：把仓库根目录加入 `sys.path`

## 运行

```bash
python -m pytest -q          # 61 passed（15 契约 + 46 行为）
python verify_behaviors.py   # ALL PASS，退出码 0
```

## 事故与修复对照

| 题目中的事故 | 修复原则 | 实现机制（`desktop/versave.py`） |
| --- | --- | --- |
| 每三分钟自动保存一次，版本历史堆出几十条几乎相同的记录 | 快照按变更去重 | 内容做 CRLF/行尾空白归一化后取 SHA-256 内容键；内容键已存在即判为无变更，不生成新快照，只累计 `duplicate_hits`；`demo` 30 轮保存只保留真正有变更的版本 |
| 想回到一小时前的版本，列表里找不到按时间聚合的入口 | 列表按时间聚合 | `group_by_time()` 按固定桶（默认 3600s）聚合为滚动行，每行给出首/末快照、条数、代表版本；传入时刻 `at` 直接定位到对应分组（`vsh_time_group` 的 `probe_entry`） |
| 手动保存后自动保存又生成一条，覆盖了手动那条的标记 | 手动按标记保留 | 手动保存生成 `marked=True` 快照；其后的自动保存若内容未变被去重合并且**保留标记**；同内容后到的手动保存只给既有快照**补上**标记，绝不摘除 |
| 两个窗口编辑同一文档，版本树分叉但没有提示 | 分叉按冲突提示 | 版本树记录 `parent_sid`/`base_seq`；`detect_fork()` 沿父链判断祖先关系，发现两条互不为祖先且共享共同祖先的分支时返回结构化 `VERSION_FORK` 冲突提示（共同祖先、各分支头、合并/取舍/另存选项） |
| 恢复旧版本后，新版本的修改没有备份 | 恢复按先备份 | `restore()` 默认先把当前文档（含尚未入库的修改）落成 `source="backup"` 的 **受标记** 快照，再原子切换；报告给出 `backup_sid` 与备份内容哈希 |
| 版本历史无限增长 | 清理按策略保留 | `prune()` 组合 `marked`（标记永不清理）、`bucket`（每时间桶保留代表）、`recent`（保留最近 N 条）、`max_total`（总量上限）；只淘汰保护集之外的旧版本 |

所有 15 个公开入口在 `fn(1)` 时运行确定性演示并返回 `{"ok": True, ...}`
报告字典；传入 dict 规格时驱动同一套引擎；入口边界统一捕获异常并结构化为
`{"ok": False, "error": ...}`，契约调用永不抛异常。所有时间由调用方注入
（固定逻辑时钟），不读取系统墙钟，结果可复现。

## 初始状态

初始提交 `2a56de5 初始失败环境` 中 15 个入口全部抛出 `NotImplementedError`，
15 个契约用例全部失败；实现后 `python -m pytest -q` 为 61 passed，
`python verify_behaviors.py` 输出 `ALL PASS`。
