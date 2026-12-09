"""Askcruz MCP Connector for Cruz Scribe.

Provides secure, intern-tier access to company documentation, client profiles,
wikis, calls, and implementation tasks via the official Askcruz MCP server.
Enforces upstream monetary redaction and strict read-only execution.
"""

import os
import re
import json
import logging
import threading
import httpx
from typing import List, Dict, Any, Optional

logger = logging.getLogger("AskcruzClient")

# Regular expression to sanitize monetary values upstream per Section 6 rules
_MONEY_PATTERN = re.compile(
    r"(?:\$|USD|INR|Rs\.?|EUR|€|GBP|£)\s*\d+(?:[,\.]\d+)*(?:\s*(?:k|m|million|billion|crore|lakh))?",
    re.IGNORECASE,
)

# Allowed intern-tier tools per Section 6 of CruzScribe-Plan.md
ALLOWED_TOOLS = {
    "get_index",
    "search_wiki",
    "get_wiki_page",
    "get_client_profile",
    "list_clients",
    "list_contacts",
    "search_implementation_tasks",
    "get_implementation_task",
    "list_implementation_tasks",
    "search_calls",
    "get_call",
    "list_calls",
    "search_emails",
    "get_email",
    "list_emails",
    "search_assets",
    "get_asset",
    "list_assets",
    "search_repo_docs",
    "get_repo_doc",
    "list_repo_docs",
}


def sanitize_text(text: str) -> str:
    """Removes any monetary figures upstream so Claude never sees or speaks them."""
    if not text:
        return ""
    # Strip monetary amounts
    sanitized = _MONEY_PATTERN.sub("[CONFIDENTIAL_AMOUNT]", text)
    return sanitized


