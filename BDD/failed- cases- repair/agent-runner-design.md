# Agent Runner 服务设计 · 共仓库复用 + Python Agent 跨语言集成

> 场景：已有一个独立的 TypeScript **test case runner** app。需要新增 **agent runner**，与它使用同一仓库、重用执行逻辑，但不影响前者的独立性；agent 主体是 Python（FastAPI + LangGraph），agent runner 是 TypeScript。目标是在 **Python 侧不添加任何对 TypeScript 程序的调用**（不 spawn node/tsx、不 import TS、不共享进程）的前提下，让 `run_test` 工具的调用保持简单，并妥善处理状态、超时、并发。
>
> 相关：`docs/testcase-auto-repair-agent-design.md`（`RunVerdict` 契约、Case Loop / Reflection）、`docs/main-agent-design.md`（ToolRegistry、Task 状态机）、`docs/fail-case-repair-design.md`（证据包与采集 hook）、架构图 `diagrams/agent-runner-integration.svg`。

---

## 0. 结论与关键决策

### 0.1 一句话结论

**仓库内抽一个纯执行库 `@repo/runner-core`，两个 app 各自依赖它、彼此零依赖；agent-runner 作为独立进程暴露 REST 异步 Job API；Python 侧只新增一个 typed HTTP 客户端 + 一个 `run_test` 工具，LangGraph 子图与 `RunVerdict` 契约零改动。**

```
Python agent                    HTTP（唯一边界）              TypeScript 同仓库
┌───────────────────────┐                                ┌──────────────────────────┐
│ LangGraph 子图         │   POST /v1/runs  → 202        │ agent-runner (独立 app)  │
│  run_test(...)         │ ───────────────────────────▶ │  控制器 / 服务 / 执行适配 │
│   ↓                   │   GET /v1/runs/{id} → verdict │      ↓ import            │
│ RunnerClient（薄）     │ ◀─────────────────────────── │ @repo/runner-core（纯库）│
│ httpx + Pydantic       │                              │      ↑ import            │
└───────────────────────┘                                │ testcase-runner (原 app) │
                                                         │  CLI/入口/发布 完全不变   │
                                                         └──────────────────────────┘
```

### 0.2 六项选型

| 项 | 结论 | 来源 / 默认值 |
|---|---|---|
| 技术栈 | TS：`pnpm` workspaces + Fastify + zod；Python：FastAPI + LangGraph + httpx + Pydantic v2 | TS 侧沿用现有 runner 的语言；Python 侧沿用既有 agent |
| 服务形态 | **独立微服务**：agent-runner 是单独进程 / 单独镜像 / 单独端口，不是原 app 的一个路由 | 需求"不影响独立性"推导 |
| 数据库 | Redis（Job 状态、幂等键、队列计数、live session 句柄）；证据包存对象存储或 Postgres，Job 只存引用 | 默认；若已有 Postgres/TaskStore 可复用，见 §10 待确认 |
| 接口方式 | **REST + 异步 Job（202 Accepted + 轮询）**；可选 SSE 增强，默认不开 | §2.1 决策 |
| 实时能力 | 默认轮询（1s → 指数退避到 5s + 抖动）；`GET /v1/runs/{id}/events` SSE 为可选 | 轮询最简单，符合"Python 调用简单" |
| 认证 | 服务间 `Authorization: Bearer <service token>`（env 注入）；生产可叠加 mTLS | 无浏览器参与，不启用 CORS |

### 0.3 五条架构决策（每条一句理由）

1. **项目结构按包组织、依赖单向**：`core ← app`，core 不依赖任何 app，app 之间零依赖 —— 这是"不影响 test case runner 独立性"唯一可靠的结构性保障。
2. **API 客户端方案：Python 侧手写薄 typed 客户端，不生成 SDK**：只有一个工具、一组端点，生成器引入的构建链比它解决的问题更重；契约用 JSON Schema + 契约测试对齐。
3. **通信是 HTTP 异步 Job，不是同步等待**：Playwright 执行数十秒到数分钟，同步长连接会被网关/LB 超时切断，且循环需要可查询、可取消、可重放的状态。
4. **异步复杂度全部封装在 `RunnerClient`**：对外 `run_test` 仍然是"一次调用 → 一个 `RunVerdict`"，LangGraph 子图感知不到 Job / 轮询 / 重试 —— 这是"Python 调用简单"的落点。
5. **错误用类型化错误体系 + 全局处理器**，客户端只看到 `{error:{code,message,retryable,run_id}}`；"用例跑挂了"是业务结果（`passed=False`），"runner 挂了"才是 `is_invalid=True`，两者严格区分。

### 0.4 Python 侧到底要写什么（复杂度边界）

| 需要写 | 不需要写 |
|---|---|
| `tools/runner_client.py`：httpx 客户端，submit → poll → 结果映射 → 超时/重试/取消 | 任何 `subprocess` / `child_process` / `tsx` / `node` 调用 |
| `tools/run_test.py`：一个 `@tool` 注册，函数体约 5 行 | TypeScript 类型 / npm 脚本 / 构建链 |
| `RunTestArgs` / `RunVerdict` Pydantic 模型（复用既有契约） | 轮询循环暴露给子图或 LLM |
| 配置项 `RUNNER_BASE_URL` / `RUNNER_SERVICE_TOKEN` / 超时阈值 | 浏览器 / Playwright / 执行环境管理 |

`run_test` 在子图里的调用点保持原样，一行都不改：

```python
r = await runner_tool.ainvoke({"case_id": s["case_id"], "mode": "verify",
                               "evidence_id": s["verdict_before"].evidence_id})
```

---

## 1. 仓库组织：抽 core，不改原 app 的独立性

### 1.1 目标结构

