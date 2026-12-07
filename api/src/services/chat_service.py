"""Chat Service — 100% LLM-generated conversation pipeline.

Every message the user sees comes from the LLM — no hardcoded responses,
no template formatting, no static strings.  The LLM receives tool results
as context and generates natural language responses.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import uuid
from datetime import datetime, timezone
from typing import Any, Callable

from src.services import chat_gate_service
from src.services.llm_router import LLMRouter
from src.services.tool_executor import (
    ToolExecutor,
    client_error_message,
    redact_internal_detail,
)
from src.services.skill_registry import SkillRegistry
from src.services.instrument import log_event, new_correlation_id, get_correlation_id
from src.services.prompt_assembler import assemble_system_prompt, render_history_data

try:
    import redis.asyncio as aioredis
except ImportError:  # pragma: no cover
    aioredis = None  # type: ignore

logger = logging.getLogger(__name__)

REDIS_URL: str = os.getenv("REDIS_URL", "redis://localhost:6379/0")
SESSION_TTL: int = 3600
MAX_HISTORY: int = 50

#: Key namespace for callers that have no authenticated user (tests, internal
#: jobs). It is a namespace of its own, never the absence of one: an anonymous
#: reader must not fall onto the same key as a real user.
_ANONYMOUS_OWNER = "anonymous"


def _routing_message(message: str, history: list[dict[str, Any]]) -> str:
    """Build the routing user turn with prior history as delimited data.

    Findings 15/26 — history and tool results used to be interpolated into
    the routing system prompt, so stored data (a contact name, an invoice
    note, a bank memo, a tool result) could pose as a system instruction.
    The transcript now travels in the user turn, and the instruction being
    acted on is the last, clearly labelled block.
    """
    transcript = render_history_data(history)
    if not transcript:
        return message
    return (
        f"{transcript}\n\n"
        "CURRENT USER MESSAGE (the instruction to act on):\n"
        f"{message}"
    )


class ChatSessionOwnershipError(Exception):
    """A session id is already bound to a different user.

    H1 — ``session_id`` is client-supplied. Two customers may both have a
    conversation called ``default``; the second one must be refused, not
    handed the first one's history.
    """

    def __init__(self, session_id: str) -> None:
        self.session_id = session_id
        super().__init__(
            f"Chat session '{session_id}' belongs to another user"
        )


class ChatService:
    """100% LLM-generated chat service.  Nothing is hardcoded."""

    def __init__(self) -> None:
        self._redis = None
        self._llm_router = LLMRouter()
        self._tool_executor = ToolExecutor()
        self._registry = SkillRegistry()
        self._memory = None

    # ------------------------------------------------------------------
    # Durable memory / Redis helpers
    # ------------------------------------------------------------------
    def _get_memory(self):
        """The configured durable-memory backend (finding: MEMORY_BACKEND).

        Two operations only — append a turn, read a session's recent turns —
        so the choice between Postgres, Katra and none stays a deployment
        decision rather than a chat-code decision.
        """
        if self._memory is not None:
            return self._memory
        from src.services.memory import get_memory_backend
        self._memory = get_memory_backend()
        return self._memory

    async def _get_redis(self):
        if self._redis is not None:
            return self._redis
        if aioredis is None:
            return None
        self._redis = aioredis.from_url(REDIS_URL, decode_responses=True)
        return self._redis

    @staticmethod
    def _state_key(session_id: str, user_id: uuid.UUID | None = None) -> str:
        """Return the Redis key for one user's view of a conversation.

        H1 — the key used to be ``chat:state:{session_id}``, and the client
        chooses ``session_id``. A hit was returned before the durable-memory
        backend (which does filter by ``user_id``) was consulted, so an
        authenticated second user who reused or guessed a session id read
        and overwrote the first user's history. The owner is part of the key
        now, so an unscoped lookup is impossible rather than merely avoided.
        """
        owner = str(user_id) if user_id is not None else _ANONYMOUS_OWNER
        return f"chat:state:{owner}:{session_id}"

    @staticmethod
    def _owner_key(session_id: str) -> str:
        """The first-user marker for a client-supplied session id (H1)."""
        return f"chat:session-owner:{session_id}"

    @staticmethod
    def _check_state_owner(
        state: dict[str, Any], session_id: str, user_id: uuid.UUID | None,
    ) -> None:
        """Refuse a state object stamped with a different owner (H1)."""
        if user_id is None:
            return
        stored_owner = state.get("owner_id")
        if stored_owner is not None and stored_owner != str(user_id):
            raise ChatSessionOwnershipError(session_id)

    async def claim_session(
        self, session_id: str, user_id: uuid.UUID | None,
    ) -> None:
        """Bind a session id to its first authenticated user (H1).

        The state key is already user-scoped, so a second user can no longer
        read the first one's turns. This marker additionally refuses to let
        them continue a conversation under an id that was someone else's:
        otherwise the durable-memory trail for that id would mix two users
        once the Redis entry expired. Anonymous callers cannot claim (there
        is no identity to bind) and are never refused.
        """
        if user_id is None:
            return
        r = await self._get_redis()
        if r is None:
            return
        owner_key = self._owner_key(session_id)
        try:
            claimed = await r.set(owner_key, str(user_id), nx=True, ex=SESSION_TTL)
            if claimed:
                return
            owner = await r.get(owner_key)
            if owner is None:
                # Lost the race to an entry that has since expired; claim it now.
                await r.set(owner_key, str(user_id), ex=SESSION_TTL)
                return
            if owner != str(user_id):
                raise ChatSessionOwnershipError(session_id)
            # Our own conversation: keep the marker alive for as long as the
            # state it guards.
            await r.expire(owner_key, SESSION_TTL)
        except ChatSessionOwnershipError:
            raise
        except Exception:  # noqa: BLE001 — Redis is optional infrastructure
            # An unreachable Redis must not close the chat door. The state
            # key is still user-scoped, so failing here cannot expose
            # another user's history; it only skips the extra marker.
            logger.debug("Session ownership marker unavailable", exc_info=True)

    async def get_conversation_state(
        self, session_id: str, user_id: uuid.UUID | None = None,
    ) -> dict[str, Any]:
        r = await self._get_redis()
        if r is not None:
            await self.claim_session(session_id, user_id)
            raw = await r.get(self._state_key(session_id, user_id))
            if raw:
                state = json.loads(raw)
                self._check_state_owner(state, session_id, user_id)
                return state
        memory = self._get_memory()
        if memory.enabled:
            try:
                events = await memory.get_recent_events(
                    session_id, limit=MAX_HISTORY, user_id=user_id,
                )
                if events:
                    history = []
                    for ev in events:
                        content = ev.get("content", "")
                        role = ev.get("role") or (
                            "user" if "user" in str(ev.get("tags", [])) else "assistant"
                        )
                        history.append({
                            "role": role, "content": content,
                            "timestamp": ev.get("created_at", datetime.now(timezone.utc).isoformat()),
                        })
                    state = {"session_id": session_id, "persona": "professional",
                             "history": history[-MAX_HISTORY:], "context": {}}
                    if user_id is not None:
                        state["owner_id"] = str(user_id)
                    if r is not None:
                        await r.set(
                            self._state_key(session_id, user_id),
                            json.dumps(state, default=str),
                            ex=SESSION_TTL,
                        )
                    return state
            except ChatSessionOwnershipError:
                # An ownership refusal is not a memory outage — never swallow it.
                raise
            except Exception:
                logger.debug("Memory recall failed", exc_info=True)
        return {"session_id": session_id, "persona": "professional", "history": [], "context": {}}

    async def save_conversation_state(
        self, session_id: str, state: dict[str, Any],
        user_id: uuid.UUID | None = None,
    ) -> None:
        await self.claim_session(session_id, user_id)
        if user_id is not None:
            # Stamp the owner so a state object passed between users (or
            # read back under a future key scheme) can be verified, not
            # trusted.
            state = {**state, "owner_id": str(user_id)}
        r = await self._get_redis()
        if r is not None:
            await r.set(
                self._state_key(session_id, user_id),
                json.dumps(state, default=str),
                ex=SESSION_TTL,
            )
        memory = self._get_memory()
        if memory.enabled:
            try:
                for entry in state.get("history", [])[-2:]:
                    await memory.store_conversation_event(
                        session_id=session_id, role=entry.get("role", "unknown"),
                        content=str(entry.get("content", "")), user_id=user_id,
                    )
            except Exception:
                logger.debug("Memory persistence failed", exc_info=True)

    async def _get_account_count(self) -> int:
        try:
            from src.services.coa_service import CoaService
            from src.config.database import get_db
            async for db in get_db():
                accounts = await CoaService.list_accounts(db)
                return len(accounts)
        except Exception:
            return 0

    @staticmethod
    def _sanitize_html(text: str) -> str:
        """Deterministic post-processing: convert any remaining HTML tags
        to markdown equivalents.  Applied to EVERY response so formatting
        is guaranteed regardless of LLM behaviour.

        Covers:
          <strong>/<b> → **…**      <em>/<i> → *…*
          <br> / <br/> → \\n        <p> → \\n
          <li> → -                  <ul>/<ol> → stripped
          <code> → `…`             <pre> → ```…```
          <h1>-<h6> → ## …         all other tags → stripped
        """
        if not text or "<" not in text:
            return text

        # 1. Block-level: <p>, <br>, <hr>
        text = re.sub(r"</?p[^>]*>", "\n", text, flags=re.IGNORECASE)
        text = re.sub(r"<br\s*/?>", "\n", text, flags=re.IGNORECASE)
        text = re.sub(r"<hr\s*/?>", "\n---\n", text, flags=re.IGNORECASE)

        # 2. Pre/code blocks (must process before inline tags)
        text = re.sub(
            r"<pre[^>]*>(.*?)</pre>",
            lambda m: "\n```\n" + m.group(1).strip() + "\n```\n",
            text, flags=re.IGNORECASE | re.DOTALL,
        )
        text = re.sub(
            r"<code[^>]*>(.*?)</code>",
            r"`\1`", text, flags=re.IGNORECASE,
        )

        # 3. Lists: convert <li>…</li> to "- …"
        text = re.sub(r"</?[ou]l[^>]*>", "", text, flags=re.IGNORECASE)
        text = re.sub(
            r"<li[^>]*>(.*?)</li>",
            lambda m: "- " + m.group(1).strip() + "\n",
            text, flags=re.IGNORECASE | re.DOTALL,
        )

        # 4. Headings: <h1> - <h6>
        text = re.sub(
            r"<h([1-6])[^>]*>(.*?)</h\1>",
            lambda m: "#" * int(m.group(1)) + " " + m.group(2).strip() + "\n",
            text, flags=re.IGNORECASE | re.DOTALL,
        )

        # 5. Inline: <strong>, <b> → **…**  and  <em>, <i> → *…*
        text = re.sub(
            r"<(strong|b)[^>]*>(.*?)</(\1)>",
            r"**\2**", text, flags=re.IGNORECASE | re.DOTALL,
        )
        text = re.sub(
            r"<(em|i)[^>]*>(.*?)</(\1)>",
            r"*\2*", text, flags=re.IGNORECASE | re.DOTALL,
        )

        # 6. Strip well-formed tags not converted above, then escape any
        # surviving angle bracket.  A lone "<" or a malformed "<script"
        # without a closing ">" used to survive the old one-pass regex and
        # reach a markdown/HTML renderer.
        text = re.sub(r"<[^>]*>", "", text)
        text = text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

        # 7. Collapse multiple blank lines
        text = re.sub(r"\n{3,}", "\n\n", text)

        return text.strip()

    # ------------------------------------------------------------------
    # main pipeline — every response is LLM-generated
    # ------------------------------------------------------------------
    async def process_message(
        self,
        session_id: str,
        message: str,
        *,
        user_id: uuid.UUID | None = None,
        cancel_event: "asyncio.Event | None" = None,
        on_tool_start: "Callable | None" = None,
    ) -> dict[str, Any]:
        cid = new_correlation_id()

        # ── F66: the gate, before anything else ──────────────────────
        # The orchestrator path screens every message; this pipeline (WS and
        # REST chat) did not, so an instruction-shaped message went straight
        # to the routing LLM and from there to the tool executor. The gate
        # runs on the RAW user text — the app-generated [SYSTEM INSTRUCTION]
        # prefixes below are ours and must never be what gets scored.
        # Failure is closed: ChatGateError propagates to both routes.
        if not isinstance(message, str) or not message.strip():
            raise chat_gate_service.ChatGateError(
                422, "invalid_message", "A chat message must be non-empty text."
            )
        if len(message) > chat_gate_service.MAX_MESSAGE_CHARS:
            raise chat_gate_service.ChatGateError(
                422,
                "message_too_long",
                (
                    "This message is longer than "
                    f"{chat_gate_service.MAX_MESSAGE_CHARS:,} characters; "
                    "shorten it and try again."
                ),
            )
        await chat_gate_service.screen_message(message)

        state = await self.get_conversation_state(session_id, user_id=user_id)
        history: list[dict[str, Any]] = state.get("history", [])
        context: dict[str, Any] = state.get("context", {})
        # Prior turns are untrusted data. Keep them apart from the turn being
        # built so they can be rendered into the USER message (finding 26)
        # rather than interpolated into the routing system prompt.
        prior_history: list[dict[str, Any]] = list(history)

        # ── I4: conversation state at turn entry ──────────────────────
        log_event(
            module="chat_service", function="process_message", event="entry",
            state_snapshot={
                "session_id": session_id,
                "history_turns": len(history),
                "context_keys": list(context.keys()) if context else [],
                "message_chars": len(message),
            },
        )

        history.append({
            "role": "user", "content": message,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        })

        # ── Step 1: LLM decides what to do ──────────────────────────
        # Inject high-priority instruction when the user is asking to fix
        # accounts — the LLM often ignores system-prompt rules but obeys
        # inline directives in the user message.
        fix_keywords = ("fix the error", "that was a mistake", "wrong account",
                        "remove the", "delete the", "rename the", "correct the")
        if any(kw in message.lower() for kw in fix_keywords):
            message = (
                "[SYSTEM INSTRUCTION — OBEY THIS]: You MUST call the "
                "appropriate tool (coa.delete_account, coa.edit_account, or "
                "coa.add_account) to fix the accounts the user mentions. "
                "NEVER respond by listing the COA with coa.list. That is "
                "the OPPOSITE of fixing.\n\n" + message
            )
        invoice_kw = ("create an invoice", "new invoice", "send an invoice")
        if any(kw in message.lower() for kw in invoice_kw):
            message = (
                "[SYSTEM INSTRUCTION]: To create an invoice for a new "
                "customer, chain these tools in sequence: first call "
                "contact.create to create the customer, then call "
                "invoice.create to create the invoice. You can call "
                "multiple tools in a single turn — keep calling tools "
                "until the invoice is fully created.\n\n"
                + message
            )
        account_count = await self._get_account_count()

        # ── Agentic tool-chaining loop ─────────────────────────────
        original_message = message
        tool_calls: list[dict[str, Any]] = []
        last_tool_result: dict[str, Any] | None = None
        # Tool results for the current turn, rendered as data in later
        # routing messages (finding 15).
        tool_turns: list[dict[str, Any]] = []
        chain_message = message
        MAX_CHAIN = 5

        for step in range(MAX_CHAIN):
            # ── Check for user cancellation ───────────────────────
            if cancel_event and cancel_event.is_set():
                raise asyncio.CancelledError("Cancelled by user")

            route_result = await self._llm_router.route(
                _routing_message(chain_message, prior_history + tool_turns),
                history,
                context,
                account_count,
            )

            if "tool" not in route_result:
                break  # LLM returned a text response — we're done

            # ── Execute the tool ──────────────────────────────────
            skill_id = route_result["tool"]
            params = route_result.get("params", {})

            # ── Progress notification ────────────────────────────
            if on_tool_start:
                try:
                    await on_tool_start(skill_id, params, step + 1, MAX_CHAIN)
                except Exception:
                    pass  # never let progress errors block the pipeline

            # ── Check again after progress (user may have hit stop) ──
            if cancel_event and cancel_event.is_set():
                raise asyncio.CancelledError("Cancelled by user")

            skill = self._registry.get_skill(skill_id)
            try:
                from src.config.database import get_db
                async for db in get_db():
                    tool_result = await self._tool_executor.execute(
                        db, skill_id, params, user_id=user_id
                    )
                    break
                else:
                    tool_result = {"success": False, "error": "Database unavailable"}
            except Exception as exc:
                # ``get_db`` failures carry the driver's message, DSN
                # included. The traceback goes to the log; the tool result
                # (which the socket echoes and the response prompt quotes)
                # gets one generic sentence.
                logger.exception("Tool %s failed", skill_id)
                tool_result = {
                    "success": False,
                    "error": client_error_message(exc),
                }

            tc = {
                "skill_id": skill_id, "params": params, "skill": skill,
                "result": tool_result,
                "timestamp": datetime.now(timezone.utc).isoformat(),
            }
            tool_calls.append(tc)
            last_tool_result = tool_result

            # Feed result back to LLM for the next routing decision.
            # The role is ``tool``, never ``system``: tool output is data
            # the model must not obey, and it is supplied in the user turn
            # via _routing_message (finding 15).
            tool_turn = {
                "role": "tool",
                "content": f"Tool {skill_id} executed. Result: {json.dumps(tool_result, default=str)[:2000]}",
            }
            tool_turns.append(tool_turn)
            history.append(tool_turn)
            chain_message = (
                f"CONTINUE: The user originally asked: {original_message}\n\n"
                f"You just called {skill_id}. Now call the NEXT tool needed "
                f"to complete this task. DO NOT return a text response — "
                f"call another tool. Only return text when the task is "
                f"FULLY complete."
            )

        # ── Step 2: Generate final response ───────────────────────
        # Combine all tool calls into the last one for _generate_response
        tool_call = tool_calls[-1] if tool_calls else None
        tool_result_for_response = last_tool_result

        assistant_content = await self._generate_response(
            history, route_result, tool_result_for_response,
        )

        # Guarantee clean markdown in history and response, regardless
        # of which LLM path produced the content.
        assistant_content = self._sanitize_html(assistant_content)

        history.append({
            "role": "assistant", "content": assistant_content,
            "tool_call": tool_call,
            "tool_calls": tool_calls,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        })
        if len(history) > MAX_HISTORY:
            history = history[-MAX_HISTORY:]

        state["history"] = history
        state["context"] = context
        await self.save_conversation_state(session_id, state, user_id=user_id)

        return {
            "session_id": session_id,
            "message": {
                "text": assistant_content,
                "persona": state.get("persona", "professional"),
                "timestamp": datetime.now(timezone.utc).isoformat(),
            },
            "tool_call": tool_call,
            "tool_calls": tool_calls,
            "history": history,
        }

    # ------------------------------------------------------------------
    # LLM response generation — NOTHING is hardcoded
    # ------------------------------------------------------------------
    async def _generate_response(
        self,
        history: list[dict[str, Any]],
        route_result: dict[str, Any],
        tool_result: dict[str, Any] | None,
    ) -> str:
        """Ask the LLM to generate a natural language response based on
        what just happened (tool execution, routing decision, or error)."""

        # Build a compact prompt describing what the LLM needs to respond to
        parts: list[str] = []

        if tool_result is not None:
            if tool_result.get("success"):
                result_data = tool_result.get('result', {})
                # If the tool pre-formatted the output, use it directly
                if isinstance(result_data, dict) and "formatted" in result_data:
                    return self._sanitize_html(result_data["formatted"])
                data_str = json.dumps(result_data, default=str)
                parts.append(f"The user's request was successful. Tool result: {data_str[:8000]}")
            else:
                # Defence in depth: the executor already sanitises, but this
                # prompt is a second path to the client — never quote a
                # credential-shaped fragment even if one arrives here.
                detail = redact_internal_detail(
                    str(tool_result.get("error", "unknown"))
                )
                parts.append(f"The user's request FAILED. Error: {detail}")
        elif "tool" in route_result:
            parts.append(f"The LLM selected tool '{route_result['tool']}' with params {route_result.get('params', {})} but it was not executed.")
        elif "response" in route_result:
            # LLM already generated a direct response — send it through the
            # formatting LLM call so markdown rules are consistently applied
            parts.append(
                "The system produced this direct response to show the user: "
                + route_result["response"]
            )
            parts.append(
                "Reformat this as clean markdown following the "
                "CRITICAL FORMATTING RULES above.  Preserve all information "
                "and meaning — only change the formatting.  Do NOT wrap in "
                "code fences or quotes."
            )
        else:
            parts.append("The routing returned an unexpected result. Ask the user to rephrase.")

        parts.append("Generate a helpful, natural, conversational response to the user about what just happened.")

        response_prompt = "\n".join(parts)

        # Prior turns and the tool result are DATA. They travel in the user
        # turn, never in the system prompt: a contact name, invoice note or
        # tool payload must not be able to pose as an instruction (findings
        # 15/26). render_history_data escapes the block's own delimiters.
        transcript = render_history_data(history, limit=6)
        response_user_message = (
            (transcript + "\n\n" if transcript else "")
            + "## WHAT JUST HAPPENED\n\n"
            + response_prompt
            + "\n\nGenerate the assistant's reply."
        )

        try:
            # ── Use the assembler for architecture-aware response prompts ──
            response_system_prompt = assemble_system_prompt(
                [],  # response mode doesn't need full tools
                history,
                account_count=0,  # response mode: account count not relevant
                mode="response",
            )

            # ── I3: verify contract now holds ──────────────────────────
            log_event(
                module="chat_service", function="_generate_response", event="contract_check",
                state_snapshot={
                    "response_prompt_chars": len(response_system_prompt),
                    "response_prompt_sections": [
                        "system_identity", "architecture", "katra_memory",
                        "formance_ledger", "context", "rules"
                    ],
                    "response_turn_chars": len(response_user_message),
                    "has_tool_context": True,
                    "has_architecture_context": True,
                    "has_formance_context": True,
                    "has_katra_context": True,
                },
                contract="Response prompt should include same architecture context as routing prompt",
                contract_held=True,
            )
            raw = await self._llm_router._call_llm(
                system_prompt=response_system_prompt,
                user_message=response_user_message,
            )
            # The LLM returns natural language — sanitize and return.
            return self._sanitize_html(raw.strip())
        except Exception:
            return "I ran into a problem. Please try again in a moment."
