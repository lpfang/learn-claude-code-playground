"""Fake Anthropic /v1/messages for testing the gateway without a real key.
Turn 1: ask bash to create a file. Turn 2 (after tool_result): finish."""
import uuid
from fastapi import FastAPI, Request

app = FastAPI()

@app.post("/v1/messages")
async def messages(request: Request):
    body = await request.json()
    last = body["messages"][-1]
    content = last["content"]
    is_tool_result = isinstance(content, list) and any(
        isinstance(b, dict) and b.get("type") == "tool_result" for b in content)
    usage = {"input_tokens": 100 * len(body["messages"]), "output_tokens": 20}
    base = {"id": f"msg_{uuid.uuid4().hex[:12]}", "type": "message", "role": "assistant",
            "model": body["model"], "stop_sequence": None, "usage": usage}
    if not is_tool_result:
        return {**base, "stop_reason": "tool_use", "content": [
            {"type": "text", "text": "I'll create the file."},
            {"type": "tool_use", "id": f"toolu_{uuid.uuid4().hex[:12]}", "name": "bash",
             "input": {"command": "echo 'print(\"hi\")' > hello.py && cat hello.py && pwd"}}]}
    return {**base, "stop_reason": "end_turn",
            "content": [{"type": "text", "text": "Done: hello.py created."}]}
