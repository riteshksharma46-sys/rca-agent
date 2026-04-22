"""Thin client for llama-server's OpenAI-compatible /v1/chat/completions API."""

from __future__ import annotations

import argparse
import json
import sys
from typing import Dict, Iterable, List, Optional

import requests
from loguru import logger
from tenacity import retry, stop_after_attempt, wait_exponential

from agent.config import env, load_config


class LlamaClient:
    """Minimal OpenAI-compatible client. Works with llama-server, Ollama, vLLM, etc."""

    def __init__(
        self,
        base_url: Optional[str] = None,
        api_key: Optional[str] = None,
        model: Optional[str] = None,
    ):
        self.base_url = (base_url or env("LLAMA_BASE_URL", "http://127.0.0.1:8080")).rstrip("/")
        self.api_key = api_key or env("LLAMA_API_KEY", "none")
        self.model = model or env("LLAMA_MODEL", "phi3-mini")
        cfg = load_config()["llm"]
        self.context_window = cfg["context_window"]
        self.default_max_new_tokens = cfg["max_new_tokens"]
        self.default_temperature = cfg["temperature"]

    # ---------------- health ----------------

    def ping(self) -> bool:
        try:
            r = requests.get(f"{self.base_url}/v1/models", timeout=5)
            r.raise_for_status()
            logger.info(f"llama-server reachable. Response: {r.json()}")
            return True
        except Exception as exc:
            logger.error(f"llama-server not reachable at {self.base_url}: {exc}")
            return False

    # ---------------- chat ----------------

    @retry(stop=stop_after_attempt(3), wait=wait_exponential(multiplier=1, min=1, max=8))
    def chat(
        self,
        messages: List[Dict[str, str]],
        max_tokens: Optional[int] = None,
        temperature: Optional[float] = None,
        stop: Optional[List[str]] = None,
    ) -> str:
        """Send a chat-completion request and return the assistant message."""
        payload = {
            "model": self.model,
            "messages": messages,
            "max_tokens": max_tokens or self.default_max_new_tokens,
            "temperature": (
                temperature if temperature is not None else self.default_temperature
            ),
            "stream": False,
        }
        if stop:
            payload["stop"] = stop
        r = requests.post(
            f"{self.base_url}/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            },
            json=payload,
            timeout=300,
        )
        r.raise_for_status()
        data = r.json()
        return data["choices"][0]["message"]["content"]

    def chat_stream(
        self,
        messages: List[Dict[str, str]],
        max_tokens: Optional[int] = None,
        temperature: Optional[float] = None,
    ) -> Iterable[str]:
        """Yield tokens as they arrive. For use by the Streamlit UI."""
        payload = {
            "model": self.model,
            "messages": messages,
            "max_tokens": max_tokens or self.default_max_new_tokens,
            "temperature": (
                temperature if temperature is not None else self.default_temperature
            ),
            "stream": True,
        }
        with requests.post(
            f"{self.base_url}/v1/chat/completions",
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            },
            json=payload,
            stream=True,
            timeout=600,
        ) as r:
            r.raise_for_status()
            for raw in r.iter_lines():
                if not raw:
                    continue
                if raw.startswith(b"data: "):
                    raw = raw[len(b"data: ") :]
                if raw.strip() == b"[DONE]":
                    break
                try:
                    chunk = json.loads(raw)
                    delta = chunk["choices"][0].get("delta", {}).get("content")
                    if delta:
                        yield delta
                except json.JSONDecodeError:
                    continue


# ---------------- CLI ----------------
if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Quick llama-server checks")
    parser.add_argument("--ping", action="store_true")
    parser.add_argument("--say", help="One-shot prompt to send")
    args = parser.parse_args()

    client = LlamaClient()
    if args.ping:
        sys.exit(0 if client.ping() else 1)
    if args.say:
        print(client.chat([{"role": "user", "content": args.say}]))
