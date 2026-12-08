# 交付说明（DELIVERY）

任务（本轮增量）：复核员发现**旧改报判错**后，可凭**原报告号**发起**复议**；
已通过和已退回的改报都能复议；提交复议决定时必须带**本轮编号**，旧轮决定即使
迟到也不能结案；历次决定可查；复议期间照常受理同小时的新改报；读数查询与核算
从初报、补报、普通待复核改报和已通过的改报中，**按最初报送顺序取最新一笔**，
退回改报时也按这条规则取数；复议状态和生效读数一同提交，失败时继续按原状态
供数；沿用可启动的 Docker Compose；附 API 请求演示“旧改报复议通过后退回新改报”。

本文记录本轮已实现功能、交付前核对与**本会话真实试跑结果**、改动清单与未完成项。
完整口径与 API 见 [`README.md`](README.md)（已更新到复议版），可重现证据见
[`docs/reconsideration-output/`](docs/reconsideration-output/) 与
[`docs/reproduce-output/`](docs/reproduce-output/)。

> 基线（补报/更正/普通复核/截断/基准/核算/Docker）交付内容与 19 个基线测试、
> 38 项补报走查断言在本轮**全部保留且回归通过**，下文第 4 节列回归证据。

---

## 1. 本轮已实现功能（逐条对照需求）

