# U8 控制面恢复与 CAS 不变量

## Symptoms

- 使用旧 revision 的快照仍可能覆盖 SQLite 投影，破坏 CAS 语义。
- daemon 重启后，旧 generation 遗留的 active Lease/Running Attempt 可能永久卡住 Run。
- 状态成功写入后，进程若在审计 Event 写入前退出，会留下不可解释的状态。
- 通过 HTTP stop 只停止监听而不释放锁、数据库和 endpoint，会阻止下一次启动。

## What Didn't Work

- 仅检查 `expected_revision` 与数据库当前 revision，不能阻止调用方提交 revision 不变或跳跃的快照。
- 只提供显式 `Coordinator.recover_run()`，不能覆盖 daemon 启动这一真实恢复入口。
- 把 provider interrupt 放在 SQLite transaction 中，会让外部进程阻塞数据库写锁。

## Solution

- `SQLiteControlPlaneStore._update_snapshot()` 强制新 revision 等于 `expected_revision + 1`。
- daemon 激活新 fencing token 后扫描全部非终态 Run，强制回收旧 generation 的 Lease，并将无 Lease 的 Running Attempt 标记为超时/可重试。
- 多阶段 WorkItem 成功转换与 `work_item.succeeded` Event 在一个 Store transaction 中提交。
- daemon HTTP stop 通过 owner callback 触发完整 `Daemon.stop()`，清理 provider、server、SQLite、endpoint 与进程锁。
- 查询命令不使用持久幂等缓存；写命令继续使用 command id。

## Why This Works

状态 revision、fencing token 和 Event 现在共享同一短事务边界。恢复只信任新 daemon generation，旧 Lease 不能继续产生副作用；外部 provider 调用在事务外完成，避免把不可控进程时延带入 SQLite 锁。

## Prevention

- 为每个可变 snapshot 保持严格的 `revision = expected + 1` 断言。
- 新增恢复入口时必须覆盖“持久 Lease -> 关闭 -> 重启 -> 自动回收”的真实 SQLite 测试。
- 所有 daemon stop 路径都必须验证 endpoint 消失、锁可重新获取、provider handle 已关闭。
- 查询与命令分离：查询不可借用写命令的幂等重放缓存。

## Verification

`PYTHONPATH=src python3 -m unittest discover -s tests -v`（252 tests passed，2 skipped；真实 Codex smoke 需显式 opt-in；本轮显式 smoke 另有 2 tests passed）。
