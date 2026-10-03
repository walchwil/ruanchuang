"""Screenshots endpoints behind the common authenticated gateway."""
from fastapi import APIRouter
from pathlib import Path
import os
import time
import json
import glob
import asyncio
from fastapi import UploadFile, File, HTTPException, Form
from typing import Dict, Any, Optional
from skill.screenshot_analyzer import analyze_screenshot_bytes, extract_all_info_from_screenshot_bytes, analyze_screenshot_brief_association
from run.api.gateway_schemas import ScreenshotBriefAssociationRequest
from run.services.screenshot_service import process_screenshot
from run.services.learning_db import persist_user_screenshot as _persist_user_screenshot
from run.services.photo_history import generate_owned_photo, try_persist_photo_archive
from skill.daily_briefing_generator import load_daily_briefing

router = APIRouter()
project_root = str(Path(__file__).resolve().parents[2])

def _try_persist_user_screenshot_to_learning_db(
    *,
    user_id: Optional[int],
    image_path: str,
    analysis_payload: Dict[str, Any],
    screenshot_ts: int,
    source_file: Optional[str],
) -> Optional[int]:
    return _persist_user_screenshot(
        user_id=user_id,
        image_path=image_path,
        analysis_payload=analysis_payload,
        screenshot_ts=screenshot_ts,
        source_file=source_file,
        project_root=project_root,
    )


@router.post("/analyze_screenshot")
async def analyze_screenshot(file: UploadFile = File(...), user_id: Optional[int] = Form(None)):
    """上传截图 -> 与本地笔记库对比，截图保存到 images/，分析结果保存到 analysis/"""
    try:
        image_bytes = await file.read()
        return await asyncio.to_thread(process_screenshot,
            image_bytes,
            filename=file.filename,
            user_id=user_id,
            analyzer=analyze_screenshot_bytes,
            archive_suffix="analysis",
            persist_callback=_try_persist_user_screenshot_to_learning_db,
            project_root=project_root,
        )
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/extract_screenshot_info")
async def extract_screenshot_info(file: UploadFile = File(...), user_id: Optional[int] = Form(None),
                                  client_request_id: Optional[str] = Form(None), created_at: Optional[str] = Form(None)):
    """上传截图 -> 提取截图中的全部可识别信息，结果保存到 analysis/"""
    try:
        image_bytes = await file.read()
        if client_request_id is not None:
            if not created_at: raise HTTPException(422, "Photo timestamp required")
            try:
                result, archive = await asyncio.to_thread(generate_owned_photo, image_bytes,
                    filename=file.filename, user_id=user_id, identity=client_request_id, created_at=created_at,
                    analyzer=extract_all_info_from_screenshot_bytes, project_root=project_root)
            except ValueError as error:
                raise HTTPException(409 if "reused" in str(error) else 422, str(error))
            receipt = await asyncio.to_thread(try_persist_photo_archive, archive)
            return {**result, "photo_receipt": receipt, "client_request_id": client_request_id}
        return await asyncio.to_thread(process_screenshot,
            image_bytes,
            filename=file.filename,
            user_id=user_id,
            analyzer=extract_all_info_from_screenshot_bytes,
            archive_suffix="full_info",
            persist_callback=_try_persist_user_screenshot_to_learning_db,
            project_root=project_root,
        )
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/analyze_screenshot_brief_association")
async def analyze_screenshot_brief_association_api(request: ScreenshotBriefAssociationRequest):
    """读取已保存的截图提取结果，与每日简报做关联分析（不重复图片识别）"""
    try:
        data_root = os.path.join(project_root, "data", "data_screenshot")
        analysis_dir = os.path.join(data_root, "analysis")
        os.makedirs(analysis_dir, exist_ok=True)

        # 1) 解析要使用的截图提取文件
        if request.analysis_file:
            if os.path.isabs(request.analysis_file):
                source_analysis_path = request.analysis_file
            else:
                source_analysis_path = os.path.join(analysis_dir, request.analysis_file)
        else:
            candidates = glob.glob(os.path.join(analysis_dir, "*_full_info.json"))
            owned = []
            for candidate in candidates:
                try:
                    with open(candidate, encoding="utf-8") as source:
                        record = json.load(source)
                    if type(record.get("user_id")) is int and record["user_id"] == request.user_id:
                        owned.append(candidate)
                except (ValueError, OSError):
                    continue
            candidates = owned
            if not candidates:
                raise HTTPException(status_code=404, detail="未找到截图提取结果，请先调用 /extract_screenshot_info")
            source_analysis_path = max(candidates, key=os.path.getmtime)

        source_analysis_path = os.path.realpath(source_analysis_path)
        if os.path.commonpath([os.path.realpath(analysis_dir), source_analysis_path]) != os.path.realpath(analysis_dir):
            raise HTTPException(404, "Screenshot analysis not found")
        if not os.path.exists(source_analysis_path):
            raise HTTPException(status_code=404, detail=f"截图提取文件不存在: {source_analysis_path}")

        with open(source_analysis_path, "r", encoding="utf-8") as f:
            screenshot_saved = json.load(f)
        if type(screenshot_saved.get("user_id")) is not int or screenshot_saved["user_id"] != request.user_id:
            raise HTTPException(404, "Screenshot analysis not found")

        extracted_info = screenshot_saved.get("data", screenshot_saved)

        # 2) 读取对应日期的每日简报
        brief = load_daily_briefing(user_id=request.user_id, target_date=request.target_date)

        # 3) 做关联分析
        result = analyze_screenshot_brief_association(extracted_info=extracted_info, daily_brief=brief)

        # 4) 持久化关联结果
        ts = int(time.time())
        assoc_save_path = os.path.join(
            analysis_dir,
            f"{ts}_brief_assoc_user{request.user_id}_{brief.get('target_date', 'unknown')}.json",
        )
        with open(assoc_save_path, "w", encoding="utf-8") as f:
            json.dump(
                {
                    "source_analysis_file": source_analysis_path,
                    "screenshot_timestamp": screenshot_saved.get("screenshot_timestamp"),
                    "screenshot_datetime": screenshot_saved.get("screenshot_datetime"),
                    "brief_target_date": brief.get("target_date"),
                    **result,
                },
                f,
                ensure_ascii=False,
                indent=2,
            )

        result["source_analysis_file"] = source_analysis_path
        result["association_archived_at"] = assoc_save_path
        result["screenshot_timestamp"] = screenshot_saved.get("screenshot_timestamp")
        result["screenshot_datetime"] = screenshot_saved.get("screenshot_datetime")
        result["brief_target_date"] = brief.get("target_date")
        return result
    except HTTPException:
        raise
    except FileNotFoundError as e:
        raise HTTPException(status_code=404, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
