# Langfuse 可观测性 · 独立部署与 Agent 集成实现方案

> 场景：Easy Test Agent 是 Python（FastAPI + LangGraph），agent-runner 是独立的 TypeScript 服务（见 `docs/agent-runner-design.md`）。现有观测是 structlog JSON 日志 + `trace_id` 全链路 + Prometheus 指标（见 `docs/main-agent-design.md` §9）。本文回答 Langfuse 的部署形态、"埋点"术语，以及独立部署下的完整实现代码。
>
> 相关：`docs/agent-runner-design.md`（跨语言接口与 `X-Trace-Id`）、`docs/testcase-auto-repair-agent-design.md`（Case Loop / Reflection）、`docs/fail-case-repair-design.md`（证据包）。

---

## 0. 三个问题的直接回答

### 0.1 Langfuse 是单独部署的吗？——是

Langfuse 是**独立的 LLM 可观测性平台**，不是嵌进 agent 进程的库。它跟你的 agent / agent-runner 是**三个独立部署单元**：

```
┌─ Python agent ──────────┐   OTLP/HTTP（异步批量）   ┌─ Langfuse（独立部署）────────────┐
│ Langfuse Python SDK v5  │ ────────────────────────▶ │ Web: UI + API（:3000）          │
│ （OTel 自动初始化）      │                           │ Worker: 异步事件处理             │
└─────────────────────────┘                           │ Postgres / ClickHouse / Redis   │
┌─ TS agent-runner ───────┐   OTLP/HTTP（可选）       │ MinIO(S3) / 可选 AI Gateway     │
│ @langfuse/otel v6       │ ────────────────────────▶ │ 7 个容器，建议 4C/16G/100G      │
└─────────────────────────┘                           └─────────────────────────────────┘
```

- 自托管最小形态是官方 Docker Compose 的 **7 个服务**：`langfuse-web`、`langfuse-worker`、`langfuse-ai-gateway`（可选）、`ClickHouse`、`MinIO`、`Redis`、`Postgres`。
- 数据分层：Postgres 存事务数据，ClickHouse 存 traces / observations / scores，Redis 做缓存与队列，S3/Blob 存原始事件与多模态附件。Web 收到批次事件先落 S3，Worker 再异步写 ClickHouse——所以 SDK 上报是**异步、近乎零延迟**的。
- 宿主机端口：`:3000`（Web/UI/API）、`:9090`（MinIO）、`:3031`（AI Gateway，可选，建议只绑内网）。健康检查 `GET /api/public/health` 返回 `{"status":"OK","version":"..."}`。
- 官方明确：Docker Compose 适合本地与单 VM 小团队部署；生产高可用走 Kubernetes Helm 或云厂商方案，可复用已有 Postgres / ClickHouse / Redis / S3。
- 也可以用 **Langfuse Cloud**，SDK 与集成代码完全一样，只换 `LANGFUSE_BASE_URL` 和密钥——这也是"单独部署"与"托管"能平滑切换的原因。

### 0.2 "埋点"是什么意思，英文技术词汇是什么

"埋点"是中文互联网/产品分析里的说法，指**在代码中插入采集逻辑，把运行时发生的事记录并上报到观测系统**。Langfuse 官方定义就是：

> *Instrumentation means adding code that records what's happening in your application so it can be sent to Langfuse.*

对应关系（按准确度排序）：

| 英文术语 | 适用场景 | 说明 |
|---|---|---|
| **instrumentation**（动词 *to instrument*） | ✅ 最准确、最通用 | 插桩/埋点。Langfuse 文档章节就叫 Instrumentation；"auto-instrumentation"=自动埋点 |
| **tracing / trace instrumentation** | ✅ LLM 可观测语境 | 强调构造调用链（trace），而非单点事件 |
| **telemetry / emitting telemetry** | ✅ 平台侧 | 遥测数据的产出与导出，常配 OpenTelemetry (OTel) / OTLP exporter |
| **span / observation** | ✅ 数据单元 | OTel 叫 span，Langfuse 叫 observation（类型有 span / generation / tool / agent / chain 等） |
| **event tracking / analytics tracking** | △ 产品分析语境 | 中文"埋点"最初对应的词（PV/点击/转化），偏前端行为统计，不是 LLM 链路 |
| **logging points / tracking points** | ❌ | 中式直译，英文技术文档里不用 |

