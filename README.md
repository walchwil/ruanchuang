# oppo_edu_app
第十九届软件创新大赛

当前重构交付与验收边界见 [REFACTOR_DELIVERY.md](REFACTOR_DELIVERY.md)；存储部署见 [DB/README.md](DB/README.md)。

2026-10-07 PDF 长链路解耦、新 APK 与前后端兼容验收见 [PDF_WORKFLOW_DELIVERY.md](PDF_WORKFLOW_DELIVERY.md)。

跨网络 APK 体验与本机一键启动可使用 [start-demo.ps1](scripts/start-demo.ps1) 和 [build-demo-apk.ps1](scripts/build-demo-apk.ps1)。

## 项目简介
Oppo Edu App 是一个基于 AI 的智能教育辅助系统，为学习者提供全方位的知识管理和个性化学习支持。

### 技术架构与工作流程
系统采用 **FastAPI** 构建高性能 RESTful API 服务，当用户上传 PDF 学习资料时，**PyMuPDF** 快速提取文本内容，随后通过 **智增增 LLM** 进行智能解析，自动生成结构化的知识卡片（包含标题、摘要、关键词等），这些卡片通过 **Mem0** 长期记忆系统持久化存储，构建用户的个人知识图谱。在学习过程中，用户可以通过截图功能捕获屏幕内容，系统将图像编码为 base64 格式后再次调用 **智增增 API** 进行多模态分析，智能识别截图中的知识点并自动关联到已存储的笔记卡片中。

同时，系统集成 **DeepSeek** 大语言模型作为智能对话引擎，结合 Mem0 中存储的用户记忆和上下文，提供个性化的学习问答服务，所有对话历史通过 **JSON 文件系统** 分类存储。为了提供精准的内容推荐，系统使用 **Pandas** 和 **NumPy** 构建基于 Sigmoid 函数的用户行为评分模型，分析用户的点击和停留时长，然后通过 **DuckDuckGo Search** 和 **Feedparser** 从互联网和 RSS 订阅源中获取相关学习资源，实现智能推荐。此外，系统还支持会议音频转录功能，通过外部转录服务将音频文件转换为文本，便于后续的知识整理和回顾。

整个系统采用模块化设计，各技术组件无缝协作，从内容输入、智能处理、知识存储到个性化推荐，形成完整的智能学习闭环。

## 目录结构

```
.
├── data/                   # 数据存储目录
│   ├── chat_histories/     # 聊天历史记录
│   ├── data_screenshot/    # 数据截图
│   ├── meeting_data/       # 会议数据
│   ├── processed_notes/    # 处理后的笔记
│   └── test/               # 测试数据
├── mem0_use/               # Mem0 API 相关代码
├── mem0_xwj/               # 文档和示例
├── embedchain/             # 嵌入式链工具
├── evaluation/             # 评估工具
├── examples/               # 示例项目
├── mem0/                   # 核心功能模块
├── mem0-ts/                # TypeScript 版本的 Mem0
├── openmemory/             # 开放记忆模块
├── server/                 # 服务端代码
├── skill/                  # 技能模块
├── test/                   # 测试脚本
├── rec/                    # 推荐引擎
└── run/                    # 运行脚本
```

## 数据存储边界

项目按用途分开存储：

- `data/`：聊天历史、上传文件、讲义和简报等过程产物，继续使用文件存储。
- `Learning_DB-master`：用户、源文档、每日简报、复习日志和知识树提问轨迹等结构化数据。主服务通过
  `LEARNING_DB_API_BASE_URL` 调用它；本地默认 SQLite，Compose 使用 MySQL。
- `chroma_db/`：知识树 RAG 的向量索引，由 `KNOWLEDGE_TREE_CHROMA_PATH` 配置，已加入忽略列表。
- `Mem0`：长期记忆能力，作为独立服务接入，不替代关系数据库。

本地初始化关系数据库（不需要 MySQL 或 Docker）：

```bash
python DB/migrate.py
python DB/check_schema.py
```

使用 Compose 前，复制 `.env.example` 为 `.env` 并填写 `JWT_SECRET_KEY`、
`MYSQL_ROOT_PASSWORD` 和 `MYSQL_PASSWORD`。需要启用 RAG 容器依赖时，将
`compose.yaml` 中的 `INSTALL_KNOWLEDGE_TREE_DEPS` 改为 `1`；只做离线链路验证时可设置
`KNOWLEDGE_TREE_EMBEDDING_MODE=hash`。

本机服务使用 `D:\oppo_edu_app\.venv\Scripts\python.exe`，第三方依赖与 Conda base 隔离。
运行 `./scripts/setup-knowledge-tree.ps1` 默认安装 Torch 2.8.0 CUDA 12.6 版，适配本机 RTX 2070；
无 NVIDIA GPU 的机器可显式选择 `-TorchBackend cpu` 并将 `KNOWLEDGE_TREE_EMBEDDING_DEVICE` 设为 `auto` 或 `cpu`。
设备配置 `auto` 优先使用 CUDA，`cuda` 要求 GPU 可用。本机配置为 `cuda`，启动前会实际编码并打印模型设备，
可用 `./.venv/Scripts/python.exe -m knowledge_tree.check_runtime --require-cuda` 核查。
实际 API 进程也会在启动阶段检查编码及 Chroma 客户端，成功后才接收请求；首次模型和客户端创建有并发保护。
模型、安装缓存和临时文件都保存在 D 盘；安装 CUDA 版 Torch 不需要另装完整 CUDA Toolkit。

