"""Activities endpoints behind the common authenticated gateway."""
from fastapi import APIRouter
from pathlib import Path
import asyncio
import os
import uuid
import shutil
from fastapi import UploadFile, File, Form, HTTPException
from typing import Optional
from skill.meeting_transcriber import transcribe_audio_file
from skill.query_rewriter import semantic_rewrite
from skill.config import UPLOAD_DIR
from run.api.gateway_schemas import QueryRewriteRequest
from run.services.meeting_transcriptions import transcribe_owned_audio

router = APIRouter()
project_root = str(Path(__file__).resolve().parents[2])

@router.post("/meeting_transcribe")
async def meeting_transcribe(file: UploadFile = File(...), user_id: Optional[int] = Form(None, ge=1),
    client_request_id: Optional[str] = Form(None, min_length=1, max_length=64, pattern=r"^[A-Za-z0-9_-]+$"),
    duration: int = Form(0, ge=0, le=2147483647), course_name: str = Form("", max_length=255)):
    """接收音频文件，转发到转录服务器，返回会议纪要"""
    if client_request_id is not None:
        if user_id is None: raise HTTPException(422, "Audio account is required")
        try:
            return await asyncio.to_thread(transcribe_owned_audio, file.file, file.filename, user_id,
                client_request_id, project_root, transcribe_audio_file, duration, course_name)
        except HTTPException:
            raise
        except ValueError as error:
            raise HTTPException(409, str(error)) from error
        except Exception as error:
            raise HTTPException(503, "Audio transcription unavailable; accepted input retained") from error
    return await asyncio.to_thread(_transcribe_temporary, file)


def _transcribe_temporary(file):
    # 临时保存上传的音频文件
    temp_audio_path = os.path.join(UPLOAD_DIR, f"temp_audio_{uuid.uuid4().hex}_{os.path.basename((file.filename or 'audio').replace(chr(92), '/'))}")

    try:
        # 保存上传的音频文件
        with open(temp_audio_path, "wb") as buffer:
            shutil.copyfileobj(file.file, buffer)

        # 调用 skill 模块处理转录
        result = transcribe_audio_file(temp_audio_path)
        return result

    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        # 清理临时文件
        if os.path.exists(temp_audio_path):
            try:
                os.remove(temp_audio_path)
            except:
                pass


@router.post("/query_rewrite")
async def query_rewrite(request: QueryRewriteRequest):
    """对用户查询进行语义重写，融合上下文信息"""
    try:
        rewritten_query = semantic_rewrite(request.history, request.current_query)
        return {
            "original_query": request.current_query,
            "rewritten_query": rewritten_query,
            "success": True
        }
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
