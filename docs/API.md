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

## 赛后覆盖复盘动作

| 动作 | 用途 | 可重放 |
| --- | --- | --- |
| `submit-coverage-review` | 提交一场的覆盖复盘，返回覆盖人数、未覆盖区、各区容量并转入下场待补 | 是 |
| `read-coverage-review` | 按场次读取已提交的复盘结论 | 否 |
| `read-coverage-backlog` | 读取本场产生与带入本场的待补缺口 | 否 |
| `record-zone-transition` | 记录观赛人群转场，晚到记录只进下一场 | 是 |
| `query-zone-demand` | 键集分页读取一场的需求台账，附总人数与晚到条数 | 否 |

`submit-coverage-review` 的请求包含 `session`、`screen`（可加 `enabled`，停用设备会被
拒绝）、屏幕的 `small_capacity`/`large_capacity`、可选 `next_session`，以及 `zones`
列表；每个区给出 `zone`、`demand`、两种字号容量，远端轮椅区以 `wheelchair: true` 标记且
小字号容量必须为 0。复盘按场次唯一，同场重试不新增记录，改变输入返回 409
`review_conflict`。`query-zone-demand` 使用 `after`（上一页 `next` 游标）和 `limit`
（1–100，默认 50）分页。
