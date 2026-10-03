"""Activities endpoints behind the common authenticated gateway."""
from fastapi import APIRouter
from pathlib import Path
import os
import uuid
import shutil
from fastapi import UploadFile, File, HTTPException
from skill.meeting_transcriber import transcribe_audio_file
from skill.query_rewriter import semantic_rewrite
from skill.config import UPLOAD_DIR
from run.api.gateway_schemas import QueryRewriteRequest

router = APIRouter()
project_root = str(Path(__file__).resolve().parents[2])

@router.post("/meeting_transcribe")
async def meeting_transcribe(file: UploadFile = File(...)):
    """接收音频文件，转发到转录服务器，返回会议纪要"""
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
