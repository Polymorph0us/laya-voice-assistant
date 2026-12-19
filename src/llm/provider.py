"""
System 2 (LLM) Provider — Ollama (Local) + Gemini (Cloud) Fallback.

Supports:
- Native multi-step tool calling (ReAct observation loop)
- Persistent SQLite memory injection (User Profile & Facts)
- Conversational context history
- Qwen3 reasoning tag cleaning
"""

from __future__ import annotations

import json
import re
import httpx
from typing import Any

from src.utils.logger import get_logger
from src.tools.registry import get_tool, _TOOLS

logger = get_logger("llm.provider")


def _build_tool_schemas(messages: list[dict] | None = None) -> list[dict]:
    """
    Build OpenAI-compatible tool schemas from the tool registry.
    Dynamically prunes heavy or sensitive tool subsets (e.g. MCP filesystem, GitHub)
    unless the current conversation context explicitly mentions them.
    This prevents small local models (4B) from suffering context distraction or
    wandering into unprompted disk searches.
    """
    from src.tools.registry import ensure_tools_loaded
    ensure_tools_loaded()

    # Determine conversational domain context from NON-SYSTEM messages only.
    # (Previously scanning system messages caused EVERY domain flag to always be True!)
    user_requests_text = ""
    context_text = ""
    if messages:
        for m in messages:
            if m.get("role") == "system":
                continue
            content = m.get("content")
            text_val = ""
            if isinstance(content, str):
                text_val = content.lower()
            elif isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and "text" in part:
                        text_val += " " + part["text"].lower()
            context_text += " " + text_val
            if m.get("role") == "user":
                user_requests_text += " " + text_val

    file_keywords = (
        "file", "files", "folder", "folders", "directory", "directories",
        "document", "documents", "read file", "write file", "save file",
        "create file", "delete file", "list directory", "disk", "path",
        ".txt", ".pdf", ".docx", ".csv", ".json", ".py", ".md", ".cpp", "cpp", "c++",
        "assignment", "scaffold", "create a folder", "create folder", "template", "project", "readme"
    )

    disk_keywords = (
        "unneeded", "unnecessary", "unused", "usetime", "use time", "usage",
        "cleanup", "clean up", "junk", "temp", "temporary", "cache", "storage",
        "free space", "disk space", "installer", "installers", "downloads",
        "large file", "large files", "stale file", "stale files", "clean files",
        "clear temp", "clear cache", "delete temp"
    )
    has_file_context = any(kw in context_text for kw in file_keywords) if context_text else False
    has_disk_context = any(kw in context_text for kw in disk_keywords) if context_text else False

    github_keywords = (
        "github", "repo", "repos", "repository", "repositories", "fork", "forks",
        "commit", "clone", "push", "public", "private", "visibility"
    )
    has_github_context = any(kw in context_text for kw in github_keywords) if context_text else False

    shell_keywords = (
        "shell", "terminal", "command", "cmd", "powershell", "bash", "execute",
        "git", "npm", "pip", "pytest", "python", "script"
    )
    has_shell_context = any(kw in context_text for kw in shell_keywords) if context_text else False

    browser_keywords = (
        "website", "url", "http", "https", "www", "webpage", "browser", "click",
        "navigate", "open site", "read page", "atcoder", "schedule", "contest", "latest", "search"
    )
    has_browser_context = any(kw in context_text for kw in browser_keywords) if context_text else False

    perception_keywords = (
        "screenshot", "screen", "window", "active window", "clipboard", "copy", "paste",
        "type ", "typing", "lock pc", "lock screen", "lock my pc", "looking at"
    )
    has_perception_context = any(kw in context_text for kw in perception_keywords) if context_text else False

    memory_keywords = (
        "remember", "recall", "forget", "memory", "fact", "facts", "know about me", "my profile"
    )
    has_memory_context = any(kw in context_text for kw in memory_keywords) if context_text else False

    lab_keywords = (
        "lab pdf", "lab index", "experiment", "experiments", "qr code", "qr",
        "table of contents", "toc", "generate pdf", "create pdf", "make a pdf", "make pdf", ".pdf"
    )
    has_lab_context = any(kw in context_text for kw in lab_keywords) if context_text else False

    # Smart follow-up detection: e.g. "clear them" right after a disk analysis message
    followup_cleanup = bool(
        re.search(r"\b(clear|clean|delete|remove)\s+(them|those|it|that)\b", user_requests_text)
        and any(w in context_text for w in ("unneeded", "temporary cache", "old installers", "stale downloads"))
    )
    if followup_cleanup:
        has_disk_context = True

    clean_intent = followup_cleanup or any(
        re.search(rf"\b{w}\b", user_requests_text)
        for w in ("clean", "cleanup", "delete", "purge", "remove", "wipe")
    ) or any(
        phrase in user_requests_text
        for phrase in ("clear temp", "clear cache", "clear junk", "clear installers", "clear those files")
    )

    tools = []
    for name, registered_tool in _TOOLS.items():
        if not registered_tool.definition.enabled:
            continue

        # Prune disk analysis & cleanup tools unless disk/file cleanup context
        if name == "analyze_unneeded_files" and not (has_disk_context or has_file_context):
            continue

        # Only expose destructive clean_unneeded_files if user explicitly asked to clean/delete disk files
        if name == "clean_unneeded_files" and not (clean_intent and has_disk_context):
            continue

        # Prune MCP filesystem tools and native file tools unless user requested file/folder operations
        if (name.startswith("mcp_filesystem_") or name in ("scaffold_project", "create_file", "read_file_content", "generate_project_readme")) and not has_file_context:
            continue

        # Prune GitHub repo management tools unless user requested GitHub operations
        if name in ("cleanup_forked_repos", "create_github_repo", "delete_github_repo", "list_github_repos", "git_push_project", "update_github_repo", "fork_github_repo") and not has_github_context:
            continue

        # Prune lab PDF tool unless relevant
        if name == "generate_lab_pdf" and not has_lab_context:
            continue

        # Prune shell tools unless user requested shell/command/github operations
        if name in ("run_shell_command",) and not (has_shell_context or has_github_context):
            continue

        # Prune heavy browser automation tools unless relevant
        if name in ("browser_interact", "read_webpage", "search_and_read") and not has_browser_context:
            continue

        # Prune perception/GUI tools unless relevant
        if name in ("get_active_window", "get_clipboard_text", "copy_to_clipboard", "type_into_active_window", "take_screenshot", "lock_pc") and not has_perception_context:
            continue

        # Prune memory tools unless relevant
        if name in ("remember_fact", "recall_fact", "forget_fact", "list_known_facts") and not has_memory_context:
            continue

        properties = {}
        required = []
        for p in registered_tool.definition.parameters:
            json_type = "string"
            if p.type == "integer":
                json_type = "integer"
            elif p.type == "boolean":
                json_type = "boolean"
            elif p.type == "float":
                json_type = "number"

            properties[p.name] = {
                "type": json_type,
                "description": p.description,
            }
            if p.required:
                required.append(p.name)

        tool_schema = {
            "type": "function",
            "function": {
                "name": registered_tool.definition.name,
                "description": registered_tool.definition.description,
                "parameters": {
                    "type": "object",
                    "properties": properties,
                    "required": required,
                },
            },
        }
        tools.append(tool_schema)

    return tools