```
testcase-runner/                       # 同一仓库，改为 pnpm workspace
├── package.json                       # private:true, workspaces via pnpm-workspace.yaml
├── pnpm-workspace.yaml                 # packages: ["packages/*", "contracts"]
├── tsconfig.base.json                  # project references + 路径别名
├── contracts/                         # 跨语言契约单一真源（§2.2）
│   ├── run-verdict.schema.json
│   ├── run-request.schema.json
│   └── openapi.yaml                    # 由 TS 侧 zod 生成后落盘，供 Python 契约测试用
├── packages/
│   ├── core/                          # @repo/runner-core —— 纯执行库，无边界假设
│   │   └── src/
│   │       ├── execute.ts             # executeCase()：从原 app 抽出的执行引擎
│   │       ├── evidence.ts            # onStepFailed hook / EvidencePackage 采集
│   │       ├── hooks.ts               # 执行期回调与 AbortSignal 传导
│   │       ├── types.ts               # ExecuteInput / ExecuteResult / RunVerdict
│   │       └── index.ts               # 只导出类型与纯函数
│   ├── testcase-runner/               # 原独立 app（改造最小）
│   │   ├── src/cli.ts / server.ts     # 原入口、命令、参数、产物、版本号不变
│   │   ├── package.json               # 独立 build/start/发布脚本
│   │   └── Dockerfile                 # 原镜像不变
│   └── agent-runner/                  # 新增独立 app
│       ├── src/
│       │   ├── server.ts              # Fastify 控制器层（路由 + 输入校验）
│       │   ├── config.ts              # 环境变量集中校验，启动即失败
│       │   ├── errors.ts              # 类型化错误 + 全局错误处理器
│       │   ├── services/run-service.ts# Job 状态机 / 自主决策编排 / 并发信号量
│       │   ├── repositories/          # JobStore(Redis) / EvidenceStore / core 适配
│       │   └── contracts/             # zod schema（生成 contracts/openapi.yaml）
│       ├── package.json               # 独立 build/start/镜像，依赖 core 与 fastify/zod/pino/ioredis
│       ├── Dockerfile
│       └── .env.example               # 仅占位值
└── .github/workflows/ci.yml           # core 变更 → 双消费者契约测试 + 构建
```

关键：**`packages/agent-runner` 的 `package.json` 里没有 `@repo/testcase-runner`**，只允许 `@repo/runner-core`。

### 1.2 core 的边界规则（用工具强制，不靠自觉）

`@repo/runner-core` 必须满足：

| 规则 | 强制手段 |
|---|---|
| 不依赖 HTTP 框架、CLI 框架、Redis、文件系统配置 | `package.json` 的 `dependencies` 只允许 Playwright 与工具库；ESLint `no-restricted-imports` 禁止 `fastify`/`express`/`ioredis`/`commander` |
| 不读 `process.env`、不持有进程级单例、无全局可变状态 | ESLint `no-restricted-properties` 禁止 `process.env`；core 单测在纯净环境跑 |
| 不假设调用方是谁：只接受显式入参 + hooks + `AbortSignal` | 接口签名见 §1.2 代码；core 不 import 任何 app |
| 执行逻辑与"结果如何交付"解耦 | core 返回结构化 `ExecuteResult`；日志、状态、Job 全在 app 层 |

```ts
// packages/core/src/index.ts —— 唯一的对外形状
export interface ExecuteInput {
  caseId: string;
  mode: 'baseline' | 'verify';
  dslVersion?: string;
  liveSessionId?: string;       // verify 可复用 baseline 的 live session
  evidenceId?: string;          // 复用不可变证据包
  options?: { timeoutMs?: number; viewport?: { width: number; height: number } };
}

export interface ExecuteHooks {
  onStepFailed(ctx: FailureContext): Promise<void> | void;  // 失败瞬间，page 仍存活
  onProgress?(p: { stepId: string; done: number; total: number }): void;
}

export interface ExecuteResult {
  verdict: RunVerdict;          // 与 Python 侧 Pydantic 模型字段一一对应
  liveSessionId?: string;
}

// 纯执行入口：无副作用外溢，取消由 signal 传导
export async function executeCase(
  input: ExecuteInput, hooks: ExecuteHooks, signal: AbortSignal,
): Promise<ExecuteResult>;
```

`AbortSignal` 是"超时/取消"能真正落到 Playwright 层的关键，core 必须在每个 `page.*` 调用与 `waitFor*` 上传递它（或用它 abort context），否则 TS 侧超时只是"不再等结果"，浏览器仍泄漏。

### 1.3 独立性保障清单（"不影响"的具体含义）

| 维度 | 保障 |
|---|---|
| 入口与命令 | 原 app 的 `cli.ts` / `server.ts`、CLI 参数、配置文件、输出产物、版本号、启动命令**不变** |
| 改动面 | 仅把"执行函数体"替换为 `import { executeCase } from '@repo/runner-core'`，外层包装（参数解析、日志、退出码）留在原 app |
| 运行时 | agent-runner 不 import 原 app 的任何模块、配置、插件或启动脚本；两个进程互不感知 |
| 部署 | 两个独立 Dockerfile / 镜像 / 端口 / 健康检查；core 是构建期依赖，不单独部署 |
| 资源 | agent-runner 自己的浏览器进程池、并发上限、Redis key 前缀（`runner:agent:`），不与原 app 争用 |
| 发布 | core 独立语义化版本；原 app 锁 core 版本，agent-runner 可独立升级；core 破坏性变更走 major + 双消费者 CI |
| 回归 | core 任何变更触发 `packages/testcase-runner` 与 `packages/agent-runner` 的构建 + 契约测试（golden JSON 比对） |

> 更保守的替代：若连"抽 core"都不希望动原 app，可把 core 作为 git subtree / 私有 npm 包发布后再让 agent-runner 依赖，但那样"同一仓库、重用执行逻辑"就退化为"复制 + 同步"，不推荐。

