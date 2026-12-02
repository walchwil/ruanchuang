# AI 问答后端实测接续

2026-11-03。用户要求启动项目，实际请求 AI 问答并确认能返回答案；指定使用 `D:/Anaconda3/envs/2026class/python.exe`，不使用项目 `.venv`。

已确认：2026class 解释器文件存在；检查时本机 8000、8001、8080 TCP 端口均未监听。阅读了启动器、鉴权与问答路由；可使用该环境运行 `python -m run.public_demo --tunnel none`，启动 Learning API 8000、应用 API 8001 和本地统一入口 8080，不开启公网隧道。没有修改业务源码或环境配置。

此前沙箱执行及审批 503 的阻塞已经解除，以下为重试后的真实结果。

2026class 缺失项目依赖，已补齐 SQLAlchemy、鉴权库、Chroma、Sentence Transformers、LangGraph 和声明的 OpenAI SDK 等；保留已有 Torch。修复 Conda certifi 缺失安装记录引发的安装问题，对齐 OpenTelemetry 版本；当前 `pip check` 无冲突。FastAPI 使用 0.122.0，兼容该环境已有其他应用的要求。

发现并修复 `DB/auth.py` 的实际兼容问题：鉴权封装原先使用 Starlette 的 `request_response`，新 FastAPI 所需的请求退出栈没有建立，业务请求报 `fastapi_inner_astack not found`。改为从 `fastapi.routing` 导入同名封装；既有 `test/check_authorization.py` 的 12 项检查全部通过。

本地服务已使用 2026class 启动并保留运行：8000 Learning API、8001 应用 API、8080 本地统一入口；未开启公网隧道。三者健康检查均 HTTP 200。真实语义编码初始化成功，CUDA、512 维。

实际问答仍不可用：独立测试账号经真实注册和 bearer 鉴权调用快速问答，耗时 1.816 秒，HTTP 200 但完成标记 0、answerStatus=pending，answer 为上游 HTTP 403 `Usage not allowed` 错误。callback 经配置的内部凭据直连应用 API，HTTP 500 / MODEL_ERROR。直接向已配置上游 Responses 端点发最小请求也返回同样 403；模型列表接口 HTTP 200 且列出配置模型 gpt-6.1-sol，因此不能将模型列表可读视为推理可用。未擅自切模型、换密钥或使用 mock 回答。

脱敏完整结果：`output/backend-qa-live-report.json`。临时探针：`.demo/qa-live-check.py`。本次虚构测试会话已通过 history/clear HTTP 200 清空，使失败输入不再自动重试；独立测试账号和虚构知识树保留供定位。未改动原用户课堂内容。

下一步：平台侧恢复该配置凭据/模型通道的实际推理使用权限后，重跑真实问答，再验证成功回执、幂等重试及历史恢复。当前不能认定是余额、凭据权限或平台策略中的哪一项；需要上游侧证据。工作区原本有大量其他改动，不要覆盖；不要输出密钥。
