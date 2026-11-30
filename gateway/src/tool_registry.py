"""MCP Tool Registry — loads tool definitions from YAML and maps to accounting-API endpoints."""

from __future__ import annotations

import os
from typing import Any, Dict, List, Optional

import yaml


class ToolRegistry:
    """Registry of the 44 accounting tools, executed by the API's ToolExecutor.

    The gateway used to map each tool to a REST endpoint, but the tool schemas
    are the chat-tool contracts and the REST routes have their own shapes: a
    tool that promised ``description``/``amount`` posted to an endpoint that
    requires ``postings``, and ``vat.*`` passed a period id where the route
    wanted a return id. There is one implementation of the semantics —
    ``ToolExecutor`` in the API — so every tool now runs through
    ``POST /api/v1/tools/execute``. Only the two statement imports stay REST:
    the file lives on the gateway host, so the bytes must be uploaded here.
    """

    EXECUTOR_PATH = "/api/v1/tools/execute"

    #: Tools that cannot be executed by the API because their input is a file
    #: on the gateway host. Everything else goes through the executor.
    FILE_TOOLS: dict[str, dict[str, str]] = {
        "bank.import_csv": {
            "method": "POST_FILE",
            "path": "/api/v1/bank/import/csv",
            "query_params": ["account_id", "template"],
            "param_map": {"bank_account_id": "account_id", "format": "template"},
        },
        "bank.import_ofx": {
            "method": "POST_FILE",
            "path": "/api/v1/bank/import/ofx",
            "query_params": ["account_id"],
            "param_map": {"bank_account_id": "account_id"},
        },
    }

    def __init__(self, registry_path: str | None = None) -> None:
        self._tools: list[dict[str, Any]] = []
        self._tools_by_id: dict[str, dict[str, Any]] = {}
        self._registry_path = registry_path or os.environ.get(
            "SKILL_REGISTRY_PATH", "/app/skills/registry.yaml"
        )
        self.load_tools()

    def load_tools(self) -> None:
        """Load tool definitions from the YAML registry."""
        try:
            with open(self._registry_path, "r") as f:
                raw_tools: list[dict[str, Any]] = yaml.safe_load(f) or []
        except FileNotFoundError:
            print(f"WARNING: Registry file not found at {self._registry_path}")
            raw_tools = []
        except yaml.YAMLError as exc:
            print(f"ERROR: Failed to parse registry YAML: {exc}")
            raw_tools = []

        self._tools = []
        self._tools_by_id = {}

        for tool in raw_tools:
            tool_id = tool.get("id", "")
            if not tool_id:
                continue

            endpoint = self.get_endpoint(tool_id) or {}
            enriched = {
                "name": tool_id,
                "description": tool.get("description", ""),
                "inputSchema": tool.get("inputSchema", {"type": "object", "properties": {}}),
                "category": tool.get("category", "Other"),
                "displayName": tool.get("name", tool_id),
                "example": tool.get("example", ""),
                "endpoint": {
                    "method": endpoint.get("method", "POST"),
                    "path": endpoint.get("path", "/"),
                },
            }
            self._tools.append(enriched)
            self._tools_by_id[tool_id] = enriched

    def list_tools(self) -> list[dict[str, Any]]:
        """Return all tools in MCP-compatible format."""
        return [
            {
                "name": t["name"],
                "description": t["description"],
                "inputSchema": t["inputSchema"],
            }
            for t in self._tools
        ]

    def get_tool(self, name: str) -> dict[str, Any] | None:
        """Look up a single tool by name."""
        return self._tools_by_id.get(name)

    def get_endpoint(self, name: str) -> dict[str, Any] | None:
        """How this tool is executed: a file upload, or the API executor."""
        if name in self.FILE_TOOLS:
            return self.FILE_TOOLS[name]
        if name in self._tools_by_id:
            return {
                "method": "POST",
                "path": self.EXECUTOR_PATH,
                "special": "tool_executor",
            }
        return None

    def get_all_tools(self) -> list[dict[str, Any]]:
        """Return full tool objects with endpoint info (for internal use)."""
        return self._tools

    @property
    def tool_count(self) -> int:
        return len(self._tools)


# Singleton instance
_global_registry: ToolRegistry | None = None


def get_registry() -> ToolRegistry:
    """Return the global ToolRegistry singleton."""
    global _global_registry
    if _global_registry is None:
        _global_registry = ToolRegistry()
    return _global_registry