| # | 需求要点 | 实现 | 验证 |
| --- | --- | --- | --- |
| 1 | 凭原报告号发起复议 | `POST /api/v1/reconsiderations`，body `{report_id, initiated_by?, reason?}`；另有路径式 `POST /api/v1/reports/{report_id}/reconsiderations`。服务 `service.initiate_reconsideration` 校验报告存在（404）、必须是 `correction`（初报/补报 409）、状态必须是 `approved/rejected`（pending 引导走普通复核，409） | 走查 06；pytest `test_reconsideration_accepts_...`；别名活探针 |
| 2 | 已通过、已退回的改报都能复议 | 发起条件即 `review_state IN ('approved','rejected')`，并把原结论快照到 `cases.origin_state`；演示主线用“被错退”的旧改报，pytest 另覆盖“原已通过被复议驳回”的反向翻案 | 走查 06（origin_state=rejected）；`test_recon_reject_flips_wrongly_approved_old_correction_back`（38→43） |
| 3 | 提交决定须带本轮编号 | `POST /reconsiderations/{case_id}/decisions`（同义 `/decide`、快捷 `/approve`、`/reject`）请求体 `round_no` 必填（Pydantic 422）；另接受 `round_number/round/current_round` 与 `outcome/result`、`approved/rejected` 别名 | 走查 11 缺编号 → **422**（`.status=422`，统一信封）；别名测试与活探针 |
| 4 | 旧轮决定迟到不能结案 | 案件 `current_round` + `reconsideration_rounds(round_no,status)`；开新一轮时未决旧轮置 `superseded`。决定事务内 fencing：`round_no != current_round` 或该轮非 `open` → 409 `details.reason="stale_round"`，**不写决定、不改案件/报告/读数**。走查中第 1 轮决定在第 2 轮开启后送达 → 实测 409，案件仍 open | 走查 10（`.status=409`，响应含 submitted=1/current=2/round_status=superseded）；pytest `test_recon_round_fencing_at_service_level`、全链用例 ⑤ |
| 5 | 历次决定可查 | 新增只追加表 `reconsideration_decisions`（含轮号、结论、决定人、备注、决定瞬间生效读数 `applied_effective_report_id/applied_kwh`）；`GET /reconsiderations/{case_id}` 返回案件+全部 rounds+decisions；`GET /reports/{report_id}/reconsiderations` 按原报告号聚合；`GET /reconsiderations?report_id/site_id/status/hour` 过滤 | 走查 13/17/18/19；88 项断言中 [8] 组 |
| 6 | 复议期间照常受理同小时新改报 | 复议是独立案件/轮次记录，不占用小时的“一笔普通待复核”锁；开放复议期间 `POST /corrections` 同小时新改报 R_NEW=65 实测 201 并立即按规则临时生效（净 48） | 走查 07/08；全链测试 ③；既有“同小时仅一笔 pending”限制对普通复核链保持不变（19 个基线测试未改断） |
| 7 | 取数统一规则：初报/补报/普通待复核/已通过改报中按最初报送顺序取最新一笔 | 唯一规则函数 `service.select_effective_report_row`：合格集合 `initial/supplement` 或 `correction+pending/approved`；`ORDER BY submitted_at ASC, rowid ASC` 取末笔（`rowid` 保同毫秒确定性）；`recompute_effective_reading` 在所有写事务内把结果维护进 `hourly_readings`（指针变 version+1）。核算与 `GET /readings` 读同一快照表，口径一致；核算明细新增 `selection_candidates/selection_selected_report_id/selection_matches_materialized` 审计字段 | 走查 08/15 的候选链顺序 `[种子70, R_OLD60, R_NEW65]` 与选中标记；`test_selection_rule_picks_latest_eligible_in_submission_order` 完整状态链；88 项断言 [3][7][8] |
| 8 | 退回改报也按这条规则取数 | 普通 `review_report(reject)` 不再手工还原 `prev_report_id`，改为置 rejected 后调用同一 `recompute_effective_reading`；复议驳回/通过同样调用。走查中退回 R_NEW 后规则跳过 rejected 的 R_NEW，选中已复议通过的 R_OLD=60 | 走查 14/15（reading=60/source=R_OLD，净 53）；基线 `test_correction_workflow_reject_restores_original` 仍通过（单链结果不变） |
| 9 | 复议状态和生效读数一同提交；失败继续按原状态供数 | 决定在单个 `BEGIN IMMEDIATE` 事务内完成：写决定→轮次 decided→案件 decided→翻转原报告 `review_state/recon_state`→重算生效读数→revision+1；`transaction()` 异常即 ROLLBACK。新增 `test_recon_decision_failure_rolls_back_and_service_keeps_old_state`（monkeypatch 让重算抛错）：失败后案件 open、无决定、报告仍 rejected、读数仍 70；解除故障后同一轮号可成功结案 | pytest 26 passed；代码审查事务边界 |
| 10 | 沿用可启动的 Docker Compose | `docker-compose.yml`/`Dockerfile` 未改结构、未加依赖；新路由由同一 FastAPI app 自动注册；Compose YAML 解析校验通过；同 pinned 依赖在 Python 3.11 venv 真实 uvicorn 跑通 | 见第 3 节实测表；本环境无 docker 运行时（限制见第 5 节） |
| 11 | 附 API 请求演示“旧改报复议通过后退回新改报” | 新增 `scripts/reproduce_reconsideration.sh`（20 个 curl 请求，错误用例也保存响应与 HTTP 状态码）+ `scripts/verify_reconsideration.py`（88 项断言）+ `docs/reconsideration-output/`（20 份 JSON、20 份 `.status`、运行日志、`verify-recon.log`、`pytest-full.log`、`openapi.json`、`server-uvicorn.log`）；README 5.7 节含逐步请求与数字链；`make reproduce-recon` / `make verify-recon` | 本会话实跑退出码 0，**88/88 PASS** |
| 12 | 完工前核对实际改动并自测、说明功能/结果/未完成项 | 全量 `pytest`、`compileall`、两个走查、独立 verifier、旧库迁移自检、OpenAPI/健康检查、服务日志 5xx 扫描、文件清单核对；本文件与 README 同步更新 | 见第 3、4、5 节 |

---

## 2. 复议演示数字链（固定数据，可任意重放）

`load-demo` 重置 PARK-01 固定场景后，先补报 11:00=85（主线基准均值
`{10:100,11:120,12:90,13:80}`，补报后净削减 43）。随后在 **10:00 小时**
（种子初报 70）上：

