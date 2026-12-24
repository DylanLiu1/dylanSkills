// TS agent-runner 侧 OTel 初始化（必须是入口的第一个 import）
// 依赖: pnpm add -F @repo/agent-runner @langfuse/tracing @langfuse/otel \
//        "@opentelemetry/sdk-node@>=0.202.0 <0.300.0" @opentelemetry/core
// 环境变量: LANGFUSE_PUBLIC_KEY / LANGFUSE_SECRET_KEY / LANGFUSE_BASE_URL
//          （与 Python agent 同一个 Project，两边才会汇到一处）
// 参考: docs/langfuse-observability-design.md §3

import { NodeSDK } from "@opentelemetry/sdk-node";
import { context, propagation, type Context } from "@opentelemetry/api";
import { W3CTraceContextPropagator } from "@opentelemetry/core";
import { LangfuseSpanProcessor } from "@langfuse/otel";
import { startActiveObservation } from "@langfuse/tracing";

// 让跨进程的 traceparent 能被提取，与 Python 侧 inject(headers) 对应
propagation.setGlobalPropagator(new W3CTraceContextPropagator());

export const sdk = new NodeSDK({
  spanProcessors: [new LangfuseSpanProcessor()], // 导出 Langfuse + GenAI/LLM spans
});
sdk.start();

/** 从入站 header 提取 W3C Trace Context，并在该上下文里执行业务。 */
export function withTraceContext<T>(headers: Record<string, unknown>,
                                    fn: () => Promise<T>): Promise<T> {
  const ctx: Context = propagation.extract(context.active(), headers);
  return context.with(ctx, fn);
}

/** 在已有 trace 上下文里创建一个具名业务 span（控制器层只包一层观测）。 */
export function traced<T>(name: string, input: unknown,
                          fn: (span: { update(v: unknown): void }) => Promise<T>): Promise<T> {
  return startActiveObservation(name, async (span) => {
    span.update({ input });
    return fn(span);
  });
}

// 优雅停机：SIGTERM 时刷出未发出的批次（常驻服务只初始化一次 SDK）
process.once("SIGTERM", () => {
  void sdk.shutdown().finally(() => process.exit(0));
});

// server.ts 中的用法（控制器不写业务逻辑，只包观测上下文）：
//
// import "./instrumentation";           // 必须是第一个 import
// import { withTraceContext, traced } from "./instrumentation";
//
// app.post("/v1/runs", async (req, reply) =>
//   withTraceContext(req.headers, () =>
//     traced("agent-runner:submit", RunRequest.parse(req.body), async (span) => {
//       const job = await runService.submit(...);   // 业务逻辑仍在服务层
//       span.update({ output: { run_id: job.runId, status: "queued" } });
//       return reply.code(202).send({ run_id: job.runId, status: "queued" });
//     })
//   )
// );
