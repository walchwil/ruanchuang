"""All text inference is configured by the project's root .env, independently of legacy config.py."""
import os
from pathlib import Path

from dotenv import load_dotenv
from openai import OpenAI, Timeout

load_dotenv(Path(__file__).resolve().parents[1] / ".env")


def text_model(*, chat=False):
    model = (os.getenv("LLM_CHAT_MODEL") if chat else None) or os.getenv("LLM_MODEL")
    if not model: raise RuntimeError("Configure LLM_MODEL in the project root .env")
    if "qwen" in model.lower(): raise RuntimeError("Qwen is disabled for text tasks")
    return model


def create_text_client(*, chat=False, timeout=180):
    key = (os.getenv("LLM_CHAT_API_KEY") if chat else None) or os.getenv("LLM_API_KEY")
    base = (os.getenv("LLM_CHAT_BASE_URL") if chat else None) or os.getenv("LLM_BASE_URL")
    text_model(chat=chat)
    if not key or not base: raise RuntimeError("Configure LLM_API_KEY and LLM_BASE_URL in the project root .env")
    return OpenAI(api_key=key, base_url=base, timeout=Timeout(timeout, connect=10), max_retries=0)


def classroom_model():
    """Teaching and background diagnosis use the selected model, independently of PDF generation."""
    return os.getenv("LLM_CLASSROOM_MODEL") or "gpt-6.1-sol"
