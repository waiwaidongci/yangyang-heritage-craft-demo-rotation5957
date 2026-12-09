# HTTP 接口

| 方法 | 路径 | 响应 |
| --- | --- | --- |
| GET | /health | 数据库就绪状态与 WAL 模式 |
| GET | /v1/actions | 可执行的业务动作名 |
| POST | /v1/actions/{action} | 执行 JSON 对象并返回 result 及 replayed |
| GET | /v1/audit?limit=25 | 最近已提交动作，limit 可取 1–100 |

POST 请求使用 application/json 和固定 Content-Length，最多 256 KiB。错误返回
`{"error":{"code":"…","message":"…"}}`。400 表示请求格式错误，404 表示路由或动作
不存在，409 表示状态冲突，422 表示业务参数非法，503 表示暂时不可用。

只有明确声明可重放的动作才使用 Idempotency-Key。业务读取始终重新读取状态或权限。
审计接口只返回动作、时间和输入摘要。

## 决定回执字段

`suggest-next-craft-stop` 的结果包含：

- `selected`：唯一首选；无候选可履约时为 `null`，`selection_reason` 说明原因。
- `results`：全序候选，按分数降序、键升序排列；每行带 `segment_rate`（同门类留存率）、
  `segment_labeled`/`total_labeled`（同门类与全部标签数）、`planned_start`/`planned_end`、
  `budget_reserve_seconds`/`stay_margin_seconds` 及可读 `reason`。
- `rejected`：被停留预算复核等硬约束退选的候选，含稳定代码 `rejected` 与英文 `reason`，
  代码取值见服务端 `REJECTION_REASONS`（如 `dwell_budget`、`capacity`、`source_unavailable`）。
- 相同 `receipt` 重试且线上输入未变时返回原结果并标记 `reused=true`，不写入第二条曝光；
  输入已变则以 409 `receipt_invalidated` 拒绝。历史回执随时可经
  `read-decision-receipt` 原样回读，切版回滚后仍可还原。

`sample-outcomes` 的 `limit` 取值 1–500，默认 25；200 笔分层对照在两秒内返回，
分页游标为响应中的 `next`（下一页传入 `after`）。