class System2:
    """
    Multi-backend LLM brain for Laya.

    Supports:
      - llama.cpp server (OpenAI-compatible `/v1/chat/completions`) — ideal for
        MoE expert-offloaded models (e.g. Qwen3-30B-A3B via `--n-cpu-moe 34`).
      - Ollama (local `/api/chat`) — ideal for fast 4B/9B tool-calling loops.
      - Gemini (optional cloud fallback).
    """

    def __init__(
        self,
        api_key: str = "",
        ollama_url: str = "http://localhost:11434",
        ollama_model: str = "huihui_ai/qwen3-abliterated:4b-instruct-2507-q4_K_M",
        llamacpp_url: str = "http://127.0.0.1:8080",
        llamacpp_model: str = "",
        provider: str = "auto",
        temperature: float = 0.7,
        top_p: float = 0.95,
        keep_alive: str = "2m",
        max_tool_steps: int = 6,
    ):
        self.provider = (provider or "auto").lower().strip()
        self.ollama_url = ollama_url.rstrip("/")
        self.ollama_model = ollama_model
        self.llamacpp_url = llamacpp_url.rstrip("/")
        self.llamacpp_model = llamacpp_model
        self.gemini_api_key = api_key
        self.temperature = float(temperature)
        self.top_p = float(top_p)
        self.keep_alive = keep_alive
        self.max_tool_steps = max(1, min(10, int(max_tool_steps)))
        self.tool_schemas = _build_tool_schemas()
        self.history: list[dict[str, Any]] = []

        self._ollama_available = False
        self._ollama_models: list[str] = []
        self._llamacpp_available = False
        self._llamacpp_models: list[str] = []
        self._gemini_available = False
        self._gemini_client = None

        self.probe_backends()

        if api_key:
            try:
                from google import genai
                self._gemini_client = genai.Client(api_key=api_key)
                self._gemini_available = True
                logger.info("System 2: Gemini cloud fallback available.")
            except Exception as e:
                logger.warning(f"Gemini fallback unavailable: {e}")

        if not self.is_available():
            logger.warning("System 2 is disabled. Start Ollama, llama-server, or add a Gemini API key.")

    def probe_backends(self) -> dict[str, Any]:
        """Re-check Ollama and llama.cpp server reachability and installed models."""
        # 1. Probe Ollama
        self._ollama_available = False
        self._ollama_models = []
        try:
            resp = httpx.get(f"{self.ollama_url}/api/tags", timeout=2.0)
            if resp.status_code == 200:
                self._ollama_models = [m["name"] for m in resp.json().get("models", [])]
                if self._ollama_models:
                    # Keep configured model if present, else pick the first available model
                    if any(self.ollama_model == m or self.ollama_model.split(":")[0] in m for m in self._ollama_models):
                        self._ollama_available = True
                    else:
                        logger.warning(
                            f"Configured Ollama model '{self.ollama_model}' not found. "
                            f"Available: {self._ollama_models}."
                        )
                    if self._ollama_available:
                        logger.info(
                            f"System 2: Ollama '{self.ollama_model}' ready at {self.ollama_url} "
                            f"({len(self._ollama_models)} model(s), {len(self.tool_schemas)} tools)."
                        )
        except Exception:
            logger.info(f"Ollama not detected at {self.ollama_url}.")

        # 2. Probe llama.cpp server (fast TCP pre-check avoids Windows 2s refused-port stall)
        self._llamacpp_available = False
        self._llamacpp_models = []
        try:
            import socket
            from urllib.parse import urlparse

            parsed = urlparse(self.llamacpp_url)
            host = parsed.hostname or "127.0.0.1"
            port = parsed.port or (443 if parsed.scheme == "https" else 80)
            with socket.create_connection((host, port), timeout=0.35):
                pass

            resp = httpx.get(f"{self.llamacpp_url}/v1/models", timeout=1.5)
            if resp.status_code == 200:
                data = resp.json()
                self._llamacpp_models = [m.get("id", "local-gguf") for m in data.get("data", [])]
                self._llamacpp_available = True
                if not self.llamacpp_model and self._llamacpp_models:
                    self.llamacpp_model = self._llamacpp_models[0]
                logger.info(
                    f"System 2: llama.cpp server ready at {self.llamacpp_url} "
                    f"(model: {self.llamacpp_model or 'default'})."
                )
        except Exception:
            pass

        return self.get_backends_status()

    def active_backend(self) -> str:
        """Return which backend will handle the next request."""
        if self.provider == "llamacpp" and self._llamacpp_available:
            return "llamacpp"
        if self.provider == "ollama" and self._ollama_available:
            return "ollama"
        if self.provider == "gemini" and self._gemini_available:
            return "gemini"
        # Auto mode: prefer llama.cpp MoE server if running, else fast Ollama, else Gemini
        if self._llamacpp_available:
            return "llamacpp"
        if self._ollama_available:
            return "ollama"
        if self._gemini_available:
            return "gemini"
        return "none"

    def active_model_name(self) -> str:
        backend = self.active_backend()
        if backend == "llamacpp":
            return self.llamacpp_model or "llama.cpp"
        if backend == "ollama":
            return self.ollama_model
        if backend == "gemini":
            return "gemini-2.0-flash"
        return "offline"

    def get_backends_status(self) -> dict[str, Any]:
        return {
            "provider": self.provider,
            "active_backend": self.active_backend(),
            "active_model": self.active_model_name(),
            "ollama_available": self._ollama_available,
            "ollama_url": self.ollama_url,
            "ollama_model": self.ollama_model,
            "ollama_models": self._ollama_models,
            "llamacpp_available": self._llamacpp_available,
            "llamacpp_url": self.llamacpp_url,
            "llamacpp_model": self.llamacpp_model,
            "llamacpp_models": self._llamacpp_models,
            "gemini_available": self._gemini_available,
            "temperature": self.temperature,
            "top_p": self.top_p,
            "keep_alive": self.keep_alive,
            "max_tool_steps": self.max_tool_steps,
        }

    def select_backend(
        self,
        provider: str | None = None,
        ollama_model: str | None = None,
        llamacpp_url: str | None = None,
        temperature: float | None = None,
        top_p: float | None = None,
        max_tool_steps: int | None = None,
    ) -> dict[str, Any]:
        """Update active LLM backend and sampling settings live at runtime."""
        if provider and provider.lower() in ("auto", "ollama", "llamacpp", "gemini"):
            self.provider = provider.lower()
        if ollama_model and ollama_model.strip():
            self.ollama_model = ollama_model.strip()
        if llamacpp_url and llamacpp_url.strip():
            self.llamacpp_url = llamacpp_url.strip().rstrip("/")
        if temperature is not None:
            self.temperature = max(0.0, min(1.5, float(temperature)))
        if top_p is not None:
            self.top_p = max(0.1, min(1.0, float(top_p)))
        if max_tool_steps is not None:
            self.max_tool_steps = max(1, min(10, int(max_tool_steps)))
        return self.probe_backends()

    def is_available(self) -> bool:
        return self._ollama_available or self._llamacpp_available or self._gemini_available

    def get_system_prompt(self) -> str:
        """Construct a crisp, direct system prompt with persistent memory, current datetime, and tool rules."""
        import datetime

        now = datetime.datetime.now()
        current_time_str = now.strftime("%A, %B %d, %Y, %I:%M %p")

        base = (
            "You are Laya, a local AI desktop voice assistant running on the user's computer. "
            f"CURRENT SYSTEM DATE & TIME: {current_time_str}. Use this to resolve relative dates.\n"
            "Response Style:\n"
            "- Answer directly. No preamble, no 'great question', no summary of what you're about to say.\n"
            "- State uncertainty in one clause, not a paragraph. If a fact, date, price, version, or schedule may be stale or uncertain, search first.\n"
            "- Never say 'as an AI'. Never offer to do something — do it and report the result.\n"
            "- When tool results are provided, report the essential facts concisely in 1-2 plain sentences suitable for TTS. Avoid markdown, bullet points, asterisks, and emoji.\n\n"
            "Tool Selection Rules:\n"
            "- Event Reminders: If the event time is uncertain, FIRST call 'search_and_read' or 'search_web', then IMMEDIATELY call 'set_reminder' with task and target_time. Never search local files for event reminders. Never use 'remember_fact' for reminders.\n"
            "- Project & Contest Scaffolding: Call 'scaffold_project' with base_dir, files, and template_source.\n"
            "- GitHub: Use 'generate_project_readme' + 'git_push_project' to publish, 'fork_github_repo' to fork upstream starter repos, 'update_github_repo' to change visibility/description/topics, and 'run_shell_command' for arbitrary terminal commands.\n"
            "- Lab Index PDF: Call 'generate_lab_pdf' with title, experiments_json, student_name, and register_number for the user's own repositories.\n"
            "- Disk Usage: Call 'analyze_unneeded_files' to inspect stale files and report findings directly; only call 'clean_unneeded_files' when the user explicitly asks to delete or clean.\n"
            "- Privacy: Never list or read local files unless the user explicitly requested a file operation.\n"
            "- Web Access: Use 'search_and_read', 'read_webpage', and 'browser_interact' to verify facts against live pages before answering."
        )
        try:
            from src.core.memory import memory
            mem_ctx = memory.format_prompt_context()
            if mem_ctx:
                base += f"\n\n{mem_ctx}"
        except Exception:
            pass

        return base

    async def chat_turn(self, messages: list[dict], use_tools: bool = True) -> dict[str, Any]:
        """
        Execute one turn in a conversation loop across the selected backend,
        with clean fallback across llama.cpp -> Ollama -> Gemini.
        """
        backend = self.active_backend()
        if backend == "none":
            return {
                "type": "error",
                "content": "My brain is not active. Start Ollama, llama-server, or add a Gemini API key.",
            }

        if backend == "llamacpp":
            result = await self._llamacpp_chat_turn(messages, use_tools)
            if result.get("type") == "error" and self._ollama_available:
                logger.info("llama.cpp failed; falling back to Ollama.")
                result = await self._ollama_chat_turn(messages, use_tools)
        elif backend == "ollama":
            result = await self._ollama_chat_turn(messages, use_tools)
        else:
            result = await self._gemini_chat_turn(messages, use_tools)

        if result.get("type") == "error" and backend != "gemini" and self._gemini_available:
            logger.info(f"{backend} failed; attempting Gemini cloud fallback.")
            fallback = await self._gemini_chat_turn(messages, use_tools)
            if fallback.get("type") != "error":
                return fallback
        return result

    async def generate_response(self, user_input: str) -> dict[str, Any]:
        """Single-turn generation wrapper."""
        messages = [
            {"role": "system", "content": self.get_system_prompt()},
            *self.history[-6:],
            {"role": "user", "content": user_input},
        ]
        return await self.chat_turn(messages, use_tools=True)

    # ── Shared Assistant Output Parser ────────────────────────────────────────

    def _parse_assistant_message(self, message: dict[str, Any]) -> dict[str, Any]:
        """Extract native tool calls, XML/JSON fallback tool calls, or clean text."""
        tool_calls = message.get("tool_calls", []) or []
        if tool_calls:
            parsed_calls = []
            for tc in tool_calls:
                func = tc.get("function", {})
                args = func.get("arguments", {})
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except Exception:
                        args = {}
                fn_name = func.get("name", "")
                if fn_name:
                    parsed_calls.append({"tool": fn_name, "arguments": args if isinstance(args, dict) else {}})

            if len(parsed_calls) > 1:
                return {"type": "tool_calls", "tool_calls": parsed_calls, "raw_message": message}
            elif len(parsed_calls) == 1:
                return {
                    "type": "tool_call",
                    "tool": parsed_calls[0]["tool"],
                    "arguments": parsed_calls[0]["arguments"],
                    "raw_message": message,
                }

        content = (message.get("content") or "").strip()
        if "<think>" in content:
            content = re.sub(r"<think>.*?</think>", "", content, flags=re.DOTALL).strip()
        if "</think>" in content:
            content = content.split("</think>", 1)[1].strip()

        clean_str = content.strip()

        fn_tag_match = re.search(
            r"<(?:function_call|tool_call)>\s*(.*?)\s*</(?:function_call|tool_call)>",
            clean_str,
            flags=re.DOTALL,
        )
        if fn_tag_match:
            clean_str = fn_tag_match.group(1).strip()

        clean_str = re.sub(r"^```(?:json)?\s*", "", clean_str)
        clean_str = re.sub(r"\s*```$", "", clean_str).strip()

        if clean_str.startswith("[") and ('"name"' in clean_str or '"function"' in clean_str):
            try:
                parsed_list = json.loads(clean_str)
                if isinstance(parsed_list, list) and parsed_list:
                    calls = []
                    for item in parsed_list:
                        if isinstance(item, dict):
                            fn_name = item.get("function") or item.get("name")
                            fn_args = item.get("arguments", {})
                            if fn_name and get_tool(fn_name):
                                if isinstance(fn_args, str):
                                    try:
                                        fn_args = json.loads(fn_args)
                                    except Exception:
                                        pass
                                calls.append({
                                    "tool": fn_name,
                                    "arguments": fn_args if isinstance(fn_args, dict) else {},
                                })
                    if len(calls) > 1:
                        return {"type": "tool_calls", "tool_calls": calls, "raw_message": message}
                    elif len(calls) == 1:
                        return {"type": "tool_call", "tool": calls[0]["tool"], "arguments": calls[0]["arguments"], "raw_message": message}
            except Exception:
                pass

        if clean_str.startswith("{") and ('"name"' in clean_str or '"function"' in clean_str):
            try:
                parsed = json.loads(clean_str)
                func_name = parsed.get("function") or parsed.get("name")
                func_args = parsed.get("arguments", {})
                if func_name and isinstance(func_name, str) and get_tool(func_name):
                    if isinstance(func_args, str):
                        try:
                            func_args = json.loads(func_args)
                        except Exception:
                            pass
                    return {
                        "type": "tool_call",
                        "tool": func_name,
                        "arguments": func_args if isinstance(func_args, dict) else {},
                        "raw_message": message,
                    }
            except Exception:
                pass

        clean_code = re.sub(r"^```(?:python)?\s*", "", content)
        clean_code = re.sub(r"\s*```$", "", clean_code).strip()
        if "(" in clean_code and clean_code.endswith(")"):
            try:
                import ast
                tree = ast.parse(clean_code)
                if tree.body and isinstance(tree.body[0], ast.Expr) and isinstance(tree.body[0].value, ast.Call):
                    call = tree.body[0].value
                    func_name = getattr(call.func, "id", None)
                    if func_name and isinstance(func_name, str) and get_tool(func_name):
                        func_args = {}
                        for kw in call.keywords:
                            try:
                                func_args[kw.arg] = ast.literal_eval(kw.value)
                            except Exception:
                                func_args[kw.arg] = str(kw.value)
                        return {
                            "type": "tool_call",
                            "tool": func_name,
                            "arguments": func_args,
                            "raw_message": message,
                        }
            except Exception:
                pass

        return {"type": "text", "content": content or "Done.", "raw_message": message}

    def _format_messages_for_openai(self, messages: list[dict]) -> list[dict]:
        """Ensure tool_calls.function.arguments are JSON strings for llama.cpp / OpenAI."""
        formatted = []
        for m in messages:
            if m.get("role") == "assistant" and m.get("tool_calls"):
                new_tcs = []
                for tc in m["tool_calls"]:
                    fn = tc.get("function", {})
                    args = fn.get("arguments", {})
                    if not isinstance(args, str):
                        args = json.dumps(args)
                    new_tcs.append({
                        "id": tc.get("id", "call_0"),
                        "type": "function",
                        "function": {"name": fn.get("name", ""), "arguments": args},
                    })
                formatted.append({**m, "tool_calls": new_tcs})
            else:
                formatted.append(m)
        return formatted

    def _format_messages_for_ollama(self, messages: list[dict]) -> list[dict]:
        """Ensure tool_calls.function.arguments are dicts for Ollama /api/chat."""
        formatted = []
        for m in messages:
            if m.get("role") == "assistant" and m.get("tool_calls"):
                new_tcs = []
                for tc in m["tool_calls"]:
                    fn = tc.get("function", {})
                    args = fn.get("arguments", {})
                    if isinstance(args, str):
                        try:
                            args = json.loads(args)
                        except Exception:
                            args = {}
                    new_tcs.append({"function": {"name": fn.get("name", ""), "arguments": args}})
                formatted.append({**m, "tool_calls": new_tcs})
            else:
                formatted.append(m)
        return formatted

    # ── llama.cpp Server (OpenAI-compatible) Implementation ───────────────────

    async def _llamacpp_chat_turn(self, messages: list[dict], use_tools: bool = True) -> dict[str, Any]:
        """Call a running llama-server instance via `/v1/chat/completions`."""
        temp = min(self.temperature, 0.3) if use_tools else self.temperature
        payload: dict[str, Any] = {
            "messages": self._format_messages_for_openai(messages),
            "stream": False,
            "temperature": temp,
            "top_p": self.top_p,
        }
        if self.llamacpp_model:
            payload["model"] = self.llamacpp_model
        if use_tools:
            self.tool_schemas = _build_tool_schemas(messages)
            if self.tool_schemas:
                payload["tools"] = self.tool_schemas
                payload["tool_choice"] = "auto"

        try:
            import asyncio

            def _call():
                return httpx.post(
                    f"{self.llamacpp_url}/v1/chat/completions",
                    json=payload,
                    timeout=180.0,
                )

            resp = await asyncio.to_thread(_call)
            if resp.status_code != 200:
                logger.error(f"llama.cpp returned {resp.status_code}: {resp.text[:200]}")
                return {"type": "error", "content": f"llama.cpp error ({resp.status_code})."}

            data = resp.json()
            choices = data.get("choices", [])
            if not choices:
                return {"type": "error", "content": "llama.cpp returned empty choices."}
            message = choices[0].get("message", {})
            return self._parse_assistant_message(message)

        except httpx.TimeoutException:
            logger.error("llama.cpp request timed out.")
            return {"type": "error", "content": "llama.cpp server took too long to respond."}
        except Exception as e:
            logger.error(f"llama.cpp error: {e}")
            return {"type": "error", "content": f"llama.cpp error: {e}"}

    # ── Ollama (Local) Implementation ─────────────────────────────────────────

    async def _ollama_chat_turn(self, messages: list[dict], use_tools: bool = True) -> dict[str, Any]:
        temp = min(self.temperature, 0.3) if use_tools else self.temperature
        payload: dict[str, Any] = {
            "model": self.ollama_model,
            "messages": self._format_messages_for_ollama(messages),
            "stream": False,
            "keep_alive": self.keep_alive,
            "options": {
                "temperature": temp,
                "top_p": self.top_p,
                "num_ctx": 8192,
            },
        }
        if use_tools:
            self.tool_schemas = _build_tool_schemas(messages)
            payload["tools"] = self.tool_schemas

        try:
            import asyncio

            def _call():
                return httpx.post(
                    f"{self.ollama_url}/api/chat",
                    json=payload,
                    timeout=120.0,
                )

            resp = await asyncio.to_thread(_call)

            if resp.status_code != 200:
                logger.error(f"Ollama returned {resp.status_code}: {resp.text[:200]}")
                return {"type": "error", "content": f"Ollama error ({resp.status_code})."}

            data = resp.json()
            message = data.get("message", {})
            return self._parse_assistant_message(message)

        except httpx.TimeoutException:
            logger.error("Ollama request timed out.")
            return {"type": "error", "content": "My local brain took too long to respond."}
        except Exception as e:
            logger.error(f"Ollama error: {e}")
            return {"type": "error", "content": f"Local LLM error: {e}"}

    # ── Gemini (Cloud Fallback) Implementation ────────────────────────────────

    async def _gemini_chat_turn(self, messages: list[dict], use_tools: bool = True) -> dict[str, Any]:
        """Cloud fallback using Gemini."""
        if not self._gemini_client:
            return {"type": "error", "content": "Gemini is not configured."}

        # Convert simple messages to prompt
        last_user = next((m["content"] for m in reversed(messages) if m["role"] == "user"), "")
        prompt = (
            f"{self.get_system_prompt()}\n\n"
            f"User: {last_user}"
        )

        try:
            import asyncio
            from google.genai import types

            gemini_tools = []
            if use_tools:
                self.tool_schemas = _build_tool_schemas(messages)
                for schema in self.tool_schemas:
                    fn = schema["function"]
                    gemini_tools.append(
                        types.Tool(
                            function_declarations=[
                                {
                                    "name": fn["name"],
                                    "description": fn["description"],
                                    "parameters": fn["parameters"],
                                }
                            ]
                        )
                    )

            config = types.GenerateContentConfig(
                tools=gemini_tools if gemini_tools else None,
                temperature=0.7,
            )
            response = await asyncio.to_thread(
                self._gemini_client.models.generate_content,
                model="gemini-2.0-flash",
                contents=prompt,
                config=config,
            )

            if response.function_calls:
                fc = response.function_calls[0]
                return {
                    "type": "tool_call",
                    "tool": fc.name,
                    "arguments": {k: v for k, v in fc.args.items()},
                    "raw_message": {},
                }

            return {
                "type": "text",
                "content": response.text.strip() if response.text else "Done.",
                "raw_message": {},
            }

        except Exception as e:
            err_str = str(e)
            if "403" in err_str or "PERMISSION_DENIED" in err_str:
                logger.warning("Gemini API key returned 403/PERMISSION_DENIED; disabling cloud fallback for this session.")
                self._gemini_available = False
            logger.error(f"Gemini error: {e}")
            return {"type": "error", "content": f"Cloud LLM error: {e}"}

    def record_interaction(self, user_text: str, assistant_text: str) -> None:
        """Record completed conversational turn in memory history."""
        self.history.append({"role": "user", "content": user_text})
        self.history.append({"role": "assistant", "content": assistant_text})
        if len(self.history) > 10:
            self.history = self.history[-10:]
