import bcrypt
import hashlib
import os
from jose import jwt
from datetime import datetime, timedelta

_environment = os.getenv("ENVIRONMENT", "development").lower()
SECRET_KEY = os.getenv("JWT_SECRET_KEY") or os.getenv("SECRET_KEY")
if not SECRET_KEY:
    if _environment in {"production", "prod", "docker"}:
        raise RuntimeError("JWT_SECRET_KEY must be configured outside development")
    # 本地开发允许稳定的非生产密钥，避免每次进程重启都使开发 token 失效。
    # 生产/Compose 环境会在上面的分支强制要求 JWT_SECRET_KEY。
    SECRET_KEY = hashlib.sha256(
        f"{os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))}:development".encode("utf-8")
    ).hexdigest()
ALGORITHM = "HS256"
ACCESS_TOKEN_EXPIRE_MINUTES = 60 * 24 * 7  # 7天过期

def get_password_hash(password: str) -> str:
    sha256_pwd = hashlib.sha256(password.encode('utf-8')).hexdigest()
    salt = bcrypt.gensalt()
    hashed_password = bcrypt.hashpw(sha256_pwd.encode('utf-8'), salt)
    return hashed_password.decode('utf-8')

def verify_password(plain_password: str, hashed_password: str) -> bool:
    try:
        sha256_pwd = hashlib.sha256(plain_password.encode('utf-8')).hexdigest()
        return bcrypt.checkpw(sha256_pwd.encode('utf-8'), hashed_password.encode('utf-8'))
    except Exception:
        return False

def create_access_token(data: dict):
    to_encode = data.copy()
    expire = datetime.utcnow() + timedelta(minutes=ACCESS_TOKEN_EXPIRE_MINUTES)
    to_encode.update({"exp": expire})
    encoded_jwt = jwt.encode(to_encode, SECRET_KEY, algorithm=ALGORITHM)
    return encoded_jwt
