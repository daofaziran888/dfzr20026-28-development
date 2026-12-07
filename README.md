# 电梯安全监察调度服务

接收电梯档案、维保计划与故障处置请求，分配可过期的安全监察租约并核对回执。

运行 `make setup` 安装依赖，`make run` 启动服务。OpenAPI 规范位于 `/openapi.json`，交互式接口文档位于 `/docs`。运行 `make test` 检查服务契约。

```sh
curl http://127.0.0.1:8000/api/health
curl -X POST http://127.0.0.1:8000/api/dispatch/jobs -H 'Content-Type: application/json' -d '{"reference":"RADIO-017","message":"发送排期"}'
curl -X POST http://127.0.0.1:8000/api/dispatch/claim -H 'Content-Type: application/json' -d '{"worker":"node-01"}'
curl http://127.0.0.1:8000/api/dispatch/jobs
```

用领取响应中的 `id` 与 `token` 向 `POST /api/dispatch/jobs/{id}/ack` 发送完成回执。租约有效期为 60 秒。重复投递相同编号及内容会返回原记录，编号冲突或租约失效返回 HTTP 409。数据保存在 `backend/runtime/`。`POST /api/intake/{模块}` 按各模块的字段契约登记资料。

## 按计划受理协调（承办落实与开工资格）

当维保计划找不到有效承办单位时，值班员可沿原计划发起协调：站点递交覆盖该计划的资质与可值班时段，协调工单与监察派单（`tasks` 表中 `task_type=监察任务`、`task_ref=计划编号`）关联，监察员领取工单并授予开工许可。同一套办理挂载在四个等价前缀：`/api/plan-coordination`（主）、`/api/coordination`、`/api/business/plan-coordination`、`/api/business/coordination`。协调域数据持久化在 `backend/runtime/coordination.sqlite3`（可用 `COORDINATION_DB` 覆盖），重启后状态可恢复。

重开某个计划（如 `P`）用 `GET /api/plan-coordination/P`，响应的 `milestones` 分别给出三件可区分的事实：`materials_received`（收到材料）、`contractor_proposed`（拟定承办）、`work_start_granted`（已授予开工），另有 `work_started`（已实际开工）；`phase` 为当前可行动阶段，`grant_history` 保留全部获准开工记录，`inspector_pending` 列出监察员剩余工作，`counts.valid_permits` 与 `invariant.one_valid_work_start_qualification` 保证每计划至多一个有效开工资格（数据库部分唯一索引兜底）。

主要办理接口（请求体同时接受 snake_case 与中文键名）：

| 步骤 | 接口 | 说明 |
| --- | --- | --- |
| 按计划受理 | `POST /api/plan-coordination/open`（或 `POST /api/plan-coordination`、`POST /{plan_ref}/open`） | 创建协调工单并关联监察派单；重复受理幂等 |
| 站点递交材料 | `POST /api/plan-coordination/{P}/materials` | 资质 `qualifications[].covers` 需覆盖 `P`（或其电梯编号），并提供 `duty_slots`；返回 `evidence.complete/missing`；`submission_id` 与相同内容重试幂等，同编号不同内容返回 409 |
| 监察员领取工单 | `POST /api/plan-coordination/{P}/order/claim`（别名 `/{P}/claim`） | 同步领取关联监察派单租约；他人已领取返回 409，同一监察员重试幂等 |
| 拟定承办 | `POST /api/plan-coordination/{P}/proposals` | 仅接受证据齐全的站点；已实际开工后直接拟定返回 409 |
| 落实承办 | `POST /api/plan-coordination/{P}/proposals/{id}/confirm` 或一步式 `POST /api/plan-coordination/{P}/assign` | 证据齐全且原许可未生效（无有效开工资格/旧许可已撤销、替代或随撤回失效）时，值班员沿原计划落实责任人并回写维保计划 |
| 授予开工许可 | `POST /api/plan-coordination/{P}/permits`（别名 `/{P}/grant`） | 监察员向站点授予唯一有效资格；`start:true`（或 `state:"已开工"`）表示已实际开工；未开工的改授会替代旧资格，已开工后改授返回 409 |
| 确认实际开工 | `POST /api/plan-coordination/{P}/permits/{id}/start`（或 `POST /{P}/start`） | 许可进入「已开工」锁定状态 |
| 当前承办交接 | `POST /api/plan-coordination/{P}/handover` | 只有当前开工承办（`from_station_id` 与当前资格一致，否则 403）可发起；接收站点须有覆盖 P 的齐全材料；旧资格终止、新承办持有唯一有效资格；`handover_id` 重试幂等 |
| 计划撤回 | `POST /api/plan-coordination/{P}/withdraw` | 必须带 `reason`（撤回原因）；未开工许可随撤回失效，重复撤回幂等；同时回写通用维保计划的「撤回记录」与 `撤回原因` |
| 补送旧协调结论 | `POST /api/plan-coordination/{P}/conclusions`（别名 `/{P}/conclusion`） | `conclusion_id` 幂等；形成于撤回前、送达于撤回后的结论标记 `late_supplement:true`；同一提交重试不产生重复结论 |
| 同一提交重试核对 | `POST /api/plan-coordination/{P}/submissions/{key}/retry` | 重新核验证据并返回最新快照 |
| 核对视图 | `GET /api/plan-coordination/{P}/reconciliation` | 汇总撤回原因、`ever_granted`（谁曾获准开工）、当前唯一资格与 `inspector_pending`（监察员还有什么工作） |
| 监察员工作台 | `GET /api/plan-coordination/inspector-work?inspector=陈刚` | 跨计划列出该监察员已领取工单的待办 |
| 办结工单 | `POST /api/plan-coordination/{P}/order/complete` | 协调工单办结并同步监察派单完成，`inspector_pending` 清空 |

规则要点：**证据齐全且原许可未生效**时值班员可继续落实承办；**已实际开工**后新来的资质不能直接换人，只能由当前承办走交接；任何时刻每个计划只保留一个有效开工资格；其它已具备有效承办的计划与通用资源/派发链路照常办理（`tests/test_plan_coordination.py` 以 15 个场景用例固化上述契约，`make test` 共 37 个用例全部通过）。

```sh
curl -X POST http://127.0.0.1:8000/api/plan-coordination/open \
  -H 'Content-Type: application/json' -d '{"plan_ref":"P","elevator_code":"TJ-20230001"}'
curl -X POST http://127.0.0.1:8000/api/plan-coordination/P/materials -H 'Content-Type: application/json' -d '{
  "station_id":"SITE-A","station":"现场甲站点",
  "qualifications":[{"name":"维保资质","covers":["P","TJ-20230001"],"valid_until":"2027-01-01"}],
  "duty_slots":["2026-12-08 08:00-12:00"]}'
curl http://127.0.0.1:8000/api/plan-coordination/P
curl http://127.0.0.1:8000/api/plan-coordination/P/reconciliation
```