知识树问答接口 `/api/v1/qa/ask` 继续兼容原来的 `sessionId` 和 `query`，前端可以额外传入
`treeId`、`nodeId`、`nodePath`、`nodeTitle`、`userId`。服务会把提问轨迹写入
`knowledge_tree_questions`，并在响应中返回 `retrievedNodeIds`、`rewrittenQuery` 和
`retrievalLatencyMs`，便于前端定位当前节点和后续评估召回率。`deferAnalysis` 默认为 `true`，
学习分析在回答返回后异步生成，避免额外的分析模型调用阻塞课堂问答首字节。

前端请求示例：

```json
{
  "sessionId": "课堂-20260930-01",
  "userId": 7,
  "treeId": "root-概率论",
  "nodeId": "node-条件概率",
  "nodePath": ["概率论", "条件概率"],
  "nodeTitle": "条件概率",
  "query": "它为什么这样算？"
}
```

离线评估可以使用 `knowledge_tree/retrieval_metrics.py` 计算 Recall@K、MRR、平均检索耗时和
P95 检索耗时。线上每次问答已记录检索节点 ID 和 `retrievalLatencyMs`，后续可以直接沉淀标注集。

## Chat 三层记忆（/chat 接口）

`/chat` 在原有 `data/chat_histories/{user_id}_chat.json` 的基础上，新增三层文件型记忆，默认落盘到：

- `data/chat_memory/segments/`：每次对话（一问一答）原始记录
- `data/chat_memory/segment_summaries/`：每段对话的约 250 字摘要
- `data/chat_memory/merged_summaries/`：每两个 250 摘要合并得到的约 300 字摘要（按(1,2)(3,4)…成对合并）

在每次新对话前，服务会自动读取：

- `segment_summaries` 最新 2 条
- `merged_summaries` 最新 2 条

并拼接为 system prompt 前置知识，供模型参考。

### 最小自测

1) 启动服务（默认端口 8001）：

`CHAT_DISABLE_LLM=1 CHAT_MEMORY_DISABLE_LLM=1 python run/server.py`

2) 另开终端执行自测：

`python test/test_chat_memory_pipeline.py`
```

## 安装

1. 克隆项目：

```bash
git clone git@github.com:qichen012/oppo_edu_app.git
cd oppo_edu_app
```

2. 安装依赖：

```bash
pip install -r requirements.txt
```

## 使用方法

1. 启动服务：

```bash
python run/server.py
```

2. 运行测试：

```bash
pytest test/
```

## 贡献

欢迎贡献代码！请参考 [CONTRIBUTING.md](mem0_xwj/CONTRIBUTING.md) 获取更多信息。

## 许可证

本项目基于 [MIT License](mem0_xwj/LICENSE) 许可。

## 后端技术栈

Oppo Edu App 的后端采用了现代化的技术栈，专注于智能教育和知识管理：

### 核心框架
- **FastAPI**：现代化高性能 Web 框架，提供异步支持和自动 API 文档生成
- **Pydantic**：数据验证和类型提示，确保 API 输入输出的类型安全

### AI 与大语言模型
- **OpenAI API**：集成多个 LLM 服务提供商
  - **DeepSeek**：用于智能对话和上下文理解
  - **智增增 API**：用于截图分析和内容理解
- **自定义 Prompt Engineering**：优化的提示词工程，提升 AI 输出质量

### 知识管理与记忆系统
- **Mem0**：长期记忆管理系统，实现用户知识的持久化存储和检索
- **向量存储**：支持语义搜索和智能推荐

### 文档处理
- **PyMuPDF (fitz)**：高效的 PDF 文本提取和处理
- **文本解析**：自动化提取、结构化存储学习笔记

### 数据处理与推荐
- **Pandas & NumPy**：数据分析和数值计算
- **自定义推荐算法**：基于 Sigmoid 函数的用户行为评分系统
- **DuckDuckGo Search (ddgs)**：智能内容搜索
- **Feedparser**：RSS 订阅源解析和内容聚合

### 多模态分析
- **图像分析**：截图智能识别和内容提取
- **音频转录**：会议音频自动转录为文本（集成外部转录服务）

### 数据存储
- **JSON 文件系统**：轻量级数据持久化，存储用户对话历史、知识卡片和记忆数据
- **结构化存储**：分类管理聊天历史、处理笔记、用户记忆等

### API 特性
- **RESTful API**：标准化的 HTTP 接口设计
- **自动文档生成**：FastAPI 内置的 Swagger/OpenAPI 文档
- **异步处理**：支持高并发请求和长时间任务

### 开发工具
- **Git**：版本控制
- **Python 虚拟环境**：依赖隔离和环境管理

通过以上技术栈，Oppo Edu App 构建了一个智能化的教育辅助系统，能够处理 PDF 文档、图像截图、音频转录，并结合大语言模型提供个性化的学习推荐和智能对话服务。