### 1.4 抽取步骤（每步可验收）

1. 在 `packages/core` 新建纯库，把原 app 的执行函数体**原样搬入** `executeCase`，补上 `hooks` 与 `signal` 两个参数（默认值保持行为一致）—— 验收：原 app golden 用例执行结果字节级一致。
2. 原 app 改为 import core，删除重复实现 —— 验收：原 CLI 命令输出退出码不变。
3. 给 core 加 `onStepFailed` / `onProgress` hook 与 `AbortSignal` 传导 —— 验收：abort 后浏览器 context 被关闭，无残留进程。
4. 建 `agent-runner` 包，只依赖 core —— 验收：`pnpm -F @repo/agent-runner build` 不拉取 `@repo/testcase-runner`。
5. CI 加 boundary lint 与双消费者契约测试 —— 验收：在 core 里 `import 'fastify'` 直接让流水线失败。

---

## 2. 跨语言接口：TS 暴露 API，Python 只做 HTTP 客户端

### 2.1 为什么是「TS 暴露 REST + 异步 Job」而不是别的

| 候选 | 判断 |
|---|---|
| Python 里 spawn `node`/`tsx`/`npx` | ❌ 直接违反需求；还要管二进制路径、版本、参数转义、进程回收 |
| 同步 `POST` 跑完再返回 verdict | ❌ 执行数十秒~数分钟，网关/LB/httpx 任一环超时即失败；无法查询状态、无法取消、无法重放 |
| gRPC / 双向流 | △ 类型契约好，但要给 Python 侧引入 grpc 工具链与 proto 生成，收益低于成本（仅一个工具） |
| 消息队列（Python 投递、TS 消费） | △ 解耦更强，但 Python 侧要接 broker、约定回调 topic、自己拼结果，调用不再"简单" |
| **REST 202 + Job + 轮询** | ✅ 唯一边界是 HTTP；状态天然可查；Python 侧一个薄客户端即可封装全部复杂度；与既有 `kb_recall` 等工具同构 |

结论：**TS 侧暴露 API**。agent runner 是一个标准 HTTP 服务，Python 侧是标准客户端，双方只认一份 JSON 契约。

### 2.2 契约单一真源

- `contracts/run-verdict.schema.json` 是**唯一真源**：TS 侧由 zod schema 生成它，Python 侧 CI 用它校验 `RunVerdict.model_json_schema()`（字段集合、类型、必填项一致即可，不必代码生成）。
- `contracts/openapi.yaml` 由 agent-runner 的 zod schema 生成，供 Python 契约测试与人工查阅。
- 语义源仍是 `docs/testcase-auto-repair-agent-design.md` §3.3 的 Python `RunVerdict`：**字段只增不改不删**；新增字段在 TS 侧必须可选 / 有默认值，保证老客户端可用。
- CI 里的契约测试：TS 产出 3 份 golden JSON（pass / fail / invalid），Python 用 `RunVerdict.model_validate` 反序列化并回显比对；任一字段漂移即失败。

### 2.3 端点清单

| 方法 | 路径 | 说明 |
|---|---|---|
| `POST` | `/v1/runs` | 提交执行 → `202 {run_id, status:'queued', poll_after_ms, poll_url}`，带 `Idempotency-Key` |
| `GET` | `/v1/runs/{run_id}` | 查状态；完成后 `verdict` 内联返回；未完返回 `status/progress/next_poll_ms` |
| `POST` | `/v1/runs/{run_id}/cancel` | 取消（幂等），触发 `AbortController.abort()` |
| `GET` | `/v1/runs/{run_id}/events` | 可选 SSE 进度流，默认不启用（§2.6） |
| `GET` | `/health` | 进程存活 |
| `GET` | `/ready` | Redis 连通 + 浏览器可执行一次最小冒烟 |

所有请求/响应带 `X-Trace-Id`（由 Python 侧透传 `trace_id`），错误统一 `{error:{code,message,retryable,run_id}}`。

### 2.4 请求 / 响应 / 错误结构

```ts
// packages/agent-runner/src/contracts/run.ts —— zod 即校验、即类型、即 OpenAPI 源
export const RunRequest = z.object({
  case_id: z.string().min(1),
  mode: z.enum(['baseline', 'verify']),
  evidence_id: z.string().optional(),
  dsl_version: z.string().optional(),
  live_session_id: z.string().optional(),
  context: z.object({                 // 只传引用，不传大对象
    loop_run_id: z.string().optional(),
    attempt: z.number().int().min(0).optional(),
  }).optional(),
});
export type RunRequest = z.infer<typeof RunRequest>;

export const JobView = z.object({
  run_id: z.string(),
  status: z.enum(['queued','running','succeeded','failed','canceled','timed_out']),
  progress: z.object({ done: z.number(), total: z.number(), step_id: z.string().nullable() }),
  next_poll_ms: z.number().int(),
  verdict: RunVerdictSchema.nullable(),   // 仅终态且非基础设施失败时非空
  live_session_id: z.string().nullable(),
  error: ErrorBody.nullable(),
  started_at: z.string().nullable(),
  finished_at: z.string().nullable(),
});
```

Python 侧对应模型（**注意 `JobView` 不是 LLM 看到的东西**，只是客户端内部 DTO；LLM / 子图只认 `RunVerdict`）：

```python
# tools/runner_client.py
class JobView(BaseModel):
    run_id: str
    status: Literal["queued", "running", "succeeded", "failed",
                    "canceled", "timed_out"]
    progress: dict
    next_poll_ms: int = 1000
    verdict: RunVerdict | None = None
    live_session_id: str | None = None
    error: RunnerErrorBody | None = None
    started_at: str | None = None
    finished_at: str | None = None

class RunnerErrorBody(BaseModel):
    code: str
    message: str
    retryable: bool = False
    run_id: str | None = None
```

