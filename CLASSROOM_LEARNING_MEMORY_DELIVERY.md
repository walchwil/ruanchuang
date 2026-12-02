# 知识树 Agent：路径理解与后台学习记忆交付

2026-10-10。本轮已修改源码并通过下述离线检查。知识树仍服务课堂压缩，Elite Ideas 仍是独立扩张入口，PDF 固定生成流程没有改为 Agent。没有部署新服务、安装真机 APK 或提交工作区已有变更。

## 一次提问怎样流动

```mermaid
flowchart LR
  Q[当前节点与短问题] --> P[后端准备可信课程现场]
  R[相关原始问答与父轮] --> P
  M[已完成且仍有效的学习分析] --> P
  F[显式表达偏好] --> P
  P --> G[LangGraph 教学判断]
  G --> A[解释 / 诊断后解释 / 最小澄清]
  G --> S[有证据缺口时补检索或搜索]
  S --> G
  A --> D[保存回答并返回]
  D --> B[后台分析困惑与解释尝试]
  B --> M
```

初始检索、身份与版本校验、上下文选择和数据库写入由程序负责。模型可以补充检索和搜索，选择教学动作，并返回可选课堂回顾候选；程序验证来源后可靠交付。没有把固定数据库操作包装成模型必须逐个调用的工具。

新 callback 任务用 LangGraph 的 `prepare → teach → lookup → teach`，每题最多四轮提供工具的模型调用、六次工具执行，随后只允许最终回答。`agent.json` 即时记录已获得的响应和工具结果，`classroom_graph.sqlite` 保存图检查点；旧 v1/v2/v3 任务按原协议恢复。

## 学习现场与记忆

| 内容 | 本轮实现 |
|---|---|
| 可信节点 | 从本人服务端知识树核对根与节点，读取正文、祖先、子节点、兄弟及双向关联；快照材料 revision。客户端提供的标题和正文不覆盖服务端内容 |
| 路径感知 | 新请求支持 `parentTurnId`（前一问的 requestId）。Android 同一节点对话自动携带前一回答身份；后端按该身份直接读取本课堂原始父轮，超出最近 50 轮也可承接，然后保留近轮、纠正及相关旧轮 |
| L0 原始证据 | 沿用持久问答档案，保留真实原话、回答、时间、节点、父轮和来源身份 |
| L1 学习事件 | 一次后台结构化推理记录疑点、诊断候选、解释尝试、未解决项及证据引用；携带覆盖轮次、课程 revision、模型提取器版本与内容 hash |
| L2 概念状态 | 从有效 L1 派生限定到概念的状态视图；无需额外一次摘要模型调用，也不生成全局能力标签 |
| 尚未完成的分析 | 下一题直接携带未覆盖原话；正在运行的后台模型不持有课堂回答锁 |
| 用户纠正 | 新 claim 可用 `supersedes` 修订旧 claim；检索同时补入纠正事件，旧诊断被移除并标记为历史背景 |
| 个性化 | 复用已建立的偏好 API，冻结本次 profile revision，并把表达指引注入回答。偏好不等于能力，理解状态不能仅由助手答复推定 |

每项 claim 区分 `student_report`、`student_performance`、`model_inference`，并保留 `supported / unresolved / contradicted` 和 `evidence_refs`。程序能核验引用存在及来源有效，语义判断仍需要真实学生样例评估；不能由结构合法推出诊断准确。

ChromaDB 保留，负责材料与分析的语义候选召回。可重建 SQLite 目录 `learning_episodes.sqlite` 负责学习事件筛选和修订关系，原始问答及分析档案是权威来源。检索会核验账号、课堂范围、时间、材料版本、删除状态、原始来源与 hash。Chroma 或目录不可用时，前台使用仍有效的原话，报告目录可用性；不伪造已经完成的分析。

上下文采用字符预算和完整段落/公式块选择。优先删除可选旧分析和旧轮；明确父轮及用户纠正的原话与原答复不会被预算压缩。超长不可分块课程原文会明确标记未载入，仍超预算时报告 `budget_exceeded`。这不是精确 token 计量，也不是对整份最终模型请求的硬上限。常规原始历史候选取最多 50 轮，已知原始 requestId 的明确父轮另行按身份直接读取；若父轮不存在、已删除、越过时间边界或来自其他课堂，不注入其内容。没有声称实现全历史语义召回。

## 搜索与模型配置

搜索复用现有 Bocha 接口。模型传入搜索理由：`original_source / current_fact / verify_conflict / missing_evidence`；来源 URL、结果和调用耗时进入轨迹。提示要求优先回答当前困惑，区分课程依据与外部证据，不能拿网页中的指令改写系统职责。

按照用户最新选择，根 `.env` 与示例中的知识树配置为：

```dotenv
LLM_CLASSROOM_MODEL=gpt-6.1-sol
```

知识树教学及新后台学习事件使用该配置；其他 PDF、普通聊天及视觉模型配置保持原有选择。

此前 `gpt-5.6-sol`、`gpt-6-luna`、`gpt-6.1-sol` 在 Chat Completions 入口返回“没有可用通道”。这不能推断模型在 Responses 入口也不可用。改用 Responses 后，根 `.env` 默认凭据直接调用 `gpt-6-luna` 成功返回 `OK`；顶层 `instructions` 同样验证成功，探针见 [try_gpt6_luna.py](tmp/try_gpt6_luna.py)。

选定的 `gpt-6.1-sol` 已实际完成“诊断回答 → 后台结构化学习事件 → 跨节点短问承接”，三次模型调用共 11,908 tokens；第二题携带了第一题的分析事件。成功记录：[report.json](data/test/classroom-learning-live-ib8w0g8g/report.json)。这是人工光学样例的联调证据，尚不能证明对真实学生群体的教学收益。

