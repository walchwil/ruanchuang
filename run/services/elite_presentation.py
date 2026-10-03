"""Elite archive presentation, image boundaries and legacy derivative regeneration."""
import base64
import os
import json
from pathlib import Path
from datetime import datetime
from typing import Any
from fastapi import HTTPException
from run.services.elite_history import owned_filename, scope_payload
from run.services.elite_ideas_persistence import _try_persist_elite_ideas_file_to_learning_db

project_root = str(Path(__file__).resolve().parents[2])
ELITE_IDEAS_DIR = os.path.join(project_root, "data", "elite_ideas")
ELITE_IDEAS_IMAGE_DIR = os.path.join(ELITE_IDEAS_DIR, "images")

def _elite_ideas_image_url(image_path: Any) -> str:
    """将落盘 image_path 转为可访问的 URL 路径。

    约束：只允许访问 data/elite_ideas/images 目录下的文件，防止路径穿越。
    返回值为相对 URL（以 / 开头），前端可用当前 origin 拼接。
    """

    if not isinstance(image_path, str):
        return ""

    raw = image_path.strip()
    if not raw:
        return ""

    # 将落盘路径解析为绝对路径（兼容：相对/绝对/不同分隔符）
    if os.path.isabs(raw):
        abs_path = os.path.abspath(raw)
    else:
        abs_path = os.path.abspath(os.path.join(project_root, raw.replace("/", os.sep)))

    base_dir = os.path.abspath(ELITE_IDEAS_IMAGE_DIR)
    try:
        # commonpath 可抵御 ../ 路径穿越
        if os.path.commonpath([base_dir, abs_path]) != base_dir:
            # 兼容：历史缓存可能只存了文件名或其它目录前缀
            filename = os.path.basename(raw)
            if not filename:
                return ""
            abs_path = os.path.abspath(os.path.join(base_dir, filename))
            if os.path.commonpath([base_dir, abs_path]) != base_dir:
                return ""
    except Exception:
        return ""

    if not os.path.isfile(abs_path):
        return ""

    filename = os.path.basename(abs_path)
    return f"/elite_ideas/images/{filename}"

def _guess_image_mime_from_path(path: str) -> str:
    ext = os.path.splitext(path or "")[1].lower().strip(".")
    if ext in {"jpg", "jpeg"}:
        return "image/jpeg"
    if ext == "webp":
        return "image/webp"
    return "image/png"

def _elite_ideas_image_data_url(image_path: Any) -> str:
    """将落盘 image_path 对应的图片内容转为 data URL（base64）。

    - 只允许读取 data/elite_ideas/images 目录下的文件（防路径穿越）
    - 通过环境变量限制最大读取大小（默认 15MB）：ELITE_IDEAS_IMAGE_MAX_BYTES
    """

    if not isinstance(image_path, str):
        return ""

    raw = image_path.strip()
    if not raw:
        return ""

    if os.path.isabs(raw):
        abs_path = os.path.abspath(raw)
    else:
        abs_path = os.path.abspath(os.path.join(project_root, raw.replace("/", os.sep)))

    base_dir = os.path.abspath(ELITE_IDEAS_IMAGE_DIR)
    try:
        if os.path.commonpath([base_dir, abs_path]) != base_dir:
            # 兼容：历史缓存可能只存了文件名或其它目录前缀
            filename = os.path.basename(raw)
            if not filename:
                return ""
            abs_path = os.path.abspath(os.path.join(base_dir, filename))
            if os.path.commonpath([base_dir, abs_path]) != base_dir:
                return ""
    except Exception:
        return ""

    if not os.path.isfile(abs_path):
        return ""

    # 默认 15MB，上限可配置（图片以 data URL 返回，过小会导致前端偶发拿不到图）
    try:
        max_bytes = int(str(os.getenv("ELITE_IDEAS_IMAGE_MAX_BYTES", "15728640")).strip() or "15728640")
    except Exception:
        max_bytes = 15728640

    try:
        size = os.path.getsize(abs_path)
    except Exception:
        return ""

    if max_bytes > 0 and size > max_bytes:
        return ""

    try:
        with open(abs_path, "rb") as f:
            data = f.read()
    except Exception:
        return ""

    if not data:
        return ""

    mime = _guess_image_mime_from_path(abs_path)
    b64 = base64.b64encode(data).decode("ascii")
    return f"data:{mime};base64,{b64}"