**关键语义区分**（对应 §5.1 判定表的"证据无效"分支）：

- `status=succeeded` 且 `verdict.passed=False` → **用例真的失败了**，是正常的修复输入，不是错误。
- `status=failed` / `timed_out` / `canceled` / `429` / `5xx` → **基础设施问题**，Python 侧返回 `RunVerdict(is_invalid=True, ...)`，Reflection 判"本轮无效、不计轮次、重试一次"。

### 2.5 认证与网络边界

- `Authorization: Bearer ${RUNNER_SERVICE_TOKEN}`，token 只出现在环境变量与请求头，**不进 URL、不进日志**；服务端用常量时间比较。
- 服务间调用，无浏览器参与 → **不启用 CORS**；改为：仅 bind 内网地址、`/ready` 不暴露细节、安全头（helmet 等价）、限流（§5.3）、生产叠加 mTLS。
- 若未来要给前端看板直连，再单独加显式来源白名单，不与内部 API 混用。

### 2.6 SSE 可选增强（默认不开）

`GET /v1/runs/{run_id}/events` 可推送 `progress` / `status` 事件，含心跳与断线重连（`Last-Event-ID`）。但 Python 侧因此要多维护一条长连接与重连逻辑，**违反"调用简单"的默认取向**：保持轮询，SSE 只提供给前端看板，agent 不用。

---

## 3. Python 侧：RunnerClient + run_test 工具

### 3.1 分层

沿用既有"控制器 / 服务 / 仓储"的分层思想，映射到 agent 内部：

| 层 | 落点 | 职责 |
|---|---|---|
| 工具层（控制器） | `tools/run_test.py` | 解析 `RunTestArgs`、调客户端、返回 `RunVerdict`，不写编排逻辑 |
| 客户端层（服务） | `tools/runner_client.py` | submit → poll → 结果映射 → 超时 / 重试 / 取消，独立 deadline |
| 传输层（仓储） | `httpx.AsyncClient` + `config.py` | 连接池、超时、header、trace 透传 |

### 3.2 RunnerClient：把异步复杂度全吃下

```python
# tools/runner_client.py
import asyncio, httpx
from pydantic import BaseModel

class RunnerUnavailable(Exception):
    """基础设施级失败 → 转为 is_invalid=True 的 RunVerdict"""

class RunnerClient:
    def __init__(self, base_url: str, token: str, *, deadline_s: float,
                 connect_s: float = 5.0, read_s: float = 10.0):
        self._http = httpx.AsyncClient(
            base_url=base_url,
            headers={"Authorization": f"Bearer {token}"},
            timeout=httpx.Timeout(connect=connect_s, read=read_s,
                                  write=connect_s, pool=connect_s),
            limits=httpx.Limits(max_connections=20, max_keepalive_connections=10),
        )
        self._deadline_s = deadline_s

    async def execute(self, *, case_id: str, mode: str,
                      evidence_id: str | None, trace_id: str) -> RunVerdict:
        deadline = asyncio.get_event_loop().time() + self._deadline_s
        idem = sha256("|".join([case_id, mode, evidence_id or "", trace_id])).hexdigest()
        run_id: str | None = None
        try:
            run_id = await self._submit(case_id, mode, evidence_id, trace_id, idem)
            return await self._poll(run_id, trace_id, deadline)
        except (RunnerUnavailable, httpx.HTTPError, asyncio.TimeoutError) as e:
            # 关键：主动取消 TS 侧 Job，避免浏览器泄漏；ToolRegistry 的 wait_for 只兜底
            if run_id:
                await self._cancel(run_id, trace_id)
            return invalid_verdict(case_id, reason=f"{type(e).__name__}: {e}")

    async def _submit(self, case_id, mode, evidence_id, trace_id, idem) -> str:
        r = await self._http.post("/v1/runs", json={
            "case_id": case_id, "mode": mode, "evidence_id": evidence_id,
            "context": {"loop_run_id": trace_id},
        }, headers={"Idempotency-Key": idem, "X-Trace-Id": trace_id})
        if r.status_code == 429:
            raise RunnerUnavailable("queue_full")
        if r.status_code >= 500:
            raise RunnerUnavailable(f"runner_{r.status_code}")
        r.raise_for_status()
        return r.json()["run_id"]

    async def _poll(self, run_id: str, trace_id: str, deadline: float) -> RunVerdict:
        delay = 1.0
        while True:
            if asyncio.get_event_loop().time() >= deadline:
                raise RunnerUnavailable("client_deadline")
            r = await self._http.get(f"/v1/runs/{run_id}",
                                     headers={"X-Trace-Id": trace_id})
            if r.status_code == 429:
                await asyncio.sleep(min(delay, 5.0)); delay = min(delay * 1.6, 5.0)
                continue
            r.raise_for_status()
            job = JobView.model_validate(r.json())
            if job.status in ("queued", "running"):
                await asyncio.sleep(min(job.next_poll_ms / 1000 + random.uniform(0, .3),
                                       max(0, deadline - asyncio.get_event_loop().time())))
                delay = 1.0
                continue
            if job.status == "succeeded" and job.verdict:
                return job.verdict                       # 用例 pass 或 fail，都是有效证据
            raise RunnerUnavailable(job.error.code if job.error else job.status)

    async def _cancel(self, run_id: str, trace_id: str) -> None:
        try:
            await self._http.post(f"/v1/runs/{run_id}/cancel",
                                  headers={"X-Trace-Id": trace_id})
        except httpx.HTTPError:
            log.warning("runner.cancel_failed", run_id=run_id)   # 不掩盖原始错误
```

要点：

