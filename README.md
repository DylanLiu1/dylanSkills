# dylanSkills · 文档索引

AI Agent、BDD / AI 自动化测试、AWS 认证相关的技术方案、架构设计、实现笔记与 Prompt 合集。

> **链接说明**：`HTML` 指向 GitHub Pages（浏览器直接打开）；`MD` 指向 GitHub 仓库（自动渲染为网页）。
> Pages 基址：`https://dylanliu1.github.io/dylanSkills/`

## 快速导航

[AI Agent · 设计与实现](#ai-agent--设计与实现) · [AI Agent · 可观测性与 Langfuse](#ai-agent--可观测性与-langfuse) · [AI Agent · 安全](#ai-agent--安全) · [BDD / AI 自动化测试 · 方法论与趋势](#bdd--ai-自动化测试--方法论与趋势) · [BDD · 自然语言到 Playwright 的转换链路](#bdd--自然语言到-playwright-的转换链路) · [BDD · 失败用例自修复 Agent 服务设计](#bdd--失败用例自修复-agent-服务设计) · [AWS 与认证](#aws-与认证) · [Prompt / 项目管理 / 备份](#prompt--项目管理--备份)

## AI Agent · 设计与实现

| 文档 | 类型 | 说明 |
| --- | --- | --- |
| [Agent 设计模式速查](https://github.com/DylanLiu1/dylanSkills/blob/main/AI-Agent/agent-design-patterns.md) | MD | 11 种常见模式的「核心逻辑 / 场景 / 自己实现 / LangGraph 实现」速查表，附最小代码骨架 |
| [Agent 实现精要（Python 版）](https://github.com/DylanLiu1/dylanSkills/blob/main/AI-Agent/agent-implementation-guide.md) | MD | Function Calling / ReAct / LangGraph 三层模型辨析与落地代码 |
| [AI Agent 输出评分体系 · Evaluator 指南](https://dylanliu1.github.io/dylanSkills/AI-Agent/ai-agent-evaluator-guide.html) | HTML | Evaluator 概念、设计思路与工程实现，含 LLM-as-Judge 评分模板 |
| [Guardrails 与 Observability 接入架构图](https://dylanliu1.github.io/dylanSkills/AI-Agent/Agent%E6%8A%A4%E6%A0%8F%E4%B8%8E%E5%8F%AF%E8%A7%82%E6%B5%8B%E6%80%A7%E6%9E%B6%E6%9E%84%E5%9B%BE-v2.html) | HTML | 图解护栏与可观测性在 Agent 架构中的接入位置 |

## AI Agent · 可观测性与 Langfuse

| 文档 | 类型 | 说明 |
| --- | --- | --- |
| [Agent Observability 企业级技术方案](https://dylanliu1.github.io/dylanSkills/AI-Agent/Agent%E5%8F%AF%E8%A7%82%E6%B5%8B%E6%80%A7%E4%BC%81%E4%B8%9A%E7%BA%A7%E6%8A%80%E6%9C%AF%E6%96%B9%E6%A1%88.html) | HTML | Langfuse 自托管 + OpenTelemetry GenAI 的实现方案 |
| [Observability 与 Guardrails 合版技术方案](https://dylanliu1.github.io/dylanSkills/AI-Agent/%E4%BC%81%E4%B8%9A%E7%BA%A7Agent%E5%8F%AF%E8%A7%82%E6%B5%8B%E6%80%A7%E4%B8%8E%E6%8A%A4%E6%A0%8F%E6%8A%80%E6%9C%AF%E6%96%B9%E6%A1%88-Langfuse%E8%87%AA%E6%89%98%E7%AE%A1%2BOTel%20GenAI.html) | HTML | Langfuse 自托管 + OTel GenAI 的可观测性与护栏完整方案 |
| [Langfuse 独立部署与集成实现方案](https://github.com/DylanLiu1/dylanSkills/blob/main/AI-Agent/langfuse/langfuse-observability-design.md) | MD | 部署形态、埋点术语，以及 Python / TypeScript 双侧集成代码 |
| [Agent 埋点与 Langfuse 字段映射指南](https://dylanliu1.github.io/dylanSkills/AI-Agent/langfuse/Agent%E5%9F%8B%E7%82%B9%E4%B8%8ELangfuse%E5%AD%97%E6%AE%B5%E6%98%A0%E5%B0%84%E6%8C%87%E5%8D%97.html) | HTML | Instrumentation 概念与字段映射入门 |
| [Agent 埋点与字段映射指南 v2](https://dylanliu1.github.io/dylanSkills/AI-Agent/langfuse/Agent%E5%9F%8B%E7%82%B9%E4%B8%8ELangfuse%E5%AD%97%E6%AE%B5%E6%98%A0%E5%B0%84%E6%8C%87%E5%8D%97-v2.html) | HTML | 升级版：送什么 / 送到哪 / 怎么分析 |

## AI Agent · 安全

| 文档 | 类型 | 说明 |
| --- | --- | --- |
| [AI 时代双轴安全防御与 Agent 安全设计](https://dylanliu1.github.io/dylanSkills/AI-Security/AI%E6%97%B6%E4%BB%A3%E5%8F%8C%E8%BD%B4%E5%AE%89%E5%85%A8%E9%98%B2%E5%BE%A1%E4%B8%8EAgent%E5%AE%89%E5%85%A8%E8%AE%BE%E8%AE%A1%E6%96%B9%E6%A1%88.html) | HTML | Cyber Security × Agent Guardrails / Observability / Sandbox 双轴防御 |

## BDD / AI 自动化测试 · 方法论与趋势

| 文档 | 类型 | 说明 |
| --- | --- | --- |
| [2026 自动化测试行业趋势与主流框架全景](https://dylanliu1.github.io/dylanSkills/BDD/AI%E8%87%AA%E5%8A%A8%E5%8C%96%E6%B5%8B%E8%AF%95%E8%B6%8B%E5%8A%BF.html) | HTML | 行业趋势、主流框架与方法论总览 |
| [AI 时代自动化测试方法论](https://github.com/DylanLiu1/dylanSkills/blob/main/BDD/AI%E6%97%B6%E4%BB%A3%E8%87%AA%E5%8A%A8%E5%8C%96%E6%B5%8B%E8%AF%95%E6%96%B9%E6%B3%95%E8%AE%BA.md) | MD | BDD 的定位演进，以及意图驱动测试、多智能体 QA、视觉驱动测试等前沿方法 |
| [BDD 架构设想](https://github.com/DylanLiu1/dylanSkills/blob/main/BDD/Bdd%E6%9E%B6%E6%9E%84%E8%AE%BE%E6%83%B3.md) | MD | 低代码 + AI + BDD + Jira 的测试中台全流程设想，browser-use 作为自愈补位 |

## BDD · 自然语言到 Playwright 的转换链路

| 文档 | 类型 | 说明 |
| --- | --- | --- |
| [自然语言驱动的 AI 转换架构](https://github.com/DylanLiu1/dylanSkills/blob/main/BDD/%E8%87%AA%E7%84%B6%E8%AF%AD%E8%A8%80%E9%A9%B1%E5%8A%A8%E7%9A%84%E8%87%AA%E5%8A%A8%E5%8C%96%E6%B5%8B%E8%AF%95%20AI%20%E8%BD%AC%E6%8D%A2%E6%9E%B6%E6%9E%84.md) | MD | 自然语言 → Gherkin → JSON DSL → Playwright 的分层解耦架构总览 |
| [Gherkin → JSON DSL → Playwright 全链路方案](https://github.com/DylanLiu1/dylanSkills/blob/main/BDD/Gherkin%20%E2%86%92%20%E8%87%AA%E5%AE%9A%E4%B9%89JSON%20DSL%20%E2%86%92%20Playwright%20%E5%85%A8%E9%93%BE%E8%B7%AFAI%E8%BD%AC%E6%8D%A2%E6%96%B9%E6%A1%88.md) | MD | AI 只做语义转换，定位器只来自元素知识库，解决语义鸿沟与转换可控性 |
| [Gherkin 标准解析底座选型](https://github.com/DylanLiu1/dylanSkills/blob/main/BDD/BddDesignDiagram-gherkin.md) | MD | gherkin-official 作为标准 Gherkin → AST 解析器的选型说明 |
| [AST → DSL 转换规则设计](https://github.com/DylanLiu1/dylanSkills/blob/main/BDD/BddDesignDiagramRemarks.md) | MD | 为何先转 AST 再转 DSL；动作映射 / 语义匹配 / AI 兜底 / 校验四层规则 |
| [元素知识库与 AST→SDL 架构设计](https://github.com/DylanLiu1/dylanSkills/blob/main/BDD/Solution/%E5%85%83%E7%B4%A0%E7%9F%A5%E8%AF%86%E5%BA%93%E4%B8%8E%20AST%E2%86%92SDL%20%E8%BD%AC%E6%8D%A2%E6%9E%B6%E6%9E%84%E8%AE%BE%E8%AE%A1.md) | MD | PostgreSQL + pgvector 元素知识库，L1 规则 → L2 检索 → L3 LLM 三级决策 |

## BDD · 失败用例自修复 Agent 服务设计

| 文档 | 类型 | 说明 |
| --- | --- | --- |
| [Easy Test Agent 主 Agent 落地方案](https://github.com/DylanLiu1/dylanSkills/blob/main/BDD/failed-%20cases-%20repair/main-agent-design.md) | MD | 方案 B 企业级：双通道路由、Tool Registry、State 与 Audit |
| [Easy Test Agent 主 Agent 方案（另一版本）](https://github.com/DylanLiu1/dylanSkills/blob/main/BDD/main-agent/main-agent-design.md) | MD | 同主题的另一份版本，可与上篇对照阅读 |
| [Test Case 自动修复 Agent 两层循环设计](https://github.com/DylanLiu1/dylanSkills/blob/main/BDD/failed-%20cases-%20repair/testcase-auto-repair-agent-design.md) | MD | 外层 Case Loop + 内层 Reflection，runner agent 作为 Evaluator |
| [Agent Runner 服务设计](https://github.com/DylanLiu1/dylanSkills/blob/main/BDD/failed-%20cases-%20repair/agent-runner-design.md) | MD | 共仓库复用 runner-core + Python Agent 跨语言 HTTP 集成 |

## AWS 与认证

| 文档 | 类型 | 说明 |
| --- | --- | --- |
| [AWS Bedrock 企业级解决方案全景指南](https://dylanliu1.github.io/dylanSkills/AWS%20AI%20Solution/AWS%20Bedrock%20%E4%BC%81%E4%B8%9A%E7%BA%A7%E8%A7%A3%E5%86%B3%E6%96%B9%E6%A1%88%E5%85%A8%E6%99%AF%E6%8C%87%E5%8D%97.html) | HTML | Bedrock 企业级方案全景 |
| [AWS AIP-C01 速学指南（网页版）](https://dylanliu1.github.io/dylanSkills/AWS%20AIP/AWS%20AIP-C01%20%E9%80%9F%E5%AD%A6%E6%8C%87%E5%8D%97%20%28%E4%B8%AD%E8%8B%B1%E5%8F%8C%E8%AF%AD%29.html) | HTML | 中英双语，基于 107 道真题 + 架构师视角补充，含应试信号与速查表 |
| [AWS AIP-C01 速学指南（Markdown）](https://github.com/DylanLiu1/dylanSkills/blob/main/AWS%20AIP/AWS%20AIP-C01%20%E9%80%9F%E5%AD%A6%E6%8C%87%E5%8D%97%20%28%E4%B8%AD%E8%8B%B1%E5%8F%8C%E8%AF%AD%29.md) | MD | 同上的 Markdown 源文件：考试概览、五大领域、核心知识点、逐题速查 |

## Prompt / 项目管理 / 备份

| 文档 | 类型 | 说明 |
| --- | --- | --- |
| [多项目开发计划规划](https://github.com/DylanLiu1/dylanSkills/blob/main/ProjectManagement/delivery-orchestration.md) | MD | 确定程度 → 优先级 → 排期 → 环境分配 → 提测就绪的四表法 Skill |
| [Playwright 手动用例转自动化 Prompt](https://github.com/DylanLiu1/dylanSkills/blob/main/Backup/prompt.md) | MD | 中英双语生产级增强版：语义拆解 → 定位推理 → 架构设计 → 代码生成 → 自检 |
| [Functional Spec 生成 HTML Prompt 三版汇总](https://github.com/DylanLiu1/dylanSkills/blob/main/Backup/html.md) | MD | 基础版 / 生产稳定版 / 极简快速版三种 System Prompt |
| [库存系统功能规格说明书](https://dylanliu1.github.io/dylanSkills/Backup/test.html) | HTML | 单文件 HTML 功能规格说明书生成示例 |
| [早期链接收藏](https://github.com/DylanLiu1/dylanSkills/blob/main/Backup/README.md) | MD | superpowers / anthropics skills 参考链接 |

---

共收录 30 份文档。`.html` 网页保存时的附属资源目录（如 `*_files/`）未列入本索引。
