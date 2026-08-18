# U5 后续性能审查项

## 范围

U5 的 Scheduler、Coordinator 和 SQLite Store 已完成正确性与安全门禁。本记录保留不阻塞交付的性能优化项，避免把状态机验证和查询重构混在同一变更中。

## P2/P3

- `SQLiteControlPlaneStore.query()` 目前只对已知投影列下推过滤，仍会对部分实体做完整反序列化。后续可增加按 `run_id`、`status`、`work_item_id` 的批量查询接口和覆盖索引。
- `Scheduler.claim_ready()` 会在事务中逐个读取依赖 WorkItem。后续可增加批量读取并构建内存状态表，保持同一 CAS 事务边界。
- `Scheduler.expire_leases()` 当前逐 Lease 使用短嵌套事务完成状态转换。后续可将同一 Run 的过期 Lease 批量处理，同时保持每个快照和 Event 的 fencing/CAS 语义。
- Git Inspector 和 Artifact Store 仍有可进一步合并的重复探测/TOCTOU 检查；修改前需保留路径逃逸、不可变 Artifact 和错误分类测试。

这些项不会改变 U5 的持久状态契约，适合在性能基准和批量 API 设计明确后单独处理。