```
R_OLD 旧改报 70→60，普通复核被退回（旧结论“判错”的铺垫）
   → h10=70，核算 削峰65/反弹22/净43
发起复议（原报告号 R_OLD）→ 案件 RC-… open，本轮编号 1（origin_state=rejected）
复议期间同小时新改报 R_NEW 70→65（pending，照常受理）
   → 规则选最新合格笔 R_NEW=65：削峰(100-65)+(120-85)=70，净 70-22=48
开第 2 轮 → current_round=2，第 1 轮 superseded
旧轮决定 round_no=1（approve）迟到 → HTTP 409 stale_round，不结案（仍净 48）
缺 round_no 的决定 → HTTP 422
本轮决定 round_no=2（approve）→ R_OLD 翻 approved；
   但更新的待复核 R_NEW=65 仍按顺序规则生效（决定事务的 applied 快照=R_NEW/65）
普通复核退回 R_NEW → R_NEW=rejected 退出集合；退回按同一规则取数
   → 选中已复议通过的 R_OLD=60
终态核算：削峰 (100-60)+(120-85)=75；反弹 (100-90)+(92-80)=22；净 = 75-22 = 53 kWh
```

证据文件关键值（本次真实运行，随机 ID 每次不同，数字与状态恒定）：
`docs/reconsideration-output/10-late-decision-round1.json`（409 信封）、
`11-decision-missing-round.json`（422 信封）、`12-decision-round2-approve.json`、
`14-reject-new-h10.json`、`15-accounting-final.json`（net=53、h10 源为 R_OLD）、
`17-recon-by-report.json`（两轮 `[(1,superseded),(2,decided)]`、一决定 `[(2,approve)]`）。

反向翻案由 pytest 覆盖：PARK-01 12 点旧改报 100→105 原已通过（反弹 27/净 38），
复议驳回后翻回 rejected、规则选回种子初报 100（反弹 22/净 43）。

---

## 3. 交付前核对与试跑（均为本会话真实执行）

环境：`/workspace`，Python 3.11.2（系统）；无 pip/ensurepip，已用 get-pip 在
`.venv` 引导 pip 并按 `requirements.txt` 安装同一组 pinned 依赖
（fastapi 0.115.6 / pydantic 2.10.4 / pytest 8.3.4 / httpx 0.28.1 等）。
本环境**没有 docker 命令、docker socket 或任何容器运行时**。

| 核对/试跑项 | 命令 | 实测结果 |
| --- | --- | --- |
| 全量自动化测试 | `.venv/bin/python -m pytest tests/ -q` | **26 passed**（基线 19 全保留 + 复议 7 新用例），日志 `docs/reproduce-output/pytest.log`、`docs/reconsideration-output/pytest-full.log` |
| 语法编译 | `python -m compileall app scripts tests`；`bash -n` 两个走查脚本 | `compile OK`；两个 shell 语法 OK；`verify_reconsideration.py` 可独立运行 |
| 服务启动（最终代码） | `DB_PATH=/workspace/data/accounting.db ENABLE_DEMO_ENDPOINTS=1 .venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000` | `Application startup complete`；`GET /health` 200，`demo_endpoints_enabled=true` |
| 复议走查 | `bash scripts/reproduce_reconsideration.sh` | 退出码 0；**断言 88 项通过、失败 0**；20 个响应 + 20 个 `.status` 落盘；日志 `reconsideration.run.log`、`verify-recon.log` |
| 基线回归走查 | `bash scripts/reproduce.sh` | 退出码 0；**断言 38 项通过、失败 0**；`docs/reproduce-output/` 00–17 证据刷新 |
| 错误路径留证 | 走查 10/11 的 `.status` 与响应体 | 旧轮迟到 **409** `stale_round`；缺本轮编号 **422** `request_validation_error` |
| 别名路由活探针 | curl 路径式 `POST /reports/{rid}/reconsiderations` + `POST .../decide`（`round/outcome/approved` 别名） | 201/200；结论 approve、报告 approved、读数 60 指向旧改报；`ALIAS LIVE PROBE PASSED` |
| OpenAPI | `GET /openapi.json`、`GET /docs` | **27 个路径模板 / 33 个操作**（基线 19/23，新增 8 模板/10 操作）；`/docs` 200；规格存 `docs/reconsideration-output/openapi.json` |
| 服务健康扫描 | 统计 uvicorn 日志 | 两个走查 + 探针共 46 个请求：32×200、12×201、1×409、1×422；`Traceback`/`500` 计数 **0**；日志 `docs/reconsideration-output/server-uvicorn.log` |
| 旧库迁移自检 | 构造旧 schema（无复议列/表）SQLite 库 → `init_db` + 迁移 + reconcile + 复议结案 | `migration OK`、`MIGRATION CHECK PASSED`（`/tmp/mig-check/migration_check.py`） |
| Compose 配置 | PyYAML 解析 `docker-compose.yml` | 合法；服务 `api`、镜像 `park-peak-accounting:1.0.0`、端口 8000、命名卷、urllib 健康检查均在；本轮未改该文件与 Dockerfile |
| 工作区核对 | `wc -l`、文件清单、`git status` | 改动均在 `/workspace` 内；`.venv/`、`data/`、`__pycache__/`、`.pytest_cache/`、`*.log` 由 `.gitignore` 排除（证据 `.log` 随工作区保留）；**未执行 git commit**（用户未要求） |

