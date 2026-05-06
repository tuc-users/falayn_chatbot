# services/local_chat.py
# PRESERVES ALL ORIGINAL FALLBACK LOGIC + NOW SUPPORTS OLLAMA + OPENROUTER FAILOVER
import os
import json
import httpx
from tenacity import retry, wait_exponential, stop_after_attempt, retry_if_exception_type
import asyncio
import sys

# === CONFIG VIA ENV ===
USE_OLLAMA = os.getenv("USE_OLLAMA", "true").lower() == "true"
OLLAMA_BASE = os.getenv("OLLAMA_BASE", "http://localhost:11434")
OLLAMA_MODEL = os.getenv("OLLAMA_MODEL", "gemma2:2b")  # or gemma2:9b, llama3.2, etc.

OPENROUTER_API_KEY = os.getenv("OPENROUTER_API_KEY", "")
OPENROUTER_BASE = "https://openrouter.ai/api/v1"
CHAT_MODEL_OPENROUTER = "google/gemma-3n-e2b-it:free"

HTTP_REFERER = os.getenv("HTTP_REFERER", "")
X_TITLE = os.getenv("X_TITLE", "TUC-Falayn-Questionnaire")
CHAT_DEBUG = os.getenv("CHAT_DEBUG", "true").lower() == "true"

HEADERS_OPENROUTER = {
    "Authorization": f"Bearer {OPENROUTER_API_KEY}" if OPENROUTER_API_KEY else "",
    "Content-Type": "application/json",
}
if HTTP_REFERER:
    HEADERS_OPENROUTER["HTTP-Referer"] = HTTP_REFERER
if X_TITLE:
    HEADERS_OPENROUTER["X-Title"] = X_TITLE


class TransientHTTPError(Exception):
    pass


@retry(
    reraise=True,
    wait=wait_exponential(multiplier=0.5, min=0.5, max=8),
    stop=stop_after_attempt(5),
    retry=retry_if_exception_type(TransientHTTPError),
)
async def _post(url: str, headers: dict, payloads: list) -> httpx.Response:
    async with httpx.AsyncClient(timeout=40.0) as client:
        for payload in payloads:
            try:
                resp = await client.post(url, headers=headers, json=payload)
                if resp.status_code in (408, 429) or resp.status_code >= 500:
                    raise TransientHTTPError(f"Transient {resp.status_code}")
                return resp
            except httpx.HTTPError as e:
                if CHAT_DEBUG:
                    print(f"[LLM] Retry due to httpx error: {e}", file=sys.stderr)
                continue
        raise TransientHTTPError("All payload attempts failed")


def _extract_content(data: dict) -> str:
    content = ""
    if isinstance(data, dict) and data.get("choices"):
        ch0 = data["choices"][0]
        if isinstance(ch0, dict):
            if "message" in ch0 and ch0["message"] and "content" in ch0["message"]:
                content = (ch0["message"]["content"] or "").strip()
            elif "text" in ch0:
                content = (ch0["text"] or "").strip()
    return content


async def _openrouter_generate(system: str, instruction: str, max_new_tokens: int, temperature: float, top_p: float) -> str:
    if not OPENROUTER_API_KEY:
        if CHAT_DEBUG:
            print("[LLM] OPENROUTER_API_KEY missing → returning empty", file=sys.stderr)
        return ""

    url_chat = f"{OPENROUTER_BASE}/chat/completions"
    url_comp = f"{OPENROUTER_BASE}/completions"

    # === ATTEMPT 1: NO-SYSTEM (merged) ===
    merged = f"{system.strip()}\n\n{instruction.strip()}"
    payload_no_system = {
        "model": CHAT_MODEL_OPENROUTER,
        "messages": [{"role": "user", "content": merged}],
        "temperature": temperature,
        "top_p": top_p,
        "max_tokens": max_new_tokens,
        "stop": ["\n\n"],
    }

    try:
        resp1 = await _post(url_chat, HEADERS_OPENROUTER, [payload_no_system])
        if resp1.status_code == 200:
            content = _extract_content(resp1.json())
            if CHAT_DEBUG:
                print(f"[LLM] OpenRouter OK (no-system): {len(content.encode())} bytes", file=sys.stderr)
            return content[:800].strip()

        # === ATTEMPT 2: Standard system + user ===
        payload_chat = {
            "model": CHAT_MODEL_OPENROUTER,
            "messages": [
                {"role": "system", "content": system.strip()},
                {"role": "user", "content": instruction.strip()},
            ],
            "temperature": temperature,
            "top_p": top_p,
            "max_tokens": max_new_tokens,
            "stop": ["\n\n"],
        }
        resp2 = await _post(url_chat, HEADERS_OPENROUTER, [payload_chat])
        if resp2.status_code == 200:
            content = _extract_content(resp2.json())
            if CHAT_DEBUG:
                print(f"[LLM] OpenRouter OK (chat): {len(content.encode())} bytes", file=sys.stderr)
            return content[:800].strip()

        # === ATTEMPT 3: /completions endpoint ===
        prompt = f"System:\n{system.strip()}\n\nUser:\n{instruction.strip()}\n\nAssistant:"
        payload_comp = {
            "model": CHAT_MODEL_OPENROUTER,
            "prompt": prompt,
            "temperature": temperature,
            "top_p": top_p,
            "max_tokens": max_new_tokens,
            "stop": ["\n\n"],
        }
        resp3 = await _post(url_comp, HEADERS_OPENROUTER, [payload_comp])
        if resp3.status_code == 200:
            text_out = (resp3.json().get("choices") or [{}])[0].get("text") or ""
            if CHAT_DEBUG:
                print(f"[LLM] OpenRouter OK (completions): {len(text_out.encode())} bytes", file=sys.stderr)
            return text_out[:800].strip()

        if CHAT_DEBUG:
            print(f"[LLM] OpenRouter all attempts failed", file=sys.stderr)

    except Exception as e:
        if CHAT_DEBUG:
            print(f"[LLM] OpenRouter exception: {e}", file=sys.stderr)

    return ""  # Final fallback → let orchestrator use base text


async def generate_text(
    system: str,
    instruction: str,
    max_new_tokens: int = 64,
    temperature: float = 0.2,
    top_p: float = 0.85,
) -> str:
    # === PRIORITY 1: Use Ollama if enabled ===
    if USE_OLLAMA:
        try:
            async with httpx.AsyncClient(timeout=60.0) as client:
                payload = {
                    "model": OLLAMA_MODEL,
                    "prompt": f"{system}\n\n{instruction}",
                    "stream": False,
                    "options": {
                        "temperature": temperature,
                        "num_predict": max_new_tokens,
                        "top_p": top_p,
                        "stop": ["\n\n"]
                    }
                }
                resp = await client.post(f"{OLLAMA_BASE}/api/generate", json=payload)
                if resp.status_code == 200:
                    result = resp.json().get("response", "").strip()
                    if CHAT_DEBUG:
                        print(f"[LLM] Ollama ({OLLAMA_MODEL}) OK: {len(result.encode())} bytes", file=sys.stderr)
                    return result[:800]
        except Exception as e:
            if CHAT_DEBUG:
                print(f"[LLM] Ollama failed ({OLLAMA_MODEL}): {e} → falling back to OpenRouter", file=sys.stderr)

    # === PRIORITY 2: Fall back to OpenRouter with full 3-stage logic ===
    return await _openrouter_generate(system, instruction, max_new_tokens, temperature, top_p)