配套高频词：`trace`（一次完整调用链）、`session`（多轮/多 case 归组）、`attribute` / `metadata`（维度）、`score`（评估/打分）、`usage_details` / `cost_details`（token 与成本）、`propagate_attributes`（向下传递 trace 级属性）、`flush()`（短进程退出前刷出批次）、`sampling` / `sample_rate`（采样）、`mask` / PII redaction（脱敏）、`span processor` / `batch ingestion`（批处理上报）。

一句话：**在 Langfuse 语境里，"埋点"= instrumentation，"上报"= exporting/ingesting traces（经 OTLP），"一条链路"= trace，"链上节点"= observation。**

### 0.3 agent 里是不是只要加 SDK、埋点发送到 Langfuse？——基本正确，但要做四件事

1. **装 SDK 并配 3 个环境变量**：`LANGFUSE_PUBLIC_KEY`、`LANGFUSE_SECRET_KEY`、`LANGFUSE_BASE_URL`（自托管填你的地址）。
2. **做 instrumentation**（不是装了包就自动有数据）：
   - LangGraph 用 `langfuse.langchain.CallbackHandler` 挂到 `config.callbacks`，自动把每个 node / LLM 调用 / tool 转成嵌套 observation；
   - 自定义业务代码（Case Loop、RouterService、ToolRegistry、RunnerClient）用 `@observe()` 装饰器或 `start_as_current_observation()` 上下文管理器补 span。
3. **启动时 `auth_check()`，退出时 `flush()`**：SDK 后台批量上报，短进程不 flush 会丢最后一批；常驻服务在优雅停机钩子里 flush。
4. **脱敏与采样**：证据包含 DOM / a11y / 截图，别把大对象与敏感字段塞进 trace。

SDK 错误会被捕获并记录、**不会搞挂 agent 应用**；上报是异步的，不占主链路延迟。

### 0.4 关键决策（每条一句理由）

| 决策 | 理由 |
|---|---|
| Langfuse 独立 Docker Compose 部署，不进 agent 镜像 | 它是平台级有状态服务（Postgres/ClickHouse/S3），与无状态 agent 生命周期完全不同 |
| Python 侧用 SDK v5 + `CallbackHandler` 为主、`@observe` 为辅 | LangGraph 自动埋点覆盖 90% 节点，手写埋点只补业务语义，改动最小 |
| 跨语言链路用 W3C `traceparent` 传播，业务 `X-Trace-Id` 保留 | SDK v5 基于 OTel，标准传播能与既有 header 链路共存，不需要自己造关联 ID |
| Langfuse 与 structlog / Prometheus **互补而非替换** | Langfuse 管 LLM 语义层（prompt/response/token/cost/嵌套链），日志管应用事件，Prometheus 管指标 |
| 密钥全走环境变量，`.env` 进 `.gitignore` | 服务端 `ENCRYPTION_KEY` / `SALT` 与客户端 secret key 都不可入库 |

---

## 1. 独立部署：组件、规模与代码

### 1.1 版本兼容（先看这个，最容易踩坑）

当前官方文档版本为 **Langfuse v4**，SDK 为 **Python v5 / JS/TS v6**，均基于 OpenTelemetry：

| 组合 | 要求 |
|---|---|
| Langfuse v4 自托管 + Python SDK v5 | 服务端 ≥ **v4.59.0** |
| Langfuse v4 自托管 + JS/TS SDK v6 | 服务端 ≥ **v4.59.0** |
| 自托管仍是 Langfuse v3 | 用 Python SDK v4 / JS/TS SDK v5（服务端 ≥ 3.63.0） |

SDK v5 只走 v4 Public API；v4 的采集入口是 OTLP：`/api/public/otel/v1/traces`。**不要混用 SDK 大版本和服务端版本**，否则 `auth_check()` 通过但 trace 不上报。

### 1.2 部署方式：clone 官方 compose，而不是自己写 7 个服务

官方 compose 会随版本更新（镜像 tag、环境变量、AI Gateway），自己维护一份容易漂移。做法是 clone 官方仓库 + 生成 `.env` + `up`，我们只维护**初始化脚本与占位配置**。