- **独立 deadline 必须小于 `Tool.timeout`**：客户端先超时 → 主动 cancel + 返回 `is_invalid=True`；`ToolRegistry.call` 的 `asyncio.wait_for` 只是最后兜底，不参与正常控制流。
- 轮询退避带抖动，避免同一 `loop_run_id` 下多个 case 同时打点（虽然 Case Loop 串行，多实例部署时仍有意义）。
- `_submit` 的 `Idempotency-Key` 保证 Python 侧重试不会重复触发执行（§5.4）。
- 客户端不抛异常到子图：错误一律折叠成 `invalid_verdict()`，符合 §5.1「本轮无效，不计轮次，重试一次」。

### 3.3 run_test 工具注册（对齐既有 ToolRegistry）

```python
# tools/run_test.py
class RunTestArgs(BaseModel):
    case_id: str = Field(description="要执行/验证的 test case id")
    mode: Literal["baseline", "verify"] = Field(
        description="baseline 建立修复前基线；verify 在 apply_fix 之后验证修复效果")
    evidence_id: str | None = Field(default=None, description="复用不可变证据包引用")

client = RunnerClient(
    base_url=CFG.runner_base_url, token=CFG.runner_service_token,
    deadline_s=CFG.runner_client_deadline_s,       # 默认 210
)

async def run_test(args: RunTestArgs, ctx: RunContext) -> RunVerdict:
    """独立 Runner Agent（TS 服务）：执行 test case 并返回压缩后的结构化证据。"""
    return await client.execute(
        case_id=args.case_id, mode=args.mode,
        evidence_id=args.evidence_id, trace_id=ctx.trace_id,
    )

registry.register(Tool(
    name="run_test",
    description="执行/验证 test case，返回结构化 RunVerdict 与不可变证据包引用",
    args_model=RunTestArgs, fn=run_test, writes_db=False,
    timeout=CFG.runner_tool_timeout_s,             # 默认 240，兜底层
))
```

- 与 `kb_recall`、`kb_write` 完全同构：Pydantic 校验、`wait_for` 超时、审计日志、`writes_db=False`。
- `AGENT_TOOLS["repair"]` 追加 `run_test`（`main-agent-design.md` §6.4 与 §12 已预留），白名单装配方式不变。

### 3.4 LangGraph 子图零改动

`docs/testcase-auto-repair-agent-design.md` §8 的 `run_baseline` / `run_verify` / `route_after_verify` 全部保持原样。Reflection 环仍然只知道"调一次工具、拿一个 `RunVerdict`"，不知道有 HTTP、Job、轮询、TypeScript 的存在；runner 作为 Reflection 的 **Evaluator** 这一语义完全不变。

### 3.5 runner 的"自主性"放在哪

既有设计立场要求 runner 是**独立 Agent**（自己决定重跑范围、失败瞬间抓什么、要不要补采/重试），不是固定脚本。改为 HTTP 服务后，这份自主性落在 **TS 服务的 `RunService` + core hooks**：

- `RunService` 根据 `mode`、`live_session_id`、`evidence_id` 决定执行范围与是否复用现场；
- core 的 `onStepFailed` hook 在 page 仍存活时采集 DOM/a11y/截图（沿用 `fail-case-repair-design.md` 的 `on_step_failed` 与 `EvidencePackage`）；
- `RunService` 可决定是否补采/重试一次，最终仍产出**固定 schema 的 `RunVerdict`**。

即：**内部自主、对外确定性契约** —— 自主性从"Python 进程里的 Agent"平移到"TS 服务里的编排层"，Python 侧不感知，也不参与修复决策。

---

## 4. TS 侧：agent-runner 服务分层

### 4.1 控制器层（不写业务逻辑）

```ts
// packages/agent-runner/src/server.ts
const app = Fastify({ logger: pino({ redact: ['req.headers.authorization'] }) });
app.setErrorHandler(globalErrorHandler);          // §6.1 类型化错误 → 规范化响应

app.post('/v1/runs', async (req, reply) => {
  assertServiceToken(req);                        // 认证中间件
  const input = RunRequest.parse(req.body);      // 边界校验，绝不信任客户端
  const job = await runService.submit(input, {
    traceId: req.headers['x-trace-id'] as string,
    idempotencyKey: req.headers['idempotency-key'] as string,
  });
  return reply.code(202).send({
    run_id: job.runId, status: 'queued',
    poll_after_ms: 1000, poll_url: `/v1/runs/${job.runId}`,
  });
});

app.get('/v1/runs/:run_id', async (req) => runService.view(req.params.run_id));
app.post('/v1/runs/:run_id/cancel', async (req) => runService.cancel(req.params.run_id));
app.get('/health', async () => ({ status: 'ok' }));
app.get('/ready', async () => readiness.check());   // Redis + 浏览器冒烟
```

### 4.2 服务层：Job 状态机 + 自主决策 + 并发信号

