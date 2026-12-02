# Sparky Link 后端 Agent 交付

> 最新迭代已增加夜间预发现、关联缓存与入口快路由，详见 [夜间缓存交付](SPARKY_CACHE_DELIVERY.md)。本文件保留基础 Agent/检索说明与首次测量。

2026-10-10。本轮升级的是 Sparky Link 关联发现链路。课堂知识以最新每日简报为主，Elite Ideas 为辅；关联目标仍是帮助初学者从具体知识获得可迁移的高阶思想。前端页面、交互及网络响应字段未改动。PDF 上传后的固定产物流程保持原有实现。

## 已接入的执行链

```mermaid
flowchart TD
    A[固定所选课外日期的截图提取内容] --> B[所选课内日期：最新简报＋辅助 Elite Ideas]
    B --> W[Worker：发现具体的共同思想]
    W --> C[Critic：轻量独立评判]
    C -->|信息足够且加权分数大于90| F[短摘要＋分段正文]
    C -->|未通过且还有预算| P[Planner：搜索／补读／停止]
    P -->|搜索本人其他日期材料| S[BM25＋BGE＋RRF，可选重排]
    P -->|补充已有内容| R[截图提取内容／简报／Elite 案例文本]
    S -->|有新材料| W
    R -->|有新材料| W
    S -->|首次无结果| P
    P -->|停止| E[交付有限范围结论]
```

选对材料时 Worker → Critic → 交付即可，不枚举历史库、不在该请求中加载检索模型。课外日期始终固定，历史扩展只改变参考的课内来源；最终正文简短标注实际采用的其他日期与标题。内部来源日期由程序读取，模型不能自行改写。

Worker 保留原提示词的任务、两段正文以及“课外要点 → 课内要点 → 关联 → 轻量练习”结构，取消强制凑五条及长篇字数要求。可以运用领域知识提出输入未直接命名的 meta idea；不虚构输入事实。无需主张证据账本、PDF 原文回查，也没有修改表达的 Agent 分支。

## 评分与终止

| 项目 | 实现 |
| --- | --- |
| 自然度 | 40%，对应具体，避免万能概念 |
| 迁移价值 | 40%，相对初学者衡量启发，不要求论文创新 |
| 合理性 | 20%，避免明显曲解与过度推广 |
| 通过条件 | 程序计算加权总分，严格 `>90`，且 `information_sufficient=true` |
| 信息不足 | Critic 必须给具体缺口；领域不同、没有逐句证明不是不足理由 |
| 默认预算 | 最多3轮 Worker、3次工具、8次逻辑模型调用、150秒 |
| 上下文 | 材料包42000字符；字符约束不等于 token 计量，真实 provider usage 另存 |
| 防循环 | 重复查询、重复补读、无新上下文、两次检索无进展、各项预算均能终止 |

只展示通过的候选，最多择优两条。评分是模型评判信号，尚未经人工标注校准，不能当作正确概率。没有合格关联时输出有限范围的未发现；检索故障或预算耗尽时标记尚未确定，不伪装成“全部材料没有关联”。非法模型字段、未知材料 ID、漏评候选会拒绝发布，生成接口维持错误响应；同请求重试可恢复检查点。

LangGraph 使用 SQLite 检查点；模型调用回执避免恢复时重复已完成推理，每个失败调用最多两次尝试。相同 `client_request_id` 返回不可变历史结果，新请求读取当前材料；不再使用掩盖简报更新的日期对结果缓存。

## 展示契约与长度

旧接口 `/generate_sparklink_brief` 仍返回 `posterior_insight`、`key_concepts`；带请求身份时继续返回原有 `id` 和 `created_at`。Android 正文解析依赖 `##` 标题，实际并没有强制字数 Schema。

因此后端约束：摘要建议60～100字，正文约300～450字；各段提示上限70、90、300、60字。程序兜底摘要不超过160字符，正文各段上限100、120、400、100字符，加标题与跨日来源说明约950字符以内。优先保留完整句子。关联与启发占主体，差异只为避免误解简短点到，摘要从共同思想开始。

四个标题保持：`课外信息要点`、`课内简报要点`、`关联点列表`、`建议的复习/练习路径`。内部评分、推理轨迹、搜索操作不塞进用户正文。

## 检索与冷启动

搜索通过分页的本人当前材料接口获取最新简报、Elite 文本和独立课堂回顾，排除以前的 Sparky 输出。简报关联知识卡的最新内容复用已有读取逻辑。Elite 日期默认上海时区以匹配手机当地日历；简报保留既有归档日期语义。

正文全文按段落切片（默认900字符、重叠160），避免只索引开头。中文双字词与英文术语进入 BM25Plus；真实 BGE 向量与词法排序经 RRF 融合，候选可用 CrossEncoder 重排，并扩展命中片段周围的上下文。每日简报优先进入模型材料包。检索相关性只是候选筛选，最终思想质量仍交给 Worker/Critic。

向量缓存按用户、模型空间、材料版本及片段内容分隔；新运行刷新当前材料，更新和删除不会被旧向量复活。短请求不把整个库发送给大模型，截图去除重复布局信息，选中材料按预算装包，缺口驱动补读。