---

## 4. 实际改动清单（均在 `/workspace`，未提交 git）

**修改的既有文件**

- `app/db.py`：`reading_reports` 增加 7 个 `recon_*` 列（新库直接入 SCHEMA，
  旧库 `_migrate`  additive `ALTER TABLE`）；新增 `reconsideration_cases /
  reconsideration_rounds / reconsideration_decisions` 三表与索引；`init_db` 接迁移。
- `app/schemas.py`：新增 `ReconsiderationCreate / ReconsiderationStart /
  ReconsiderationRoundCreate / ReconsiderationDecisionCreate /
  ReconsiderationApproveAction / ReconsiderationRejectAction`；轮次/结论字段带
  `AliasChoices` 兼容别名。
- `app/service.py`（约 940 → 1469 行）：
  - 新增统一取数规则 `ELIGIBLE_REPORT_WHERE / list_reports_for_hour_ordered /
    select_effective_report_row / recompute_effective_reading /
    reconcile_all_effective_readings`；
  - `submit_reading / submit_readings_bulk / submit_correction / review_report`
    的生效值落库全部改走规则重算（退回不再机械还原 prev）；
  - 新增复议领域：`initiate_reconsideration / open_recon_round /
    submit_recon_decision / list_reconsideration_cases / get_reconsideration_case /
    list_reconsiderations_for_report` 与三个序列化器；
  - `compute_accounting` 逐小时明细增加报数候选链与规则选中标记。
- `app/main.py`（348 → 513 行）：注册 10 个新操作（8 个新路径模板），
  lifespan 启动时执行一次 `reconcile_all_effective_readings`。
- `app/demo.py`：`load_demo` 重置时按外键顺序清理复议三表（演示重置可重复）。
- `Makefile`：新增 `reproduce-recon`、`verify-recon` 目标，更新测试说明（26 项）。
- `README.md`：头部与对照表加入复议/取数规则；新增 2.8/2.9 节、5.7 走查、
  API 表 10 行、数据模型三表、第 8 节实测、第 9 节边界更新。
- `docs/reproduce-output/pytest.log`、`reproduce.run.log`：用最终代码与本轮
  回归走查的真实输出刷新（数字断言仍为 19 测试时代的 38 项）。

**新增文件**

- `tests/test_reconsideration.py`（524 行，7 个用例）。
- `scripts/reproduce_reconsideration.sh`（179 行，可执行）、
  `scripts/verify_reconsideration.py`（250 行，仅标准库）。
- `docs/reconsideration-output/`：20 份响应 JSON、20 份 HTTP `.status`、
  `reconsideration.run.log`、`verify-recon.log`、`pytest-full.log`、
  `openapi.json`、`server-uvicorn.log`（共 45 个文件）。
- 本地环境引导产物 `.venv/`（gitignore）、`data/accounting.db*`（gitignore，
  试跑库；Docker 使用独立命名卷，互不影响）。

