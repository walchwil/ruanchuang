"""Responses output validation and replay of durable classroom dialogue journals."""


def validate_response(response):
    if response.status != "completed":
        raise RuntimeError(f"Model response {response.status}; incomplete output retained")
    if any(part.type == "refusal" for item in response.output if item.type == "message"
           for part in item.content):
        raise RuntimeError("Model refused the response; retained")
    return response


def response_text(response):
    validate_response(response)
    text = response.output_text
    if not text or not text.strip(): raise RuntimeError("Empty model response; retained")
    return text


def response_message(response):
    """Store native output alongside the existing tool journal identity, without losing reasoning."""
    validate_response(response)
    message = {"role": "assistant", "content": response.output_text or None,
        "response_items": [item.model_dump(mode="json", exclude_none=True) for item in response.output]}
    calls = [{"id": item.call_id, "type": "function", "function": {"name": item.name, "arguments": item.arguments}}
        for item in response.output if item.type == "function_call"]
    if calls: message["tool_calls"] = calls
    return message


def response_input(messages):
    """Preserve native outputs, including reasoning, while replaying older archived turns."""
    result = []
    for row in messages:
        if row.get("type"):
            result.append(row)
        elif "response_items" in row:
            result.extend(row["response_items"])
        elif row["role"] == "tool":
            result.append({"type": "function_call_output", "call_id": row["tool_call_id"], "output": row["content"]})
        else:
            if row.get("content") is not None:
                result.append({"role": row["role"], "content": row["content"]})
            for call in row.get("tool_calls", []):
                result.append({"type": "function_call", "call_id": call["id"],
                    "name": call["function"]["name"], "arguments": call["function"]["arguments"]})
    return result


def response_request(messages):
    """Separate application instructions from locally managed Responses history."""
    instructions, dialogue = [], []
    for row in messages:
        if row.get("role") == "system":
            if not isinstance(row.get("content"), str):
                raise ValueError("Application instructions must be text")
            instructions.append(row["content"])
        else:
            dialogue.append(row)
    request = {"input": response_input(dialogue)}
    if instructions:
        request["instructions"] = "\n\n".join(instructions)
    return request