交付文件：

| 文件 | 作用 |
|---|---|
| `deploy/langfuse/bootstrap.sh` | clone/更新官方仓库 → openssl 生成全部密钥 → `docker compose up -d` → 轮询健康检查 |
| `deploy/langfuse/.env.example` | 占位值清单（**不含任何真实密钥**） |
| `deploy/langfuse/smoke.sh` | 健康检查 + SDK 鉴权检查 + 一条测试 trace |

`bootstrap.sh` 的核心（完整文件见 `deploy/langfuse/bootstrap.sh`）：

```bash
#!/usr/bin/env bash
set -euo pipefail
LANGFUSE_DIR="${LANGFUSE_DIR:-$PWD/.langfuse}"
REPO="https://github.com/langfuse/langfuse.git"

if [ ! -d "$LANGFUSE_DIR/.git" ]; then
  git clone --depth 1 "$REPO" "$LANGFUSE_DIR"
fi

ENV_FILE="$LANGFUSE_DIR/.env"
if [ -f "$ENV_FILE" ]; then
  echo ".env exists, not overwriting (密钥已存在，避免与已有 volume 密码不一致)"
else
  PG=$(openssl rand -hex 16); MINIO=$(openssl rand -hex 16)
  cat > "$ENV_FILE" <<ENV
NEXTAUTH_URL=${LANGFUSE_PUBLIC_URL:-http://localhost:3000}
DATABASE_URL=postgresql://postgres:${PG}@postgres:5432/postgres
POSTGRES_PASSWORD=${PG}
SALT=$(openssl rand -hex 16)
ENCRYPTION_KEY=$(openssl rand -hex 32)
NEXTAUTH_SECRET=$(openssl rand -hex 32)
CLICKHOUSE_PASSWORD=$(openssl rand -hex 16)
REDIS_AUTH=$(openssl rand -hex 16)
MINIO_ROOT_PASSWORD=${MINIO}
LANGFUSE_S3_EVENT_UPLOAD_SECRET_ACCESS_KEY=${MINIO}
LANGFUSE_S3_MEDIA_UPLOAD_SECRET_ACCESS_KEY=${MINIO}
LANGFUSE_S3_BATCH_EXPORT_SECRET_ACCESS_KEY=${MINIO}
ENV
  chmod 600 "$ENV_FILE"
fi

cd "$LANGFUSE_DIR"
docker compose up -d
ok=; for i in $(seq 1 60); do
  curl -sf http://localhost:3000/api/public/health && { ok=1; break; }; sleep 5
done
[ -n "$ok" ] || { echo "Not ready, check: docker compose logs langfuse-web"; exit 1; }
docker compose ps
```

要点：`DATABASE_URL` 里的密码必须与 `POSTGRES_PASSWORD` 一致；三个 S3 secret key 必须等于 `MINIO_ROOT_PASSWORD`；`.env` 里 `=` 两边不要有空格；若曾用默认密钥启动过，旧 volume 会保留旧密码，需要 `docker compose down -v`（**会删数据**）后重来。

`.env.example` 只列占位名，真实值由脚本生成并 `chmod 600`，且 `.gitignore` 里要含 `.langfuse/` 与 `.env`。

### 1.3 启动、初始化与冒烟

```bash
./deploy/langfuse/bootstrap.sh
# 打开 http://localhost:3000 → Sign up 建首个用户 → 创建 Organization / Project
# 在 Project Settings → API Keys 生成 pk-lf-... / sk-lf-...
./deploy/langfuse/smoke.sh
```

- 没有默认管理员账号；CI 场景可用官方 **headless initialization** 预建 org / project / API keys / 首个用户，避免手工点 UI。
- 健康检查：`curl -sf http://localhost:3000/api/public/health` → `{"status":"OK","version":"..."}`，首次启动通常 2–3 分钟。
- 冒烟脚本用 `auth_check()` 验证密钥与 host 是否正确，再发一条最小 trace，最后 `flush()`。

### 1.4 密钥、备份与加固

