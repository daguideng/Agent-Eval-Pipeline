# config.example.py
import os
from dotenv import load_dotenv

load_dotenv()

# ================= Langfuse =================
PUBLIC_KEY = os.getenv("LANGFUSE_PUBLIC_KEY")
SECRET_KEY = os.getenv("LANGFUSE_SECRET_KEY")
LANGFUSE_HOST = os.getenv("LANGFUSE_HOST", "http://localhost:3000")

# ================= 靶机 Ollama =================
OLLAMA_URL = os.getenv("OLLAMA_URL", "http://localhost:11434/api/generate")
TARGET_MODEL_NAME = os.getenv("TARGET_MODEL_NAME", "qwen2.5:3b")

# ================= 裁判 DeepSeek =================
DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY")
DEEPSEEK_API_URL = os.getenv("DEEPSEEK_API_URL", "https://api.deepseek.com/chat/completions")
JUDGE_MODEL_NAME = os.getenv("JUDGE_MODEL_NAME", "deepseek-chat")

# ================= MySQL 数据库 =================
# ⚠️ 注意：如果你用 docker-compose 启动，DB_HOST 请填 "eval-db"
# 如果你在宿主机本地测试，DB_HOST 请填 "127.0.0.1"
DB_HOST = os.getenv("DB_HOST", "127.0.0.1")
DB_USER = os.getenv("DB_USER", "your_mysql_user")
DB_PASS = os.getenv("DB_PASS", "your_mysql_password")
DB_NAME = os.getenv("DB_NAME", "ai_evaluator")

# ================= 被测 Agent 接入 =================
AGENT_MODE = os.getenv("AGENT_MODE", "local").strip().lower()   # local / http
AGENT_PROTOCOL = os.getenv("AGENT_PROTOCOL", "openai").strip().lower()
AGENT_BASE_URL = os.getenv("AGENT_BASE_URL", "").rstrip("/")
AGENT_CHAT_PATH = os.getenv("AGENT_CHAT_PATH", "/v1/chat/completions")
AGENT_HEALTH_PATH = os.getenv("AGENT_HEALTH_PATH", "/health")
AGENT_MODEL_NAME = os.getenv("AGENT_MODEL_NAME", "qwen2.5:3b")

AGENT_AUTH_TYPE = os.getenv("AGENT_AUTH_TYPE", "none")
AGENT_API_KEY = os.getenv("AGENT_API_KEY", "")
AGENT_API_KEY_HEADER = os.getenv("AGENT_API_KEY_HEADER", "X-API-Key")
AGENT_BASIC_USER = os.getenv("AGENT_BASIC_USER", "")
AGENT_BASIC_PASS = os.getenv("AGENT_BASIC_PASS", "")
AGENT_HMAC_SECRET = os.getenv("AGENT_HMAC_SECRET", "")
AGENT_MTLS_CERT = os.getenv("AGENT_MTLS_CERT", "")
AGENT_MTLS_KEY = os.getenv("AGENT_MTLS_KEY", "")
AGENT_MTLS_CA = os.getenv("AGENT_MTLS_CA", "")

AGENT_CONNECT_TIMEOUT = float(os.getenv("AGENT_CONNECT_TIMEOUT", "5"))
AGENT_READ_TIMEOUT = float(os.getenv("AGENT_READ_TIMEOUT", "120"))
AGENT_MAX_RETRIES = int(os.getenv("AGENT_MAX_RETRIES", "3"))
AGENT_RETRY_BACKOFF = float(os.getenv("AGENT_RETRY_BACKOFF", "1.0"))
AGENT_DRY_RUN = os.getenv("AGENT_DRY_RUN", "true").lower() == "true"
