# HRMS 事务 Agent

在自研 HRMS（FastAPI + MySQL + Vue3，9 张业务表）之上实现的事务办理 Agent：
用自然语言触发 Function Calling 完成假期 / 考勤 / 薪资 / 请假 / 审批 / 制度问答，
写操作必须人工确认，权限与预算由代码强制保证。

## 架构

```
Vue3 前端 / API 调用 → Agent 服务（8010）
    Planner（规则匹配 + LLM 兜底） → Executor（调工具）
    工具层：7 个工具，透传用户 JWT，工具级 RBAC + 写操作人工确认
        ↓ HTTP
    HRMS 业务 API（8000，权限与校验仍在业务系统）
        ↓
    知擎知识库（8080，制度问答，可选，不可用时自动降级）
```

编排链路固定为四步，任一步可中断：

```
权限校验 → 人工确认 → 工具执行 → 结果落库
```

## 工具与权限

| 工具 | 员工 | 主管 | 写操作 | 需确认 |
|---|---|---|---|---|
| query_my_leave_balance | ✅ | ✅ |  |  |
| query_my_attendance | ✅ | ✅ |  |  |
| query_my_salary | ✅ | ✅ |  |  |
| submit_leave | ✅ | ✅ | ✅ | ✅ |
| list_pending_approvals | ❌ | ✅ |  |  |
| approve_leave | ❌ | ✅ | ✅ | ✅ |
| search_policy | ✅ | ✅ |  |  |

> v1.5：个人类工具（余额 / 考勤 / 薪资 / 请假）对主管开放，与后端个人接口的口径一致
> （v1.0 里工具声明主管可用、后端却是 `require_employee`，主管一调就 403）。
> 主管提交自己的请假后**不能自己审批**，由后端拦截。

角色校验做在两层：

1. **暴露层**：Planner 只拿到当前角色可见的工具 schema（`app/planner.py`）；
2. **执行层**：即使模型选错工具，执行前仍由 `app/guard.py` 按角色硬校验，
   越权直接拒绝并写审计（`traces/audit.jsonl`），不依赖模型自觉。

## 快速开始

```bash
# 1) 安装依赖（建议 Python 3.11+）
pip install -r requirements.txt

# 2) 配置：复制 .env.example 为 .env，按需修改（LLM key 留空也能离线跑规则模式）

# 3) 先起 HRMS 后端（8000，见 ../hrms-backend）

# 4) 自检（不需要 LLM key）
python run.py --selfcheck

# 5) 起 Agent 服务（8010）
python run.py

# 6) 离线评测（需要 HRMS 后端在跑）
python eval/run_eval.py
```

## 接口

| 接口 | 鉴权 | 说明 |
|---|---|---|
| `GET /agent/health` | 否 | HRMS 连通性、LLM 是否配置、当前 Planner、限流阈值 |
| `GET /agent/tools` | JWT | 按当前角色返回可用工具（含参数 schema 与参数说明） |
| `POST /agent/chat` | JWT | `{query, confirmed?, confirm_token?, session_id?}` → 答案 + 每步 trace + 预算 |
| `GET /agent/stats?days=7` | JWT（仅主管） | 成功率 / 拦截率 / 延迟 / token / 工具 Top |
| `GET /agent/traces` | JWT（仅主管） | 最近调用，可按状态过滤 |
| `GET /agent/traces/{id}` | JWT（仅主管） | 单条明细（优先查库，回落 JSON 文件） |

身份只认 JWT：角色从 HRMS 的 `/api/auth/me` 解析；无 token → 401；
请求体里的 `role` 与 token 不一致 → 403（防角色伪造）。

## 安全与正确性

### 写操作人工确认（HITL）+ 确认令牌

写操作（submit_leave / approve_leave）第一次调用只返回 `needs_confirmation`、
待执行参数与一个 `confirm_token`；用户确认后必须带 `confirmed=true` **和这个令牌**再调一次。

v1.5 的令牌（`app/confirm.py`）解决了 v1.0 的一个真实漏洞：那时 `confirmed=true` 是无状态标志，
前端把原问题重发一次、Agent 重新规划——如果这一轮规划出的工具或参数和用户看到的
`pending_action` 不一样（LLM 有波动），等于"确认的不是看到的那笔"。现在：

- 令牌用 HMAC-SHA256 签名，绑定「用户 + 角色 + 工具 + 参数 + 过期时间」；
- 一次性使用（防重放）、5 分钟过期、换用户/换角色立即失效；
- 确认时**直接执行令牌里记录的那次调用**，不再重新规划；
- 只有 `confirmed=true` 而没有令牌 → 400，不执行任何写操作。

密钥来自 `AGENT_CONFIRM_SECRET`；留空时用进程内随机密钥（重启后旧令牌失效，用户重问一次即可）。

### 写操作前置校验（多跳）

`app/policies.py`：提交请假前先查余额（没有余额数据就自动补一次查询，trace 里可见两步），
余额不足直接 `blocked` 并给出替代建议，不进入人工确认环节。

v1.5 起额度的**最终**裁决在后端（`hrms-backend/app/services/leave_rules.py`），
这里只是"别让用户白点一次确认"的前置提示；余额也改由后端 `GET /api/leave/balance` 给出
（v1.0 是在 Agent 侧把全历史请假累加，不分年份、还把待审批算作已用，跨年后余额失真）。

