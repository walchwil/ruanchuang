"""SDK-validated Responses fixtures, with no credentials or network calls."""
import json
from openai.types.responses import Response


def response_fixture(text=None, calls=(), *, status="completed", refusal=None, reasoning=()):
    output = list(reasoning)
    for call in calls:
        output.append({"type": "function_call", "call_id": call.id,
            "name": call.function.name, "arguments": call.function.arguments})
    if text is not None or refusal:
        if isinstance(text, dict): text = json.dumps(text, ensure_ascii=False)
        content = [{"type": "refusal", "refusal": refusal}] if refusal else [
            {"type": "output_text", "text": text, "annotations": []}]
        output.append({"type": "message", "id": "msg_fixture", "role": "assistant", "status": "completed", "content": content})
    return Response.model_validate({"id": "resp_fixture", "object": "response", "created_at": 0,
        "model": "fixture", "output": output, "status": status, "parallel_tool_calls": True,
        "tool_choice": "auto", "tools": []})
