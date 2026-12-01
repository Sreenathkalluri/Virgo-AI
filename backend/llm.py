"""OpenAI-compatible chat transport with OpenAI defaults. No provider key is sent to the browser."""
import json
import os
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from fastapi import HTTPException


def complete_message(messages, tools=None, tool_choice="auto"):
    key = os.getenv("LLM_API_KEY")
    if not key:
        raise HTTPException(503, "Set LLM_API_KEY in backend/.env and restart the API.")
    base_url = os.getenv("LLM_BASE_URL", "https://api.openai.com/v1").rstrip("/")
    model = os.getenv("LLM_MODEL", "gpt-5-mini")
    payload = {
        "model": model,
        "messages": messages,
        "stream": False,
    }
    if tools is not None:
        payload.update(tools=tools, tool_choice=tool_choice, parallel_tool_calls=False)
    request = Request(
        base_url + "/chat/completions",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": "Bearer " + key,
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with urlopen(request, timeout=90) as response:
            result = json.load(response)
    except HTTPError as exc:
        status = exc.code
        exc.close()
        detail = {
            401: "LLM authentication failed. Check your API key.",
            403: "Your provider account does not have access to this model.",
            404: "LLM model or endpoint was not found. Check LLM_MODEL and LLM_BASE_URL.",
            429: "LLM usage limit reached. Try again later or check your provider quota.",
        }.get(status, "LLM provider request failed. Check provider availability and model settings.")
        raise HTTPException(429 if status == 429 else 502, detail) from None
    except (URLError, TimeoutError, OSError):
        raise HTTPException(502, "Could not reach the LLM provider. Try again later.") from None
    except (ValueError, UnicodeError):
        raise HTTPException(502, "LLM provider returned an invalid response.") from None

    try:
        choice = result["choices"][0]
        message = choice["message"]
        if choice.get("finish_reason") == "length":
            raise HTTPException(502, "LLM response was truncated. Try a shorter question.")
        content = message.get("content")
        calls = message.get("tool_calls")
        if message.get("role") != "assistant":
            raise ValueError("Invalid role")
        if calls is not None and not isinstance(calls, list):
            raise ValueError("Invalid tool calls")
        if not calls and (not isinstance(content, str) or not content.strip()):
            raise ValueError("Empty response")
    except (KeyError, IndexError, TypeError, ValueError, AttributeError):
        raise HTTPException(502, "LLM returned no readable answer or valid tool calls.") from None
    # Send back only supported assistant message fields.
    assistant = {"role": "assistant", "content": content}
    if calls:
        assistant["tool_calls"] = calls
    return assistant, model


def complete(messages):
    """Text-only completion retained for the original RAG endpoint."""
    message, model = complete_message(messages)
    if message.get("tool_calls"):
        raise HTTPException(502, "Unexpected tool call in text-only completion.")
    return message["content"].strip(), model