def _bg_generate_elite_ideas_from_handout(handout_path: str):
    """后台任务：handout 落盘后自动生成 Elite Ideas。"""
    from skill.elite_ideas_extractor import process_handout_to_elite_ideas
    try:
        result = process_handout_to_elite_ideas(
            handout_filename=handout_path,
            save_to_file=True,
            force_regen=False,
        )
        try:
            out_json_path = result.get("output_json_path") if isinstance(result, dict) else None
            if isinstance(out_json_path, str) and out_json_path.strip():
                _try_persist_elite_ideas_file_to_learning_db(elite_ideas_json_path=out_json_path)
        except Exception:
            # best-effort：落库失败不阻断 Elite Ideas 生成
            pass
        try:
            print(
                "[auto_elite_ideas] stage=", result.get("stage"),
                "handout=", result.get("handout_path"),
                "out_json=", result.get("output_json_path"),
            )
        except Exception:
            pass
    except Exception as e:
        print("[auto_elite_ideas] error=", str(e), "handout=", handout_path)

def read_elite_ideas(user_id, filename, directory, image_url, image_data_url, regenerate):
    ELITE_IDEAS_DIR = directory
    _elite_ideas_image_url = image_url
    _elite_ideas_image_data_url = image_data_url
    _bg_generate_elite_ideas_from_handout = regenerate
    """返回已落盘的最新一条 Elite Ideas（list 形式，长度为 0 或 1）。

    直接读取 data/elite_ideas 下最新修改的 *_elite_ideas_db.json。
    """

    if not os.path.isdir(ELITE_IDEAS_DIR):
        return []

    if filename is not None:
        if user_id is None:
            raise HTTPException(422, "user_id is required for a scoped filename")
        try:
            owned_filename(filename, user_id, "_elite_ideas_db.json")
        except ValueError as error:
            raise HTTPException(422, str(error))
    candidates = [
        os.path.join(ELITE_IDEAS_DIR, fn)
        for fn in os.listdir(ELITE_IDEAS_DIR)
        if fn.endswith("_elite_ideas_db.json")
        and (user_id is None or fn.startswith(f"user{user_id}_"))
        and (filename is None or fn == filename)
    ]
    if not candidates:
        return []

    # 按修改时间倒序：优先返回“图片齐全”的最新一条
    candidates.sort(key=os.path.getmtime, reverse=True)

    def _extract_created_at(payload: dict, *, file_mtime: float | None = None) -> str:
        """提取 Elite Ideas 的创建时间（给前端用）。

        优先读取落盘内容中的 card 字段（历史上叫 create_at）；若没有则回退到文件 mtime。
        """

        try:
            cards = payload.get("elite_idea_cards") if isinstance(payload, dict) else None
        except Exception:
            cards = None

        if isinstance(cards, list) and cards:
            for c in cards:
                if not isinstance(c, dict):
                    continue
                for k in ("created_at", "create_at"):
                    v = c.get(k)
                    if isinstance(v, str) and v.strip():
                        return v.strip()

        if file_mtime is None:
            return ""

        try:
            return datetime.fromtimestamp(float(file_mtime)).strftime("%Y-%m-%d %H:%M:%S")
        except Exception:
            return ""

    def _hydrate_images(p: dict) -> tuple[dict, bool]:
        cards = p.get("elite_idea_cards")
        cases = p.get("elite_idea_cases")

        # 需求：前端主要展示 cases，因此强制 cases 必须带图；cards 不强制。
        # 注意：为了保证“每个 case 对应自己的一张图”，默认不再用 card 的图片回填 case。
        # 若你希望兼容旧缓存（case 无 image_path 时也能展示），可设置：ELITE_IDEAS_CASE_FALLBACK_TO_CARD=1

        card_image_by_index: dict[int, Any] = {}
        if isinstance(cards, list) and cards:
            for card in cards:
                if not isinstance(card, dict):
                    continue
                img_path = card.get("image_path")

                try:
                    idx = int(card.get("card_index"))
                except Exception:
                    idx = None
                if idx is not None and idx not in card_image_by_index:
                    if str(img_path or "").strip():
                        card_image_by_index[idx] = img_path

        # 你的目标结构：2 个 ideas（cards）× 每个 2 个 cases；并且每个 case 必须有图。
        # 这里用 cases[*].card_index 做分组，并只返回 card_index=0/1 的前 2 个 case。

        complete = True

        if isinstance(cards, list):
            norm_cards: list[dict] = [c for c in cards if isinstance(c, dict)]
        else:
            norm_cards = []

        # 固定只展示 2 条 idea
        norm_cards.sort(key=lambda c: int(c.get("card_index")) if str(c.get("card_index", "")).strip().isdigit() else 10**9)
        norm_cards = norm_cards[:2]
        p["elite_idea_cards"] = norm_cards

        card_indices: list[int] = []
        for c in norm_cards:
            try:
                card_indices.append(int(c.get("card_index")))
            except Exception:
                continue

        if len(card_indices) < 2:
            complete = False

        if not isinstance(cases, list) or not cases:
            complete = False
            p["elite_idea_cases"] = []
            return p, complete

        cases_by_card_index: dict[int, list[dict]] = {}
        for case in cases:
            if not isinstance(case, dict):
                continue
            try:
                cidx = int(case.get("card_index"))
            except Exception:
                continue
            cases_by_card_index.setdefault(cidx, []).append(case)

        selected_cases: list[dict] = []
        for cidx in card_indices[:2]:
            group = cases_by_card_index.get(cidx) or []
            group = [c for c in group if isinstance(c, dict)]
            group = group[:2]
            if len(group) < 2:
                complete = False
            selected_cases.extend(group)

        # 最终只返回 4 个 cases（2*2）
        p["elite_idea_cases"] = selected_cases

        for case in selected_cases:
            img_path = case.get("image_path")
            if (
                not str(img_path or "").strip()
                and str(os.getenv("ELITE_IDEAS_CASE_FALLBACK_TO_CARD", "")).strip() == "1"
            ):
                try:
                    cidx = int(case.get("card_index"))
                except Exception:
                    cidx = None
                if cidx is not None and cidx in card_image_by_index:
                    img_path = card_image_by_index[cidx]
                    case["image_path"] = img_path

            case["image_url"] = _elite_ideas_image_url(img_path)
            case["image_data_url"] = _elite_ideas_image_data_url(img_path)
            if not case.get("image_data_url"):
                complete = False

        return p, complete

    def scoped_response(payload, path):
        if user_id is not None:
            payload = scope_payload(payload, user_id, os.path.basename(path), os.path.getmtime(path))
        return {"archived_at": path, "saved_mtime": os.path.getmtime(path), **payload}

    for idx, path in enumerate(candidates):
        # 最新文件可能在后台任务中“先落 JSON 后落图片”，这里做一个很短的等待重试
        retries = 3 if idx == 0 else 1
        sleep_s = 0.6
        last_payload: dict | None = None
        last_complete = False

        for attempt in range(retries):
            try:
                with open(path, "r", encoding="utf-8") as f:
                    payload = json.load(f)
            except Exception:
                payload = {}

            if not isinstance(payload, dict):
                payload = {}

            hydrated, complete = _hydrate_images(payload)
            last_payload, last_complete = hydrated, complete
            if complete:
                created_at = _extract_created_at(hydrated, file_mtime=os.path.getmtime(path))
                hydrated.setdefault("created_at", created_at)
                return [scoped_response(hydrated, path)]

            if attempt < retries - 1:
                time.sleep(sleep_s)

        # 若这个文件不完整，继续尝试下一个更旧的缓存（保证前端拿到带图的完整结果）
        continue

    # 没有任何一份完整结果时：返回最新一份（尽量多带字段），而不是空
    try:
        with open(candidates[0], "r", encoding="utf-8") as f:
            payload = json.load(f)
        if not isinstance(payload, dict):
            payload = {}
        hydrated, _ = _hydrate_images(payload)
        created_at = _extract_created_at(hydrated, file_mtime=os.path.getmtime(candidates[0]))
        hydrated.setdefault("created_at", created_at)
        return [scoped_response(hydrated, candidates[0])]
    except Exception:
        return []