| 项 | 规则 |
|---|---|
| 服务端密钥 | `ENCRYPTION_KEY`、`SALT` 是恢复实例的必需项，备份时连同 `.env` 一起归档 |
| 数据卷 | Postgres + ClickHouse + MinIO 三个卷要**一起**备份（停栈后 tar，或走官方不停机备份方案） |
| 客户端密钥 | `LANGFUSE_SECRET_KEY` 只在环境变量，禁止入 URL、日志、前端包；structlog / pino 都要 redact |
| 网络 | 只暴露 `:3000`；`:9090` 按需；AI Gateway `:3031` 是明文 HTTP，绑 `127.0.0.1` 或前面挂 TLS 反代 |
| 生产 | 走 Helm（可复用已有 Postgres/ClickHouse/Redis/S3），配 SSO、CORS 显式来源、安全头、日志轮转（Docker json-file 默认不轮转，会吃满磁盘） |
| 容量 | ≥ 4 vCPU / 16 GiB / 100 GiB，约 980 MB 压缩镜像；生产按服务分别 sizing |

---

## 2. Agent 侧集成：SDK + Instrumentation

### 2.1 依赖与配置

```bash
# 先核对既有 requirements.txt / pyproject.toml，避免重复或版本冲突
pip install "langfuse>=5,<6"      # Python SDK v5（自托管需 ≥ v4.59.0）
# langfuse 依赖 opentelemetry-api，无需单独装；LangGraph/LangChain 已是既有依赖
```

`config.py` 追加（`pydantic-settings`，启动即校验）：

```python
class CFG(BaseSettings):
    # ... 既有配置 ...
    langfuse_public_key: str = ""       # pk-lf-...
    langfuse_secret_key: str = ""       # sk-lf-...
    langfuse_base_url: str = "http://langfuse-web:3000"   # 自托管地址
    langfuse_enabled: bool = True
    langfuse_sample_rate: float = 1.0
```

SDK 读环境变量，所以在进程启动时把配置注入环境（或直接用 env）：

```
LANGFUSE_PUBLIC_KEY=pk-lf-...
LANGFUSE_SECRET_KEY=sk-lf-...
LANGFUSE_BASE_URL=http://localhost:3000
# 若用 Python SDK v4（自托管 v3），变量名是 LANGFUSE_HOST
```

`LANGFUSE_ENABLED=false` 时跳过初始化，本地开发/CI 不依赖 Langfuse 也能跑。

### 2.2 初始化、鉴权、flush、优雅停机

见 `examples/observability/langfuse_setup.py`：

```python
# observability/langfuse_setup.py
from langfuse import get_client

def setup_langfuse(enabled: bool = True):
    if not enabled:
        return None
    lf = get_client()                 # 单例，自动读环境变量并初始化 OTel
    if not lf.auth_check():           # 明确报出无效凭据 / 错误 host
        raise RuntimeError("Langfuse auth_check failed: check keys and LANGFUSE_BASE_URL")
    return lf

async def shutdown_langfuse(lf) -> None:
    if lf is not None:
        lf.flush()                    # 常驻服务在 SIGTERM 钩子里调用
```

在 FastAPI `main.py` 的 lifespan 里：

```python
@asynccontextmanager
async def lifespan(app: FastAPI):
    app.state.langfuse = setup_langfuse(CFG.langfuse_enabled)
    yield
    await shutdown_langfuse(app.state.langfuse)   # 优雅停机：flush 未发出的批次
```

### 2.3 LangGraph 自动埋点（覆盖绝大多数节点）

见 `examples/observability/tracing.py`。**唯一接入点**是把 handler 挂进 `config.callbacks`：

```python
from langfuse.langchain import CallbackHandler
from langfuse import get_client, propagate_attributes, observe

lf = get_client()
handler = CallbackHandler()

# 方式 A：每次 invoke 传（适合按 case 设置不同 metadata）
final = await repair_subgraph.ainvoke(
    build_initial_state(case),
    config={
        "configurable": {"thread_id": thread_id},
        "callbacks": [handler],
        "metadata": {
            "langfuse_session_id": loop_run_id,     # 把整轮 Case Loop 归到一个 session
            "langfuse_user_id": created_by,
            "langfuse_tags": ["repair", "reflection"],
            "case_id": case.case_id,
            "thread_id": thread_id,
        },
    },
)

# 方式 B：编译后固定挂上（LangGraph Server 场景）
repair_subgraph = b.compile(checkpointer=..., name="repair").with_config(
    {"callbacks": [handler]}
)
```