```ts
// packages/agent-runner/src/services/run-service.ts
class RunService {
  private readonly sem = new Semaphore(CFG.maxConcurrentRuns);   // 默认 4
  private readonly running = new Map<string, AbortController>();

  async submit(input: RunRequest, meta: Meta): Promise<Job> {
    const idem = meta.idempotencyKey ?? hash(input);
    const existing = await jobs.byIdempotency(idem);
    if (existing) return existing;                 // 幂等：重复提交返回同一 run_id
    if (await jobs.queuedCount() >= CFG.maxQueued) throw new QueueFullError();
    const job = await jobs.create(input, meta, idem);   // status=queued, TTL 24h
    void this.dispatch(job.id);                   // 不在请求处理器里跑长任务
    return job;
  }

  private async dispatch(runId: string) {
    const acquired = await this.sem.acquire({ timeoutMs: CFG.queueWaitTimeoutMs });
    if (!acquired) { await jobs.mark(runId, 'timed_out', 'QUEUE_TIMEOUT'); return; }
    const ctrl = new AbortController();
    this.running.set(runId, ctrl);
    const hardTimer = setTimeout(() => ctrl.abort('RUN_TIMEOUT'), CFG.runTimeoutMs);
    try {
      await jobs.mark(runId, 'running');
      const job = await jobs.get(runId);
      // 自主决策：范围 / live session 复用 / 补采，全部封装在这里
      const result = await core.executeCase(
        toCoreInput(job),
        { onStepFailed: evidenceHook(runId), onProgress: progressHook(runId) },
        ctrl.signal,
      );
      await jobs.finish(runId, result);           // status=succeeded + verdict
    } catch (e) {
      const reason = ctrl.signal.aborted ? 'RUN_TIMEOUT'
                   : (e instanceof CanceledError ? 'CANCELED' : 'EXECUTION_FAILED');
      await jobs.mark(runId, reason === 'CANCELED' ? 'canceled' : 'timed_out', reason);
    } finally {
      clearTimeout(hardTimer); this.running.delete(runId); this.sem.release();
      await releaseBrowserContext(runId);         // 必须关，否则泄漏
    }
  }

  cancel(runId: string) { this.running.get(runId)?.abort('CANCELED'); return jobs.cancel(runId); }
  view(runId: string) { return jobs.view(runId); }
}
```

### 4.3 仓储 / 执行适配层

| 组件 | 职责 |
|---|---|
| `JobStore`（Redis） | `runner:agent:job:{run_id}` Hash，TTL 24h；`runner:agent:idem:{key}` 幂等索引；`runner:agent:queued` 计数；不存大对象 |
| `EvidenceStore` | 不可变证据包按内容 hash 存对象存储 / Postgres，Job 只存 `evidence_id` 引用（与既有 `EvidencePackage` 一致） |
| `coreAdapter` | `RunRequest → ExecuteInput`、`ExecuteResult.verdict → JobView.verdict`，唯一做字段映射的地方 |
| `BrowserPool` | 每 run 独立 `browserContext`；`live_session_id` 归属实例，见 §5.5 |

避免 N+1：`view()` 一次 Hash 读取构造 `JobView`，不逐字段 GET；证据包只在终态一次写入。

### 4.4 配置集中校验与生命周期

```ts
// packages/agent-runner/src/config.ts —— 启动即校验，缺一个变量 refuse to start
export const CFG = z.object({
  RUNNER_BASE_URL: z.string().url(),              // Python 侧用，服务端仅自述
  RUNNER_SERVICE_TOKEN: z.string().min(16),
  REDIS_URL: z.string().url(),
  MAX_CONCURRENT_RUNS: z.coerce.number().int().min(1).max(16).default(4),
  MAX_QUEUED: z.coerce.number().int().min(1).default(32),
  RUN_TIMEOUT_MS: z.coerce.number().int().default(180_000),
  QUEUE_WAIT_TIMEOUT_MS: z.coerce.number().int().default(30_000),
  LIVE_SESSION_TTL_S: z.coerce.number().int().default(300),
}).parse(process.env);
```

- `.env.example` 只放占位值，真实 `.env` 加入 `.gitignore`，日志 redact `authorization`。
- 优雅停机：`SIGTERM` → 停止接收新 run → abort 所有 `running` → 等待 `finally` 释放 context → 关闭 Redis / HTTP。
- `/health` 存活、`/ready` 检查 Redis 与浏览器最小冒烟；Python 侧启动时可探一次 `/ready` 快速失败。

---

## 5. 状态、超时、并发

### 5.1 Job 状态机

```
              ┌──────────── cancel / client deadline ─────────────┐
              ▼                                                   │
queued ──(semaphore)──▶ running ──(core 完成)──▶ succeeded          │
   │                       │                      │ verdict 内联     │
   │ QUEUE_TIMEOUT         ├─ RUN_TIMEOUT ──▶ timed_out             │
   │                       ├─ CANCELED ────▶ canceled ◀─────────────┘
   ▼                       └─ EXECUTION_FAILED ─▶ failed（基础设施级）
timed_out
```

- 只允许单向迁移，用 Redis `WATCH`/Lua 做 CAS，并发写不覆盖（对齐 `TaskStore.transit` 的乐观锁思路）。
- `progress` 由 core 的 `onProgress` 更新；`GET` 返回 `next_poll_ms` 让服务端可动态调节轮询节奏。
- 终态结果保留 TTL 24h，支持 Reflection 的"重试一次"与人工排查回放；到期自动清理。

### 5.2 三层超时 + 取消传播（数值关系必须成立）

| 层 | 位置 | 默认 | 作用 |
|---|---|---|---|
| ① Tool 兜底 | `ToolRegistry.call` 的 `asyncio.wait_for` | 240s | 最后防线，正常流程不会触发 |
| ② 客户端 deadline | `RunnerClient` | 210s | 到点主动 `cancel` + 返回 `is_invalid=True` |
| ③ 执行硬超时 | TS `RunService` `AbortController` | 180s | abort 传导到 core / Playwright，释放浏览器 |
| 附：排队超时 | TS semaphore acquire | 30s | 并发打满时不静默堆积，返回 `QUEUE_TIMEOUT` |
| 附：HTTP | httpx connect/read | 5s / 10s | 单次请求，不含整体执行 |

**关系**：`③180 < ②210 < ①240`。正常路径由 TS 先超时并给出结构化结果；异常路径由 Python 先 cancel 再返回 invalid；`wait_for` 只兜底。

取消传播链：`RunnerClient._cancel` → `POST /v1/runs/{id}/cancel` → `AbortController.abort()` → `core.executeCase(signal)` → `browserContext.close()`。任何一层缺失都会造成浏览器进程泄漏，这是长任务服务最常见的线上问题。

### 5.3 有界并发与排队

