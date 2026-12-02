"""统一 LLM 与服务配置（secret-free）。

历史约定：代码里到处 `from .config import ZHIZENGZENG_*, MODEL_NAME` 和
`DEEPSEEK_*`，那是比赛期"智增增聚合端点 + DeepSeek 直连"的遗留命名。
现在所有 LLM 统一走一个 OpenAI 兼容端点（如 newapi / one-api 中转），
因此这里做一层映射，保持旧导出名不变，避免改十几处 import：

- ZHIZENGZENG_API_KEY/BASE_URL/MODEL_NAME  ->  主模型（文本/识图/知识树/简报/Elite Ideas）
- DEEPSEEK_API_KEY/BASE_URL/MODEL          ->  对话/摘要/查询改写用的对话模型（可省，默认同主模型）

密钥一律放项目根 .env（已被 .gitignore 忽略）。读取顺序：
真实环境变量 > 项目根 .env > 内置默认值。
"""
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parent.parent


def _load_env_file() -> None:
    """极简 .env 解析，避免引入 python-dotenv 依赖。真实环境变量优先。"""
    env_path = PROJECT_ROOT / ".env"
    if not env_path.exists():
        return
    for raw in env_path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, value = line.partition("=")
        key = key.strip()
        value = value.strip()
        if not key:
            continue
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os_env.environ.setdefault(key, value)


# 真实环境变量应优先于 .env
import os as os_env  # noqa: E402  (下方 setdefault 需要 os)

_load_env_file()


def _pick(*names: str, default: str) -> str:
    for n in names:
        v = os_env.environ.get(n)
        if v is not None and v.strip() != "":
            return v
    return default


# ============ 主模型（OpenAI 兼容端点） ============
# 优先旧名（若还有人沿用智增增直连），否则用新的 LLM_* 名
ZHIZENGZENG_API_KEY = _pick("ZHIZENGZENG_API_KEY", "LLM_API_KEY", default="EMPTY_LLM_API_KEY")
ZHIZENGZENG_BASE_URL = _pick(
    "ZHIZENGZENG_BASE_URL", "LLM_BASE_URL", default="http://127.0.0.1:8000/v1"
)
MODEL_NAME = _pick("MODEL_NAME", "LLM_MODEL", default="EMPTY_LLM_MODEL")

# ============ 对话 / 摘要 / 查询改写模型（可省，默认同主模型） ============
DEEPSEEK_API_KEY = _pick("DEEPSEEK_API_KEY", "LLM_CHAT_API_KEY", default=ZHIZENGZENG_API_KEY)
DEEPSEEK_BASE_URL = _pick("DEEPSEEK_BASE_URL", "LLM_CHAT_BASE_URL", default=ZHIZENGZENG_BASE_URL)
DEEPSEEK_MODEL = _pick("DEEPSEEK_MODEL", "LLM_CHAT_MODEL", default=MODEL_NAME)

# ============ 落盘目录 ============
# 代码用 dirname(OUTPUT_DIR) 拼 data/handouts、data/daily_briefs，
# 因此 OUTPUT_DIR 必须是 <root>/data/processed_notes 形态（默认值即如此）。
OUTPUT_DIR = _pick("OUTPUT_DIR", default=str(PROJECT_ROOT / "data" / "processed_notes"))
UPLOAD_DIR = _pick("UPLOAD_DIR", default=str(PROJECT_ROOT / "data" / "uploads"))

# ============ 外部服务（非 LLM） ============
TRANSCRIBE_SERVER_IP = _pick("TRANSCRIBE_SERVER_IP", default="127.0.0.1")
TRANSCRIBE_SERVER_PORT = _pick("TRANSCRIBE_SERVER_PORT", default="8000")
