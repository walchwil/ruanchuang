from skill.responses_api import response_request, response_text
try:
    from .api import get_text_client
except ImportError:  # 兼容：直接运行脚本
    from api import get_text_client
from skill.text_models import text_model

import json
import re
import requests
from bs4 import BeautifulSoup


def extract_keywords_from_report(report_text):
    """Extract GitHub-friendly technical keywords from a daily brief."""
    if not report_text:
        return []

    client = get_text_client()
    if not client:
        return []

    prompt = f"""分析以下每日简报，提取5-8个适合GitHub仓库搜索的关键词。

每日简报内容：
{report_text}

要求：
1. 提取技术术语、框架、工具、概念名称
2. 优先提取英文关键词（GitHub搜索效果更好）
3. 仅输出JSON数组格式，不要其他文字

输出："""
    try:
        response = client.responses.create(
            model=text_model(),
            **response_request([
                {"role": "system", "content": "你是技术关键词提取助手。"},
                {"role": "user", "content": prompt},
            ]),
            temperature=0.3,
            max_output_tokens=200,
            store=False,
        )
        text = (response_text(response) or "").strip()
        try:
            keywords = json.loads(text)
        except json.JSONDecodeError:
            match = re.search(r"\[.*\]", text, re.DOTALL)
            keywords = json.loads(match.group()) if match else []
        return keywords if isinstance(keywords, list) else []
    except Exception as exc:
        print(f"关键词提取失败: {exc}")
        return []


def fetch_page_content(url, timeout=10):
    """Fetch readable text from a web page for the search pipeline."""
    try:
        response = requests.get(
            url,
            headers={"User-Agent": "Mozilla/5.0"},
            timeout=timeout,
        )
        response.raise_for_status()
        response.encoding = response.apparent_encoding
        soup = BeautifulSoup(response.text, "html.parser")
        for tag in soup(["script", "style", "nav", "header", "footer"]):
            tag.decompose()
        lines = (line.strip() for line in soup.get_text().splitlines())
        return " ".join(line for line in lines if line) or None
    except Exception as exc:
        print(f"抓取失败: {exc}")
        return None



def generate_expansion(concept, search_results=None):
    """使用项目配置的文本模型进行扩写。"""
    if not concept:
        return "未提供课内概念，无法进行扩写。"
    
    
    print("📝 [生成] 正在生成扩写内容...")
    
    client = get_text_client()
    
    sources = []
    if isinstance(search_results, list):
        for item in search_results[:5]:
            if not isinstance(item, dict):
                continue
            title = str(item.get("title", "") or "").strip()
            url = str(item.get("url", "") or "").strip()
            if title or url:
                sources.append(f"- {title} {url}".strip())
    sources_text = "\n".join(sources) if sources else "- （无）"
    
    prompt_text = f"""你是一位教育助手，请根据以下课内概念，写一段联系现实的扩写内容。

课内概念：{concept}

要求：
1. 写一段连贯的文字（100字左右）
2. 简要介绍这个概念的定义
3. 结合搜索到的现实案例说明这个概念在实际中的应用或意义
4. 语言要通俗易懂，适合大学生阅读
5. 在最后标注"参考来源："并列出文章标题/链接

可用参考来源（供你挑选/概括，不要求逐字引用）：
{sources_text}

请直接输出扩写内容："""
    try:
        if client:
            resp = client.responses.create(
                model=text_model(),
                **response_request([
                    {"role": "system", "content": "你是一位专业的教育助手，擅长将知识与现实联系起来。"},
                    {"role": "user", "content": prompt_text}
                ]),
                temperature=0.7,
                max_output_tokens=800,
                store=False,
            )
            result_text = (response_text(resp) or "").strip()
            if not result_text:
                return "生成结果为空"
            print("✅ 文本生成完成")
            return result_text
        else:
            return "⚠️ 文本模型未配置，无法生成扩写。"
            
    except Exception as e:
        return f"❌ 文本模型调用失败: {e}"