挂上之后，LangGraph 的每个 node、LLM 调用、tool 会自动变成嵌套 observation，拓扑与你的图一一对应，**不需要给每个节点写埋点代码**。业务语义用 `propagate_attributes` 补到 trace 上：

```python
with propagate_attributes(
    trace_name="repair-case",
    session_id=loop_run_id,
    user_id=created_by,
    tags=["repair", f"mode:{mode}"],
):
    ...  # 此范围内所有 observation 继承这些属性
```

### 2.4 业务节点手动埋点（补自动埋点看不到的部分）

三种方式按场景选：

| 方式 | API | 用在哪 |
|---|---|---|
| 装饰器 | `@observe()` | 无侵入包一个函数，自动记 input/output/耗时/异常 |
| 上下文管理器 | `langfuse.start_as_current_observation(as_type="span", name=...)` | 需要显式控制范围、嵌套子 span |
| 手动 observation | `langfuse.start_observation(name=...)` | 并行/非连续生命周期；**必须自己调 `.end()`** |

```python
from langfuse import observe, get_client

@observe(name="case-loop")
async def run_case_loop(query) -> RepairReport:
    ...  # 输入/输出/耗时/异常自动记录

@observe(name="run-test-tool")          # 对应 ToolRegistry 的 run_test
async def run_test(args, ctx) -> RunVerdict:
    return await client.execute(...)

# 需要在一次执行里细分阶段时
with lf.start_as_current_observation(as_type="span", name="runner-client") as span:
    span.update(input={"case_id": case_id, "mode": mode})
    verdict = await client.execute(...)
    span.update(output={"status": "succeeded" if not verdict.is_invalid else "invalid",
                        "passed": verdict.passed, "run_id": verdict.run_id})
```

`ToolRegistry.call`（`docs/main-agent-design.md` §6.2）已有审计日志与 `wait_for` 超时，只需在 `call` 外层加一个 `@observe` 或在函数体里 `start_as_current_observation`，即可把"哪个 agent 调了哪个工具、参数、耗时、成功/校验失败"送进 Langfuse，与既有 `trace_id` 日志互为佐证。

### 2.5 trace 属性与既有 ID 对齐

| 既有 ID | Langfuse 落点 | 用途 |
|---|---|---|
| `trace_id` / `loop_run_id` | `session_id` + `metadata.loop_run_id` | 整轮循环一个 session，UI 里按 session 看全部 case |
| `case_id` | `metadata.case_id` / `tags` | 单 case 过滤 |
| `thread_id` | `metadata.thread_id` | 与 Checkpointer 断点恢复对照 |
| `run_id`（agent-runner Job） | `metadata.runner_run_id` / span output | 与 TS 侧 Job 状态机对照 |
| `evidence_id` | `metadata.evidence_id`（**只存 id，不存证据正文**） | 与不可变证据包对照 |
| `iters` / `attempts` | `tags` 或 score | Reflection 轮次分析 |
| `verdict.passed` / `is_invalid` | `score`（数值/布尔） | 误修率、无效证据率看板 |

**不要把 `dom_neighborhood` / 截图 / 原始日志塞进 trace**：它们已经在 `EvidencePackage` 里且 `evidence_id` 是内容 hash，trace 只留引用，否则 ClickHouse 与 S3 会被大对象撑爆，还会带出敏感数据。

### 2.6 跨语言上下文传播（Python → TS agent-runner）

两边 SDK 都基于 OTel，用标准 **W3C Trace Context** 串成一条 trace。在 `RunnerClient._submit` / `_poll` / `_cancel` 的 header 里注入 `traceparent`，同时保留业务 `X-Trace-Id`：

```python
from opentelemetry.propagate import inject

def trace_headers(trace_id: str) -> dict:
    headers = {"X-Trace-Id": trace_id}
    inject(headers)                     # 写入 traceparent / tracestate
    return headers
```

TS 侧 `instrumentation.ts` 注册全局 propagator，并在请求入口提取（见 §3.2）。这样 Reflection 环 → `run_test` 工具 → HTTP → `RunService` → core hooks 落在**同一条 Langfuse trace** 上，而不是两截孤立链路。

### 2.7 脱敏、采样与大对象