- `Semaphore(MAX_CONCURRENT_RUNS=4)`，与 Playwright 资源匹配；超出进入 `queued`，上限 `MAX_QUEUED=32`，再超出直接 `429 QUEUE_FULL` + `Retry-After`。
- 每个 run 独立 `browserContext` 与临时目录，互不污染；`finally` 必关。
- 限流按 `X-Trace-Id` / 服务 token 维度，防单一调用方打满；队列深度、等待时长进指标与告警。
- **与 Case Loop 的关系**：`docs/testcase-auto-repair-agent-design.md` §2.2 的外层循环是**串行**的，同一时刻只有一个 repair 子图在跑，因此正常情况下并发度恒为 1。这里的护栏服务于：多 agent 实例 / 前端看板触发的手工重跑 / 未来把外层换成有界并发（§2.3 可选增强）。**串行循环的价值再次体现：跨语言服务的并发复杂度是防御性的，不是主路径。**

### 5.4 幂等与重试

| 场景 | 处理 |
|---|---|
| Python 侧 `_submit` 网络超时后重试 | `Idempotency-Key = sha256(case_id + mode + evidence_id + trace_id)`，Redis `SET NX` 返回同一 `run_id` |
| 同一 case 的 Reflection 连续两轮 verify | `trace_id` + `attempt` 不同 → 不同 key，正常产生两次执行 |
| `429` / `5xx` | `RunnerClient` 有限重试（最多 2 次，带退避抖动），仍失败 → `is_invalid=True` |
| 审批 / Checkpointer 恢复后重放子图 | 同一 `thread_id` 若携带相同幂等键，直接返回既有 Job 状态，不重复执行 |
| 重复 `cancel` | 幂等，返回当前状态 |

禁止无限重试：所有重试都受 ② 客户端 deadline 约束，绝不把"重试"变成新的死循环来源。

### 5.5 live session 复用与状态归属

`verify` 可复用 `baseline` 的 live session 句柄（既有 §3.4 约定），但**浏览器句柄不能跨进程共享**：

- `live_session_id` 内带 `instance_id`，Redis 存 `{instance_id, context_key, expires_at}`（TTL 300s）。
- 请求带 `live_session_id` 时，若 owner 不是本实例 → 返回 `409 SESSION_OWNER_MISMATCH`，Python 侧按"无 session"降级为全新 baseline 式执行，不报错、不重试到别的实例。
- 单实例部署默认开启复用；多实例部署要么走一致性哈希路由（把同一 `loop_run_id` 粘到同实例），要么关闭复用（`RUNNER_STICKY_SESSIONS=false`），用执行时间换简单。
- session 到期 / run 终态 / 服务停机 → 一律关闭 context 并删除索引。

### 5.6 与既有状态的关系（不要重复造状态机）

| 已有 | 本方案 | 边界 |
|---|---|---|
| `FixState` / Checkpointer（Python，单 case 修复环） | 不动 | 修复迭代状态 |
| `RepairReport` / `loop_run_id`（外层循环） | 不动 | 多 case 汇总 |
| `TaskStore.transit` CAS（Postgres） | 不动 | 业务任务状态 |
| **新增** `Job`（Redis，TS 服务内） | 本方案 | **仅一次用例执行的技术状态**，24h TTL，不承载业务语义 |

`run_id` 同时写入 `RunVerdict`，用于把 Python 的 trace 与 TS 的 Job 关联起来；`evidence_id` 是不可变证据包的内容 hash，两边都不修改它。

---

## 6. 错误、日志与观测

### 6.1 类型化错误码

```ts
// packages/agent-runner/src/errors.ts
class RunnerError extends Error {
  constructor(public code: string, public httpStatus: number,
              public retryable: boolean, message: string) { super(message); }
}
// INVALID_ARGUMENT(400,false) / UNAUTHORIZED(401,false) / IDEMPOTENCY_CONFLICT(409,false)
// SESSION_OWNER_MISMATCH(409,false) / QUEUE_FULL(429,true) / RUN_TIMEOUT(504,false)
// QUEUE_TIMEOUT(504,false) / CANCELED(409,false) / EXECUTION_FAILED(500,true) / INTERNAL(500,true)
```

- 全局错误处理器把任何异常规范化为 `{error:{code,message,retryable,run_id}}`，**不返回堆栈或内部细节**。
- Python 侧映射：`retryable=true` → 有限重试；其余一律 `invalid_verdict()`。`EXECUTION_FAILED` 也是 invalid，因为它代表"执行器挂了"而非"用例失败"。
- 前端边界（若看板接入）：4xx 不重试、5xx 最多重试 3 次、fetch 失败显示离线提示；agent 侧不套用这条规则，按 §3.2 处理。

### 6.2 trace 与日志

`X-Trace-Id`（Python `trace_id` = `loop_run_id`）贯穿：main agent → `run_test` 工具 → `RunnerClient` → `/v1/runs` → `RunService` → core hooks → `evidence_id`。两边都输出结构化 JSON 日志（Python structlog / TS pino），字段含 `trace_id, run_id, case_id, mode, status, duration_ms`；redact 掉 `authorization`、token、证据包正文与截图；不记录密码与隐私数据。

### 6.3 指标与告警

队列深度、在跑数、p50/p95 执行时长、轮询次数、`RUN_TIMEOUT`/`QUEUE_TIMEOUT`/`invalid` 率、浏览器 context 泄漏数、契约测试失败。`is_invalid` 占比升高时告警并收紧阈值，对应 §5.1「标记该 case `invalid` 并告警，外层循环继续下一个 case」。

---

## 7. 部署与运维

### 7.1 命令与配置

```bash
# 依赖：当前工作区未提供 package.json，落地前先核对现有清单；以下为需新增项
pnpm add -F @repo/agent-runner fastify zod pino ioredis
pnpm add -D -F @repo/agent-runner typescript @types/node
# Python 侧仅需 httpx、pydantic（既有依赖），不引入 grpc / node 相关包
pip install httpx pydantic

pnpm -F @repo/core build
pnpm -F @repo/testcase-runner build          # 原 app 构建脚本不变
pnpm -F @repo/agent-runner build
pnpm -F @repo/agent-runner start             # 或 docker run 独立镜像
```