| 冷启动情况 | 行为 |
| --- | --- |
| 所选材料已有自然关联 | 两次推理完成；无需该请求启动搜索 |
| 选定课内日期无材料，但有历史材料 | 保持课外截图，允许搜索其他日期 |
| 全库没有课堂材料 | 不做模型推理，给当前范围的说明 |
| 首次准备语义模型 | 请求不下载权重；服务启动后台预热本地权重 |
| 本地权重缺失 | 可退化为 BM25，并在诊断中明确标记语义能力缺失 |
| 搜索/读取故障 | 结果标记未确定，保留失败类别 |

当前检索会在每次需要搜索的新运行中获取本人当前完整文本库一次，上限10000个来源、50000个片段；向量可复用，BM25 索引在运行中构建。适合现阶段个人材料规模，但不是大规模常驻索引。扩大规模时应先测 SQL/HTTP 文本搬运与索引开销，再采用持久全文/向量索引及增量同步。本地模型加载和单批推理不能被时间预算强行中断，150秒是尽力执行的链路预算，并非硬实时保证。

## 配置与运行

依赖保留 Pydantic 2.9.2，使用已验证兼容的 LangGraph 0.6.11、langchain-core 0.3.83、checkpoint 2.1.2、sqlite checkpoint 2.0.11、prebuilt 0.6.5、langsmith 0.3.45、rank-bm25 0.2.2；见根目录 requirements.txt。

```powershell
.venv/Scripts/python.exe -m pip install -r requirements.txt
# 只验证已经准备好的本地权重，不联网下载：
.venv/Scripts/python.exe scripts/setup_sparky_search.py
# 部署准备阶段下载，需要明确提供此参数：
.venv/Scripts/python.exe scripts/setup_sparky_search.py --download
# 如需要升级多语种召回及重排，先准备再在 .env 启用：
.venv/Scripts/python.exe scripts/setup_sparky_search.py --download --embedding-model BAAI/bge-m3 --rerank-model BAAI/bge-reranker-v2-m3
```

根目录 `.env.example` 给出预算、预热及模型选项；生产服务启动前复制所需项到实际环境。BGE-small 已用本机真实权重验证；BGE-M3 及真实 reranker 权重本轮未下载验证。检索默认复用现有设备选择配置。

新增认证接口（按现有服务路由前缀访问）：`GET /sparky-search/health` 查看预热、降级状态；`GET /sparky-link-agent/{client_request_id}?user_id=...` 查看本人结果的内部来源、评分、工具轨迹和实际 usage。Learning_DB 内部新增 `/api/v1/sparky/sources` 分页接口。运行状态和派生缓存已加入 gitignore。

## 验证与评测

```powershell
.venv/Scripts/python.exe test/check_sparky_agent.py
.venv/Scripts/python.exe test/check_sparky_search.py
.venv/Scripts/python.exe test/check_sparky_sources.py
.venv/Scripts/python.exe test/check_sparky_brief_inputs.py
.venv/Scripts/python.exe test/check_sparky_generation_history.py
.venv/Scripts/python.exe test/check_recommendation_sparky.py
# 默认 mock；--live 使用根 .env 配置的真实文本模型，只发送合成材料：
.venv/Scripts/python.exe scripts/evaluate_sparky_agent.py --live --output outputs/sparky-agent-validation/lstm-live.json
.venv/Scripts/python.exe scripts/benchmark_sparky_search.py --mode bm25 --distractors 100 --output outputs/sparky-agent-validation/bm25.json
.venv/Scripts/python.exe scripts/benchmark_sparky_search.py --mode hybrid --distractors 100 --output outputs/sparky-agent-validation/hybrid.json
```

控制测试覆盖严格90分边界、信息不足、跨日来源、空库、读写更新、账号隔离、重试、故障、重复搜索、空查询改写、最后一次工具后的评判、部分候选通过和短正文标题兼容。PDF 打开被测试明确禁用，证明此生成链路不依赖回查原文。

本轮上述六个测试脚本共37项通过；相关模块编译、依赖兼容检查及本轮已跟踪文件的差异空白检查通过。本地 BGE 预热验证返回 ready。全工作区存在其他既有文件的空白警告，本轮未修改那些文件。

2026-10-10 单机合成检索评测：110个来源、7个查询、35次热测量、K=5。

| 模式 | Recall@5 | MRR | nDCG@5 | 热p50 | 热p95 | 冷启动 |
| --- | --- | --- | --- | --- | --- | --- |
| BM25 | 1.00 | 1.00 | 1.00 | 2.02ms | 3.96ms | 14.86ms |
| BM25＋BGE-small＋RRF | 1.00 | 1.00 | 0.9825 | 9.01ms | 16.17ms | 24.15s |

这些合成题偏简单，不能说明混合检索优于 BM25，更不能视为生产召回或 SOTA 证明。时延只包含本地索引/检索，不含 SQL、HTTP 和文本生成。脚本支持 `--dataset` 替换人工标注集、`--mode rerank` 以及重复测量。

真实模型合成 LSTM/Gated Attention 冒烟测量：一次重跑14.42秒、两次模型调用、零工具调用、零历史读取；封面92字符、正文446字符；provider 返回总 token 4430。模型 Critic 加权96.8分仅记录自身判断，并非人工正确性认证。下一阶段需要真实授权样本上的人工启发价值标注、误关联率、跨领域召回及端到端时延评估。

主要实现入口：`skill/sparklink_brief_generator.py`；运行图、提示词、检索分别在 `run/services/sparky_agent.py`、`sparky_prompts.py`、`sparky_search.py`。本轮没有提交代码，也没有覆盖工作区其他既有修改。
