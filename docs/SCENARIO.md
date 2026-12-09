# 轮椅竞速场地的看板读数和播放配置的操作演示

在工程根目录对新库运行 `python3 -m service --db state/demo.sqlite3 demo`。输出逐步列出结构化响应。使用 `python3 -m service actions` 获取其余操作，`choose-announcement-output` 是一个可单独调用的业务入口。按下表准备前置状态后，再执行该动作。

| 步骤 | 动作 | 核对字段或状态 |
| --- | --- | --- |
| 1 | `stage-scoreboard-program` | `edition`、`accepted` |
| 2 | `activate-scoreboard-program` | `edition`、`epoch` |
| 3 | `bind-display-controller` | `generation` |
| 4 | `ingest-scoreboard-frame` | `recorded` |
| 5 | `bind-display-controller` | `generation` |
| 6 | `ingest-scoreboard-frame` | `recorded` |
| 7 | `choose-announcement-output` | `selected`、`epoch` |
| 8 | `record-announcement-result` | `recorded`、`item` |
| 9 | `read-feedback-summary` | 业务成功 |
| 10 | `ingest-scoreboard-frame` | `recorded` |
| 11 | `choose-announcement-output` | `selected` |
| 12 | `bind-display-controller` | HTTP 409 |
| 13 | `read-decision-receipt` | 业务成功 |
| 14 | `sample-outcomes` | 业务成功 |

## 赛后覆盖复盘

| 步骤 | 动作 | 核对字段或状态 |
| --- | --- | --- |
| C1 | `record-zone-transition`（复盘前） | `recorded_session` 为当前场、`late=false` |
| C2 | `submit-coverage-review` | `selected_font`、`covered_people`、`uncovered_zones` |
| C3 | 重复 `submit-coverage-review`（相同输入） | `replayed=true`，复盘仍只有一条 |
| C4 | `record-zone-transition`（复盘后晚到，带 `next_session`） | `late=true`，只进下一场 |
| C5 | `query-zone-demand` | 晚到记录只出现在下一场，`total_people` 正确 |
| C6 | `read-coverage-backlog` | 下场的 `carried` 含被放弃字号的分区缺口 |

覆盖人数同时受分区容量和屏幕容量限制，合计不会超过选定字号的屏幕容量；停用设备
（`enabled=false`）返回 409 且不写入任何复盘数据。