**未改动**：`Dockerfile`、`docker-compose.yml`、`requirements.txt`、
`pyproject.toml`、`app/config.py`、`app/timeutil.py`、`app/errors.py`、
`tests/` 原有 4 个文件、`scripts/reproduce.sh`、`scripts/verify_reproduce.py`、
`scripts/jget.py`、`scripts/seed_demo.py`、`.gitignore`、`.dockerignore`。

---

## 5. 未完成项 / 限制 / 需业务确认的口径

1. **未在本机实际构建/运行 Docker 镜像**：该环境无 docker/podman/nerdctl 与
   `/var/run/docker.sock`。已完成的替代验证：Compose YAML 合法、Dockerfile 仅用
   官方 `python:3.11-slim` + 已在同版本 Python 3.11 真实安装成功的 pinned wheels、
   同一应用经 uvicorn 真实跑通 26 测试与 126 项走查断言。在具备 Docker 的环境
   `docker compose up -d --build` 应可直接启动；若构建网络无法访问 PyPI，需在
   Dockerfile 的 `pip install` 加内网镜像源。
2. **API 路径/字段命名按本项目既有 REST 约定设计**：复议主资源为
   `/api/v1/reconsiderations`，决定动作在 `.../decisions`（并提供 `/decide` 与
   `/approve`、`/reject` 别名、轮次/结论字段别名、路径式发起
   `/reports/{id}/reconsiderations`），以覆盖不同调用习惯；若验收方有固定路径
   规范，可按 `app/main.py` 中既有薄路由再挂别名，领域逻辑无需改动。
3. **复议结论语义**：`approve` = 支持旧改报并把其 `review_state` 翻为
   `approved`（重新进入取数合格集合）；`reject` = 不支持并翻为 `rejected`
   （退出集合）。原普通复核的 `reviewed_by/at/note` 原样保留，原结论另存于
   `cases.origin_state`，每次复议决定在只追加表中留痕。若业务要求“复议结论与
   原复核状态分离、取数只认某一状态位”，可把取数合格条件改为同时识别
   `recon_state`（目前采用翻转 `review_state` + `recon_state` 双记录，使任务
   给定的取数集合枚举无需特殊分支）。
4. **轮次模型为单案件串行**：开新一轮会把未决旧轮置 `superseded`，旧轮迟到
   决定一律 409；不支持同一案件两个并发 open 轮，也没有“复议决定之后再对同一
   案件无限开轮”的额外审批层级界面（接口层面已支持已决案件再开新一轮）。
5. 沿用既有边界：时间/工作日按 **UTC 日历**（任务明确 UTC 小时电量）；反弹为
   逐小时带符号累计（另输出钳零毛额）；无认证/授权/多租户/前端；基准回溯上限
   400 日历日。这些与本轮需求不冲突，详见 README 第 9 节。
6. 未执行 `git commit`（按约定仅在用户明确要求时提交）；当前 git 索引保留平台
   归档时的暂存删除状态，工作区文件即为完整交付。如需提交，我会在 `main` 上
   按规范附加 `Co-Authored-By: Claude Code <noreply@anthropic.com>`。

---

## 6. 一键复现（交付环境）

```bash
# 方式 A：Docker Compose（沿用，未改文件）
docker compose up -d --build
bash scripts/reproduce.sh                    # 基线：38 项断言
bash scripts/reproduce_reconsideration.sh     # 本轮复议：88 项断言

# 方式 B：本地（本会话实测路径）
python3 -m venv .venv                         # 若 ensurepip 不可用，先用 get-pip.py 引导
.venv/bin/python -m pip install -r requirements.txt
.venv/bin/python -m pytest tests/ -q          # 26 passed
DB_PATH=./data/accounting.db ENABLE_DEMO_ENDPOINTS=1 \
  .venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000 &
bash scripts/reproduce_reconsideration.sh      # 末尾：断言通过 88 项；失败 0 项
```

预期末尾：`复议走查断言通过 88 项；失败 0 项。 ✅ 复议轮次 fencing 与统一取数规则全部符合预期。`