- `@observe(capture_input=False, capture_output=False)` 或 `LANGFUSE_OBSERVE_DECORATOR_IO_CAPTURE_ENABLED` 关闭大 IO 捕获。
- `sample_rate` / `should_export_span` 在**客户端**采样与过滤，数据离开你的机器之前就处理掉。
- SDK 会把多模态内联媒体换成附件引用上传到 S3；若不需要，初始化前设 `LANGFUSE_MEDIA_UPLOAD_ENABLED=false` 保留原消息（同时遵守脱敏与大小预算）。
- Langfuse 服务端还有 **data masking** 配置可做二次兜底；`mask` 回调用于上报前处理 PII。

---

## 3. TS agent-runner 侧（可选，但推荐）

### 3.1 依赖与 instrumentation.ts

```bash
# 先核对 packages/agent-runner/package.json
pnpm add -F @repo/agent-runner @langfuse/tracing @langfuse/otel "@opentelemetry/sdk-node@>=0.202.0 <0.300.0" @opentelemetry/core
```

见 `examples/observability/instrumentation.ts`：

```ts
import { NodeSDK } from "@opentelemetry/sdk-node";
import { LangfuseSpanProcessor } from "@langfuse/otel";
import { propagation } from "@opentelemetry/api";
import { W3CTraceContextPropagator } from "@opentelemetry/core";

propagation.setGlobalPropagator(new W3CTraceContextPropagator());

export const sdk = new NodeSDK({
  spanProcessors: [new LangfuseSpanProcessor()],   // 导出 Langfuse + GenAI/LLM spans
});
sdk.start();     // 必须是入口的第一个 import，晚于业务初始化会丢 trace
```

`LANGFUSE_PUBLIC_KEY` / `SECRET_KEY` / `BASE_URL` 与 Python 侧**同一个 Project**，两边才会汇到一处。常驻服务只初始化一次；`SIGTERM` 时 `await sdk.shutdown()` 刷出批次（短脚本在 `finally` 里关）。

### 3.2 提取 traceparent，串起跨语言链路

```ts
import { context, propagation } from "@opentelemetry/api";
import { startActiveObservation } from "@langfuse/tracing";

app.post("/v1/runs", async (req, reply) => {
  const ctx = propagation.extract(context.active(), req.headers);  // 读 traceparent
  return context.with(ctx, async () =>
    startActiveObservation("agent-runner:submit", async (span) => {
      span.update({ input: RunRequest.parse(req.body),
                    metadata: { "X-Trace-Id": req.headers["x-trace-id"] } });
      const job = await runService.submit(...);
      span.update({ output: { run_id: job.runId, status: "queued" } });
      return reply.code(202).send({ run_id: job.runId, status: "queued",
                                    poll_after_ms: 1000 });
    })
  );
});
```

注意：Fastify 控制器仍不写业务逻辑，这里只是包一层观测上下文，`runService.submit` 保持不变（与 `docs/agent-runner-design.md` §4.1 分层一致）。

---

## 4. 与既有观测体系的关系

| 层 | 工具 | 存什么 | 看什么 |
|---|---|---|---|
| **LLM 语义层（新增）** | Langfuse | trace / observation / prompt / response / token / cost / score / session | 一次修复为什么这么决策、哪一轮 LLM 输出变差、每 case 花了多少 token |
| 应用日志（已有） | structlog + `trace_id` | 结构化事件、路由决策、工具审计 | 线上排障、按 trace_id 捞全链路日志 |
| 指标（已有） | Prometheus | 命中率、延迟、失败率、各状态停留时长 | 告警、趋势、SLO |
| 业务状态（已有） | TaskStore / Checkpointer / RepairReport | 修复任务与 case 结果 | 业务流转与看板 |

**不要互相替代**：Langfuse 不是日志系统（不替代 structlog），也不是指标系统（不替代 Prometheus / 误修率看板）。共享的锚点是 `trace_id` / `loop_run_id`：日志里用它捞上下文，Langfuse 里用它做 `session_id`，两边可交叉定位。

数据流全貌：