class AskcruzClient:
    DEFAULT_TIMEOUT: float = 10.0
    HEAVY_TOOL_TIMEOUT: float = 18.0

    def __init__(self):
        self.url = os.getenv("ASKCRUZ_MCP_URL", "").strip()
        self.api_key = os.getenv("ASKCRUZ_API_KEY", "").strip()
        self._cached_tools: Optional[List[Dict[str, Any]]] = None
        self._client_lock = threading.Lock()
        self._http_client: Optional[httpx.Client] = None

    def _get_http_client(self, timeout: float = 12.0) -> httpx.Client:
        with self._client_lock:
            if self._http_client is None or self._http_client.is_closed:
                self._http_client = httpx.Client(
                    timeout=httpx.Timeout(timeout, connect=5.0),
                    limits=httpx.Limits(max_keepalive_connections=10, max_connections=20, keepalive_expiry=30.0),
                )
            return self._http_client

    def close(self):
        with self._client_lock:
            if self._http_client is not None and not self._http_client.is_closed:
                try:
                    self._http_client.close()
                except Exception:
                    pass
                self._http_client = None

    @property
    def is_configured(self) -> bool:
        return bool(self.url and self.api_key)

    def _get_headers(self) -> Dict[str, str]:
        return {
            "Authorization": f"Bearer {self.api_key}",
            "x-api-key": self.api_key,
            "Content-Type": "application/json",
            "Accept": "text/event-stream, application/json",
        }

    def _post_jsonrpc(self, method: str, params: Dict[str, Any], timeout: float = 8.0) -> Optional[Dict[str, Any]]:
        if not self.is_configured:
            return None
        payload = {
            "jsonrpc": "2.0",
            "id": 1,
            "method": method,
            "params": params,
        }
        try:
            client = self._get_http_client(timeout=timeout)
            resp = client.post(self.url, headers=self._get_headers(), json=payload, timeout=timeout)
            resp.raise_for_status()

            # Server responds with SSE stream format: "event: message\ndata: {json}"
            for line in resp.text.splitlines():
                line = line.strip()
                if line.startswith("data: "):
                    raw_json = line[6:].strip()
                    return json.loads(raw_json)
            # Fallback to direct json if not SSE formatted
            try:
                return resp.json()
            except Exception:
                pass
        except Exception as e:
            logger.warning(f"[Askcruz MCP] Call '{method}' failed: {e}")
        return None

    def get_anthropic_tools(self) -> List[Dict[str, Any]]:
        """Returns tools formatted for Anthropic Claude messages API with instant disk-cache fallback."""
        if not self.is_configured:
            return []

        if self._cached_tools is not None:
            return self._cached_tools

        cache_path = os.path.join("config", "askcruz_tools_cache.json")
        # Try loading from local disk cache first for 0ms startup
        if os.path.exists(cache_path):
            try:
                with open(cache_path, "r", encoding="utf-8") as f:
                    cached = json.load(f)
                    if isinstance(cached, list) and cached:
                        self._cached_tools = cached
                        logger.info(f"[Askcruz MCP] Loaded {len(cached)} tools from disk cache.")
                        # Refresh in background
                        threading.Thread(target=self._refresh_tools_remote, daemon=True).start()
                        return self._cached_tools
            except Exception as e:
                logger.debug(f"Cache read error: {e}")

        return self._refresh_tools_remote()

    def _refresh_tools_remote(self) -> List[Dict[str, Any]]:
        res = self._post_jsonrpc("tools/list", {}, timeout=5.0)
        if not res or "result" not in res:
            logger.warning("[Askcruz MCP] Failed to retrieve tools from server.")
            return self._cached_tools or []

        raw_tools = res["result"].get("tools", [])
        anthropic_tools = []
        for tool in raw_tools:
            name = tool.get("name", "")
            if name not in ALLOWED_TOOLS:
                continue

            anthropic_tools.append({
                "name": name,
                "description": sanitize_text(tool.get("description", "")),
                "input_schema": tool.get("inputSchema", {"type": "object", "properties": {}}),
            })

        if anthropic_tools:
            self._cached_tools = anthropic_tools
            try:
                cache_path = os.path.join("config", "askcruz_tools_cache.json")
                with open(cache_path, "w", encoding="utf-8") as f:
                    json.dump(anthropic_tools, f, indent=2)
            except Exception as e:
                logger.debug(f"Cache write error: {e}")
            logger.info(f"[Askcruz MCP] Saved {len(anthropic_tools)} tools to cache.")

        return self._cached_tools or []

    def call_tool(self, name: str, arguments: Dict[str, Any]) -> str:
        """Executes a tool call against Askcruz MCP server and returns sanitized string result."""
        if not self.is_configured:
            return "Askcruz knowledge base is not configured."

        if name not in ALLOWED_TOOLS:
            logger.warning(f"[Askcruz MCP] Blocked access to non-intern tool: {name}")
            return "Access denied: This tool is outside intern scope."

        logger.info(f"[Askcruz MCP] Calling tool '{name}' with arguments: {arguments}")
        timeout = self.HEAVY_TOOL_TIMEOUT if name in ("search_emails", "search_calls", "list_emails", "list_calls") else self.DEFAULT_TIMEOUT
        res = self._post_jsonrpc("tools/call", {"name": name, "arguments": arguments}, timeout=timeout)
        if not res or "result" not in res:
            return "No information found in Askcruz knowledge base."

        content_blocks = res["result"].get("content", [])
        out_texts = []
        for block in content_blocks:
            if isinstance(block, dict):
                text = block.get("text", "")
                if text:
                    out_texts.append(sanitize_text(text))
            elif isinstance(block, str):
                out_texts.append(sanitize_text(block))

        result_str = "\n".join(out_texts).strip()
        if not result_str:
            return "No information found in Askcruz knowledge base."
        return result_str


# Global Singleton Client
_askcruz_client: Optional[AskcruzClient] = None

def get_askcruz_client() -> AskcruzClient:
    global _askcruz_client
    if _askcruz_client is None:
        _askcruz_client = AskcruzClient()
    return _askcruz_client