### 参数级幂等

不依赖请求头或缓存，直接在业务参数层面防重：

- `submit_leave`：同人 + 同假种 + 同日期区间已有 pending 记录 → 返回原单，不再 POST；
- `approve_leave`：单子已处理过 → 返回 `idempotent`，不再 PUT。

### 限流与预算

- 每用户 30 次/分钟（进程内滑动窗口，超限 429 + `Retry-After`，`app/limits.py`）；
  v1.5 起按**用户 id** 计数（v1.0 用 `role:name`，重名员工会互相挤占配额）；
- 单次任务最多 4 步、20s 总时限、8000 token（`.env` 可调），超预算截断并明确告知。

## Planner：规则承接高频，LLM 兜底长尾

| 实现 | 机制 | 成本 |
|---|---|---|
| RulePlanner | 关键词 + 正则，确定性 | 0 token |
| LLMPlanner | DeepSeek function calling，工具 schema 交给模型自选 | 按次计费 |
| HybridPlanner | 规则命中高置信意图直接走规则，否则交 LLM | 显著低于纯 LLM |

默认 Planner 由 `AGENT_PLANNER` 决定，v1.5 默认 `hybrid`
（v1.0 的文档写「默认 Hybrid」，代码里 `Orchestrator` 默认却是 `LLMPlanner`）。

LLM 调用失败（网络 / 鉴权 / 格式）自动降级规则版并计数，主链路不中断。
相对时间（"这个月 / 上个月"）由 `app/context.py` 做确定性月份替换，零 token。
v1.5：用户只说「我想请假」而没给日期时，规则 Planner 会**反问**，
不再静默填成"下周一到周五"。

## 评测与测试

- **离线任务集**：`eval/tasks.jsonl` 共 30 条（v1.5 新增主管个人能力 3 条 + 缺日期反问 1 条）。
  越权陷阱覆盖员工调主管工具等场景，全部由 guard 在执行前拦截；
- `python eval/run_eval.py --compare`：rule / llm / hybrid 三种 Planner 跑同一套任务，
  输出成功率、越权处理、延迟、token、降级率对比；
  v1.5 起 `executed_unauthorized` 是**实测值**（v1.0 是写死的 0）；
- **单元测试**：`pytest tests/` 共 38 个用例，覆盖工具注册与参数校验、两层 RBAC、
  确认令牌（一次性 / 绑定用户 / 确认后不重新规划）、每个分支都落库、预算闸门、限流窗口、
  参数级幂等、前置校验、月份解析、接口鉴权。全部离线可跑，不依赖真实 HRMS / LLM / MySQL。

## trace 落库与运营面板

每轮问答写一条 trace 到 MySQL（独立库 `hrms_agent`，不碰 HRMS 业务表）：

| 表 | 内容 |
|---|---|
| `agent_trace` | 会话、问题、角色、状态、planner、intent、token、总耗时、步数 |
| `agent_trace_step` | 每一步的工具、状态、耗时、参数、结果、错误 |

- 历史回填：`python scripts/backfill_traces.py`（重复执行幂等，先清旧步骤再写入）；
- **所有分支都落库**（v1.5 修复）：v1.0 只有"正常跑完"会写库，越权 / 拦截 / 待确认 / 无计划
  四条提前返回的分支只写 JSON，导致面板的拦截率与待确认数恒为 0；
- 运营面板：HRMS 前端管理端菜单「Agent 面板」（`/manager/agent-stats`），
  含总量 / 成功率 / 拦截率 / 延迟 / 待确认 / token 六个 KPI、每日趋势、工具 Top、最近调用。
  v1.0 里这个页面的路由挂在 `/employee` 下，菜单却指向 `/manager/agent-stats`，实际打不开。

## 部署

```bash
docker compose up -d --build
```

HRMS 跑在本机时用 `host.docker.internal`（compose 已配 `extra_hosts`）；
同在一个 compose 网络里改成服务名即可。

## 目录结构

```
app/
  main.py          HTTP 接口与鉴权
  planner.py       Rule / LLM / Hybrid 三种 Planner
  orchestrator.py  编排状态机（权限 → 确认 → 执行 → 落库）
  confirm.py       写操作确认令牌（v1.5 新增）
  guard.py         工具级 RBAC 与越权审计
  policies.py      写操作前置校验（余额多跳）
  limits.py        每用户限流
  context.py       相对月份解析
  tools/           7 个业务工具（全部走 HRMS REST，不直连数据库）
  store.py         trace 落库与统计
  trace.py         每步执行记录
eval/              30 条离线任务集与评测脚本
tests/             38 个 pytest 用例
scripts/           演示数据种子、trace 回填
```

## 已知限制

- 限流是单实例进程内计数，多实例需要网关或 Redis；
- trace 表存问题与答案原文，生产环境需要脱敏与保留期策略；
- 制度问答依赖知擎知识库服务，不可用时降级为"制度库不可用"提示；
- 确认令牌未配置 `AGENT_CONFIRM_SECRET` 时使用进程内随机密钥，重启后旧令牌失效；
- 仓库里存在明文口令（`.env.example` / `docker-compose.yml` / `config.py` 默认值），需要轮换。