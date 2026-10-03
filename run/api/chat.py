"""Chat HTTP endpoints.

This module owns request validation and response shaping.  Conversation
behavior remains in ``skill.chat_manager`` and ``skill.chat_memory``.
"""

from __future__ import annotations

from pathlib import Path
from typing import Optional

from fastapi import APIRouter, HTTPException
from pydantic import BaseModel

from skill.chat_manager import create_chat_session
from skill.chat_memory import (
    build_memory_system_prompt,
    get_default_paths,
    load_latest_summaries,
    record_exchange_and_update_summaries,
)


router = APIRouter()
PROJECT_ROOT = str(Path(__file__).resolve().parents[2])


class ChatRequest(BaseModel):
    user_id: str
    message: str
    system_prompt: Optional[str] = None


class ChatHistoryRequest(BaseModel):
    user_id: str
    limit: Optional[int] = None


@router.post("/chat")
async def chat(request: ChatRequest):
    """与 AI 对话，自动维护上下文记忆。"""
    try:
        memory_paths = get_default_paths(project_root=PROJECT_ROOT)
        seg_summaries, merged_summaries = load_latest_summaries(memory_paths, request.user_id)
        memory_prompt = build_memory_system_prompt(seg_summaries, merged_summaries)

        if request.system_prompt and memory_prompt:
            system_prompt = f"{request.system_prompt}\n\n{memory_prompt}"
        elif request.system_prompt:
            system_prompt = request.system_prompt
        else:
            system_prompt = memory_prompt or None

        chat_manager = create_chat_session(request.user_id)
        response = chat_manager.chat(
            user_message=request.message,
            system_prompt=system_prompt,
        )

        persist_info = record_exchange_and_update_summaries(
            memory_paths,
            user_id=request.user_id,
            user_message=request.message,
            assistant_message=response,
            system_prompt_used=system_prompt,
            segment_summaries_used=seg_summaries,
            merged_summaries_used=merged_summaries,
        )

        return {
            "user_id": request.user_id,
            "user_message": request.message,
            "ai_response": response,
            "memory": {
                "used": {
                    "segment_summaries": len(seg_summaries),
                    "merged_summaries": len(merged_summaries),
                },
                "written": {
                    "segment_file": persist_info.get("segment_file"),
                    "segment_summary_file": persist_info.get("segment_summary_file"),
                    "merged_summary_file": persist_info.get("merged_summary_file"),
                },
            },
            "success": True,
        }
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.post("/chat/history")
async def get_chat_history(request: ChatHistoryRequest):
    """获取用户的对话历史。"""
    try:
        chat_manager = create_chat_session(request.user_id)
        history = chat_manager.get_history(limit=request.limit)
        return {
            "user_id": request.user_id,
            "history": history,
            "total_messages": len(history),
            "success": True,
        }
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc


@router.post("/chat/clear")
async def clear_chat_history(request: ChatHistoryRequest):
    """清空用户的对话历史。"""
    try:
        chat_manager = create_chat_session(request.user_id)
        chat_manager.clear_history()
        return {"user_id": request.user_id, "message": "对话历史已清空", "success": True}
    except Exception as exc:
        raise HTTPException(status_code=500, detail=str(exc)) from exc