`.env.example`（仅占位值）：

```
RUNNER_BASE_URL=http://agent-runner:8080
RUNNER_SERVICE_TOKEN=replace-me
REDIS_URL=redis://redis:6379/0
MAX_CONCURRENT_RUNS=4
MAX_QUEUED=32
RUN_TIMEOUT_MS=180000
QUEUE_WAIT_TIMEOUT_MS=30000
LIVE_SESSION_TTL_S=300
```

Python 侧 `config.py` 追加（`pydantic-settings`，启动即校验）：`runner_base_url`、`runner_service_token`、`runner_client_deadline_s=210`、`runner_tool_timeout_s=240`。

### 7.2 容量与资源

- 浏览器是重资源：并发上限按内存估算（单 Chromium context 约 100–300MB），默认 4 对应约 2–4GB 余量；`/ready` 冒烟用于防止"进程活着但浏览器起不来"。
- Redis 只需要小容量（Job Hash + 幂等键 + 计数），TTL 自动清理；证据包若很大走对象存储，不塞 Redis。
- 独立镜像内包含 Playwright 与浏览器依赖，避免与 Python 镜像耦合；这也让"Python 侧不装 node"成为事实而非约定。

---

## 8. 落地顺序与验收

| 步 | 内容 | 验收 |
|---|---|---|
| 1 | 抽 `@repo/runner-core`，原 app 改为 import | 原 CLI 输出/退出码与 golden 用例字节级一致；boundary lint 生效 |
| 2 | agent-runner 骨架：配置校验、错误体系、日志、`/health` `/ready` | `pnpm -F @repo/agent-runner build` 无错；缺 env 变量 refuse to start |
| 3 | `POST /v1/runs` + `JobStore` + 幂等 + 信号量 + abort 传导 | curl 冒烟：202 + `GET` 能查到状态；abort 后无残留浏览器进程 |
| 4 | core 适配 + 证据 hook，产出 `RunVerdict` | pass / fail / invalid 三份 golden JSON 与 Python `RunVerdict` 契约测试通过 |
| 5 | Python `RunnerClient` + `run_test` 工具注册 | 单测 mock HTTP（不 mock 服务层）；子图调用点零改动 |
| 6 | 超时/取消/并发联调 | 模拟 180s 卡死：TS 先超时、Python 返回 `is_invalid=True`、循环继续下一个 case |
| 7 | 集成检查 | 真实 Redis + 真实浏览器跑通 baseline → apply_fix → verify 一轮；trace_id 全链路可追 |
| 8 | 优雅停机与容量 | SIGTERM 后无泄漏 context；并发打满时 `429` + `Retry-After` 生效 |

验证顺序遵循：编译检查 → 启动冒烟（curl 关键端点）→ 集成检查（Python 到 TS 全链路）→ 实时检查（若启用 SSE，双端验证进度同步）。契约测试用真实 JSON 夹具，集成测试用真实 Redis 与浏览器，**不在集成测试里 mock 服务层**。

---

## 9. 关键文件与交付总结

| 文件 | 作用 |
|---|---|
| `packages/core/src/{execute,evidence,hooks,types,index}.ts` | 共用的纯执行逻辑与 `AbortSignal` 传导 |
| `packages/agent-runner/src/server.ts` | REST 控制器（4 个业务端点 + 2 个健康检查） |
| `packages/agent-runner/src/services/run-service.ts` | Job 状态机、自主决策、信号量、超时与取消 |
| `packages/agent-runner/src/repositories/*` | JobStore / EvidenceStore / coreAdapter / BrowserPool |
| `packages/agent-runner/src/{config,errors,contracts}/*` | 配置校验、类型化错误、zod 契约 |
| `contracts/*.schema.json` / `openapi.yaml` | 跨语言契约单一真源 |
| `tools/runner_client.py` / `tools/run_test.py`（Python agent 仓库） | 薄客户端 + 工具注册 |
| `docs/agent-runner-design.md` / `diagrams/agent-runner-integration.svg` | 本文与集成架构图 |

- **端点清单**：`POST /v1/runs`、`GET /v1/runs/{run_id}`、`POST /v1/runs/{run_id}/cancel`、`GET /v1/runs/{run_id}/events`（可选）、`GET /health`、`GET /ready`。
- **启动命令**：见 §7.1；Python 侧无需新增进程或依赖 node。
- **独立性结论**：原 test case runner 的入口、命令、配置、产物、镜像、发布周期均不变；agent-runner 独立进程 / 镜像 / 端口，仅与它共享 `core` 这一构建期纯库。

---

## 10. 待确认项与后续建议

1. **现有仓库清单**：当前工作区只有文档，未提供 `package.json` / `requirements.txt`。落地前需核对已有的包管理器、TS 版本、Playwright 版本、Web 框架（若原 app 已用 NestJS/Express，可替换本文的 Fastify，分层不变）。
2. **证据包存储**：默认对象存储；若已有 Postgres `EvidencePackage` 表，直接复用可省一个组件。
3. **认证强度**：内网 Bearer token 是否够，还是要 mTLS / 服务网格身份。
4. **多实例与 session 粘性**：是否需要 `verify` 跨实例复用 live session；不需要就关闭，最简单。
5. **是否启用 SSE**：仅当看板需要实时进度时开启，agent 侧维持轮询。
6. **后续演进**：若未来执行量上升，可在 `RunnerClient` 与 `/v1/runs` 之间加一层网关做限流与熔断，Python 侧契约不变；若需要更强解耦再评估消息队列，但那会让 Python 侧调用变复杂，与当前目标相悖。
