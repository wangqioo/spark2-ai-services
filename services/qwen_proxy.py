#!/usr/bin/env python3
"""
Anthropic-to-OpenAI proxy for Claude Code -> Qwen3.5 on Spark1
Translates Anthropic Messages API format to OpenAI chat completions format
Endpoint: POST /v1/messages
"""
import json
import traceback
import httpx
from http.server import HTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse

QWEN_BASE_URL = "http://192.168.1.23:30082/v1"
QWEN_MODEL = "qwen3.5-35b-a3b"
LISTEN_PORT = 4000
MAX_MODEL_LEN = 32768   # vLLM --max-model-len
MAX_OUTPUT_TOKENS = 8192  # leave room for input tokens


def anthropic_to_openai(body: dict) -> dict:
    """Convert Anthropic Messages API request to OpenAI Chat Completions format"""
    messages = []

    # System prompt
    system = body.get("system", "")
    if isinstance(system, list):
        system = " ".join(
            b.get("text", "") for b in system if b.get("type") == "text"
        )
    if system:
        messages.append({"role": "system", "content": system})

    # Convert messages
    for msg in body.get("messages", []):
        role = msg.get("role", "user")
        content = msg.get("content", "")

        if isinstance(content, str):
            if content.strip():
                messages.append({"role": role, "content": content})
            continue

        # content is a list of blocks
        text_parts = []
        tool_calls = []

        for block in content:
            btype = block.get("type", "")

            if btype == "text":
                text_parts.append(block.get("text", ""))

            elif btype == "tool_use":
                args = block.get("input", {})
                tool_calls.append({
                    "id": block.get("id", "call_0"),
                    "type": "function",
                    "function": {
                        "name": block.get("name", ""),
                        "arguments": json.dumps(args),
                    }
                })

            elif btype == "tool_result":
                tool_use_id = block.get("tool_use_id", "")
                rc = block.get("content", "")
                if isinstance(rc, list):
                    rc = " ".join(
                        b.get("text", "") for b in rc if b.get("type") == "text"
                    )
                messages.append({
                    "role": "tool",
                    "tool_call_id": tool_use_id,
                    "content": str(rc),
                })

        # Flush text / tool_calls for this message
        if tool_calls:
            m = {"role": "assistant"}
            if text_parts:
                m["content"] = " ".join(text_parts)
            else:
                m["content"] = None
            m["tool_calls"] = tool_calls
            messages.append(m)
        elif text_parts:
            messages.append({"role": role, "content": " ".join(text_parts)})

    oai = {
        "model": QWEN_MODEL,
        "messages": messages,
        # Cap max_tokens so input+output doesn't exceed vLLM's context window
        "max_tokens": min(body.get("max_tokens", 4096), MAX_OUTPUT_TOKENS),
        "stream": body.get("stream", False),
        "temperature": body.get("temperature", 0.7),
        # Disable Qwen3 thinking mode for clean tool-use output
        "chat_template_kwargs": {"enable_thinking": False},
    }

    # Tools
    tools = body.get("tools", [])
    if tools:
        oai["tools"] = [
            {
                "type": "function",
                "function": {
                    "name": t.get("name", ""),
                    "description": t.get("description", ""),
                    "parameters": t.get("input_schema", {}),
                }
            }
            for t in tools
        ]
        oai["tool_choice"] = "auto"

    return oai


def openai_to_anthropic(oai_resp: dict, thinking_requested: bool = False) -> dict:
    """Convert OpenAI Chat Completions response to Anthropic Messages format"""
    choice = oai_resp.get("choices", [{}])[0]
    message = choice.get("message", {})
    content_blocks = []

    # When Claude Code sends interleaved-thinking beta, it expects a thinking block.
    # Without it the SDK ignores the response. Add a minimal dummy block.
    if thinking_requested:
        content_blocks.append({"type": "thinking", "thinking": ""})

    text = message.get("content") or ""
    if text:
        content_blocks.append({"type": "text", "text": text})

    for tc in message.get("tool_calls") or []:
        func = tc.get("function", {})
        try:
            args = json.loads(func.get("arguments", "{}"))
        except json.JSONDecodeError:
            args = {"raw": func.get("arguments", "")}
        content_blocks.append({
            "type": "tool_use",
            "id": tc.get("id", "call_0"),
            "name": func.get("name", ""),
            "input": args,
        })

    finish = choice.get("finish_reason", "stop")
    stop_reason = "end_turn"
    if finish == "tool_calls":
        stop_reason = "tool_use"
    elif finish == "length":
        stop_reason = "max_tokens"

    usage = oai_resp.get("usage", {})
    return {
        "id": "msg_" + oai_resp.get("id", "qwen")[:20],
        "type": "message",
        "role": "assistant",
        "content": content_blocks,
        "model": "claude-sonnet-4-6",
        "stop_reason": stop_reason,
        "stop_sequence": None,
        "usage": {
            "input_tokens": usage.get("prompt_tokens", 0),
            "output_tokens": usage.get("completion_tokens", 0),
        },
    }


def sse(event: str, data: dict) -> bytes:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n".encode()


class ProxyHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        print(f"[proxy] {self.address_string()} - {fmt % args}")

    def do_GET(self):
        if self.path == "/health":
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b'{"status":"ok","model":"qwen3.5-35b-a3b"}')
        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        path = urlparse(self.path).path
        if path not in ("/v1/messages", "/messages"):
            self.send_response(404)
            self.end_headers()
            return

        length = int(self.headers.get("Content-Length", 0))
        body = json.loads(self.rfile.read(length))
        stream = body.get("stream", False)
        # Detect if Claude Code is using interleaved-thinking beta
        # Claude Code sends thinking.type as "adaptive" or "enabled"
        thinking_type = body.get("thinking", {}).get("type", "")
        thinking_requested = (
            thinking_type in ("enabled", "adaptive")
            or "interleaved-thinking" in self.headers.get("anthropic-beta", "")
        )
        oai_body = anthropic_to_openai(body)

        try:
            # Always use sync (non-streaming) response regardless of stream flag.
            # Claude Code accepts sync JSON even for stream=true requests.
            self._sync(oai_body, thinking_requested)
        except Exception as exc:
            tb = traceback.format_exc()
            print(f"[proxy ERROR] {exc}\n{tb}", flush=True)
            self.send_response(500)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(json.dumps({"error": {"message": str(exc), "type": "proxy_error"}}).encode())

    def _sync(self, oai_body, thinking_requested=False):
        oai_body["stream"] = False  # Always call vLLM in non-streaming mode
        with httpx.Client(timeout=180.0) as client:
            resp = client.post(
                f"{QWEN_BASE_URL}/chat/completions",
                json=oai_body,
                headers={"Authorization": "Bearer dummy", "Content-Type": "application/json"},
            )
            if not resp.is_success:
                print(f"[proxy vLLM 400] body excerpt: {json.dumps(oai_body)[:500]}", flush=True)
                print(f"[proxy vLLM 400] response: {resp.text[:500]}", flush=True)
            resp.raise_for_status()
            result = openai_to_anthropic(resp.json(), thinking_requested)
            data = json.dumps(result).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

    def _stream(self, oai_body, thinking_requested=False):
        oai_body["stream"] = True
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()

        msg_id = "msg_stream_qwen"
        self.wfile.write(sse("message_start", {
            "type": "message_start",
            "message": {
                "id": msg_id,
                "type": "message",
                "role": "assistant",
                "content": [],
                "model": "claude-sonnet-4-6",
                "stop_reason": None,
                "usage": {"input_tokens": 0, "output_tokens": 0},
            },
        }))

        text_index = 0
        if thinking_requested:
            # Emit a minimal empty thinking block so the SDK doesn't discard the response
            self.wfile.write(sse("content_block_start", {
                "type": "content_block_start",
                "index": 0,
                "content_block": {"type": "thinking", "thinking": ""},
            }))
            self.wfile.write(sse("content_block_stop", {"type": "content_block_stop", "index": 0}))
            self.wfile.flush()
            text_index = 1

        self.wfile.write(sse("content_block_start", {
            "type": "content_block_start",
            "index": text_index,
            "content_block": {"type": "text", "text": ""},
        }))
        self.wfile.flush()

        with httpx.Client(timeout=180.0) as client:
            with client.stream(
                "POST",
                f"{QWEN_BASE_URL}/chat/completions",
                json=oai_body,
                headers={"Authorization": "Bearer dummy", "Content-Type": "application/json"},
            ) as resp:
                for line in resp.iter_lines():
                    if not line.startswith("data: "):
                        continue
                    raw = line[6:].strip()
                    if raw == "[DONE]":
                        break
                    try:
                        chunk = json.loads(raw)
                        choice = chunk.get("choices", [{}])[0]
                        delta = choice.get("delta", {})
                        text = delta.get("content") or ""
                        if text:
                            self.wfile.write(sse("content_block_delta", {
                                "type": "content_block_delta",
                                "index": text_index,
                                "delta": {"type": "text_delta", "text": text},
                            }))
                            self.wfile.flush()
                    except json.JSONDecodeError:
                        pass

        self.wfile.write(sse("content_block_stop", {"type": "content_block_stop", "index": text_index}))
        self.wfile.write(sse("message_delta", {
            "type": "message_delta",
            "delta": {"stop_reason": "end_turn", "stop_sequence": None},
            "usage": {"output_tokens": 0},
        }))
        self.wfile.write(sse("message_stop", {"type": "message_stop"}))
        self.wfile.flush()


if __name__ == "__main__":
    server = HTTPServer(("0.0.0.0", LISTEN_PORT), ProxyHandler)
    print(f"[qwen-proxy] Listening on 0.0.0.0:{LISTEN_PORT}")
    print(f"[qwen-proxy] -> {QWEN_BASE_URL}  model={QWEN_MODEL}")
    print(f"[qwen-proxy] Claude Code env:")
    print(f"  export ANTHROPIC_API_KEY=sk-qwen-local")
    print(f"  export ANTHROPIC_BASE_URL=http://localhost:{LISTEN_PORT}")
    server.serve_forever()