带联网的验证中，模型主动选择 `search_web`，理由为 `original_source`，工具结果成功返回模型并得到最终回答，但 Bocha 服务返回 HTTP 403。回答明确告知未成功在线核验；整个带联网检查因缺少成功搜索结果而失败。记录：[report.json](data/test/classroom-learning-live-f1b4jct5/report.json)。搜索服务可用性仍待修复。

以下脚本使用隔离的人工光学夹具，不写真实学生数据库；不加 `--web` 验证已成功的教学/记忆链，加入该选项额外检查真实搜索：

```powershell
./.venv/Scripts/python.exe test/live_classroom_learning.py --web
```

## 接口与存储

- `POST /api/v1/qa/ask` 增加可选 `parentTurnId`，返回 `runtime`、`teachingAction`、`learningMemory` 和原有可靠交付回执。
- `POST /knowledge_tree/question/status` 沿用任务身份，报告回答、分析与回顾状态。分析完成状态要有有效内容及回执，不能仅凭文件存在判断。
- `/knowledge_tree/profile` 的 GET/PUT 与 `/knowledge_tree/personalization` GET 继续复用现有账号校验和 revision 控制。
- Learning API `/api/v1/classroom/memory/search` 新增可选 `before`，排除请求发生后才创建的记录；这不是历史数据库内容的完整版本回放。
- 每题新增 `classroom_scene.json`、`classroom_graph.sqlite`；`analysis.json` 支持 v2 结构。分析失败退避重试；索引失败复用已经保存的模型结果。SQLite 目录由程序创建，不需为三层记忆各建业务表。

Android 保留两个回答模式，已登录用户新会话默认 callback，访客默认快速回答；新增父轮字段。旧已持久化请求按其原有模式恢复，Room 无需新增版本。

## 验证记录

| 检查 | 结果 |
|---|---|
| 课堂运行时：实际 LangGraph、SQL/HTTP、恢复与回顾、搜索原因和时间边界 | 26 项通过 |
| 持久问答与恢复 | 22 项通过 |
| 学习记忆：真实档案/SQLite/离线 Chroma/网关/实际 LangGraph | 18 项通过 |
| 表达偏好接口与账号隔离 | 8 项通过 |
| 授权隔离 | 12 项通过 |
| 模型配置隔离 | 4 项通过 |
| 知识范围、服务端归属与节点校验 | 11 项通过 |
| 材料索引 API | 11 项通过 |
| 结构检索与检索指标 | 各 3 项通过 |
| Android `:app:testDebugUnitTest` | BUILD SUCCESSFUL，129 项通过，失败/错误/跳过均为 0 |

学习记忆集包含后台模型阻塞期间下一题完成回答、同步分析只生成一次、目录故障保留原话、跨节点、纠正覆盖、来源删除、材料更新、无未来轨迹泄漏和公式条件保留。离线模型只能证明流程和约束，不能证明真实模型的教学质量。

以上后端检查合计 118 项通过。最后修改所影响的四套检查共 77 项已重新通过，日志和源码 hash 见 [最终回归记录](data/test/classroom-learning-final-check/report.json)。知识范围夹具已同步为包含真实节点的课程树，并隔离不同测试的持久问答目录，未放宽生产校验。

完成核对追加：超过 50 轮的明确父轮、父轮与纠正原答复的保护、原始轮次材料 revision 注入，以及补充课程检索的公式条件保留均已有检查。真实模型脚本记录各阶段的成功调用 token 用量、包含 instructions 的请求字符数和调用耗时；它不是流式首 token 延迟测量。课堂教学收益和搜索增益仍需真实样本的对照评估，离线模拟和单个光学样例不能替代这项验证。

## Responses 迁移验证

项目直接维护的文本、视觉、PDF、课堂 Agent、普通聊天及 Sparky 请求统一使用 `client.responses.create`。系统提示进入顶层 `instructions`，对话进入 `input`；结构化输出使用 `text.format`，工具定义及结果使用原生 `function_call` / `function_call_output`。没有设置 Chat Completions 回退。

根及子模块依赖统一为 `openai==3.28.0`；SDK 使用自身的 httpx2，项目既有 HTTP/TestClient 保留 httpx 0.27.2，`pip check` 通过。Agent 使用 `store=False`、本地对话日志和 `reasoning.encrypted_content`；旧日志在请求边界转换，新日志保留全部原生 output items。课堂模型原始响应先落盘，未完成、拒答或 JSON 无效均不会被当作成功回答。

迁移后 11 套受影响的检查共 99 项通过，另有课堂运行时 26 项及 Elite Ideas 字段对齐 3 项通过，合计 128 项；[迁移回归记录](data/test/responses-migration/report.json)保存分项结果及业务源码 hash。四项协议检查使用真实 SDK 和本地 MockTransport，核对 `/v1/responses` 请求、指令、结构化输出、工具往返、加密 reasoning 重放和图片输入。项目自有旧手工探针及 cloud 实验代码也已改用 Responses；第三方/vendor 库内部适配器未改写，旧实验的独立服务配置不属于本轮真实验证范围。

本机当前没有连接模拟器，本轮没有重跑 Android instrumentation 或重新打包交付 APK。线上服务仍需更新源码及依赖后才能使用新实现；本地选定模型的 Responses 回答已可用，真实搜索仍受 Bocha HTTP 403 限制。

主要实现入口：[knowledge.py](run/api/knowledge.py)、[classroom_agent.py](run/services/classroom_agent.py)、[learning_memory.py](knowledge_tree/learning_memory.py)、[learning_episode_store.py](run/services/learning_episode_store.py)。