```
main agent (trace_id)
  ├─ structlog ──────────────────────────────▶ 日志系统
  ├─ Prometheus ────────────────────────────▶ 指标/告警
  └─ Langfuse SDK v5 (OTel, 异步批量) ───────▶ Langfuse Web :3000
        ├─ CallbackHandler: LangGraph 节点/LLM/tool 自动 observation
        ├─ @observe: Case Loop / ToolRegistry / RunnerClient 业务 span
        └─ traceparent → TS agent-runner SDK v6 ─▶ 同一条 trace
```

---

## 5. 验证与验收

按编译检查 → 启动冒烟 → 集成检查 → 实时检查的顺序：

| 步 | 命令 / 动作 | 验收 |
|---|---|---|
| 1 | `docker compose ps`；`curl -sf .../api/public/health` | 7 服务全 up；返回 `{"status":"OK","version":"..."}` |
| 2 | `./deploy/langfuse/smoke.sh` | `auth_check()` 通过；UI Traces 页出现一条测试 trace |
| 3 | Python 编译检查 + `python -c "from langfuse import get_client; get_client().auth_check()"` | 无编译错误；凭据与 host 正确 |
| 4 | 跑一轮 baseline → apply_fix → verify | Langfuse 里看到完整嵌套 trace：Case Loop → repair 子图 → 各 node → run_test tool → TS submit/execute |
| 5 | 跨语言检查 | `traceparent` 生效，TS 侧 span 与 Python 侧在同一 trace 下，而不是两条 |
| 6 | 停机检查 | `flush()` / `sdk.shutdown()` 后无丢失批次；浏览器与 Redis 连接正常释放 |
| 7 | 脱敏检查 | trace 中无 DOM 正文、截图、密钥；只有 `evidence_id` 引用 |

冒烟脚本要点：

```bash
curl -sf http://localhost:3000/api/public/health
python - <<'PY'
from langfuse import get_client
lf = get_client()
assert lf.auth_check(), "invalid Langfuse credentials or host"
with lf.start_as_current_observation(as_type="span", name="smoke-test") as s:
    s.update(input={"check": "deployment"}, output={"ok": True})
lf.flush()
PY
# 打开 UI → Traces，确认出现 smoke-test
```

---

## 6. 关键文件、启动命令与遗留事项

**新增文件**

| 路径 | 作用 |
|---|---|
| `docs/langfuse-observability-design.md` | 本文 |
| `diagrams/langfuse-observability.svg` | 独立部署、埋点方式与 OTel 数据流架构图 |
| `deploy/langfuse/bootstrap.sh` | 独立部署初始化（clone + 密钥 + up + 健康检查） |
| `deploy/langfuse/.env.example` | 占位密钥清单 |
| `deploy/langfuse/smoke.sh` | 部署与 SDK 冒烟 |
| `examples/observability/langfuse_setup.py` | SDK 初始化 / auth_check / flush |
| `examples/observability/tracing.py` | LangGraph 自动埋点 + 业务 span + traceparent 注入 |
| `examples/observability/instrumentation.ts` | TS 侧 OTel + LangfuseSpanProcessor + 上下文提取 |

**启动命令**

```bash
./deploy/langfuse/bootstrap.sh           # 独立部署 Langfuse
./deploy/langfuse/smoke.sh               # 冒烟
# 在 UI 建 Project / API Keys，写入 agent 的 .env（不入库）
LANGFUSE_PUBLIC_KEY=pk-lf-... LANGFUSE_SECRET_KEY=sk-lf-... \
  LANGFUSE_BASE_URL=http://localhost:3000 uvicorn main:app
```

**遗留 / 待确认**

1. 自托管服务端版本：确认部署的是 v4 且 ≥ v4.59.0，否则 Python SDK 要降到 v4、env 名改 `LANGFUSE_HOST`。
2. 是否用 Langfuse Cloud 替代自托管（代码不变，只换 base URL 与密钥）。
3. 是否接入 **headless initialization** 做 CI 自动建 org/project/API keys。
4. 是否需要 TS 侧埋点：若只想看 Python agent 链路，§3 可整段跳过，跨语言链路用 `X-Trace-Id` + `metadata` 人工关联即可。
5. 数据保留与脱敏策略：ClickHouse / S3 的 retention、采样率、mask 规则要与现有合规要求对齐。
6. 生产部署走 Helm 时，可复用已有 Postgres / ClickHouse / Redis / S3，只部署 web + worker 两个容器。
