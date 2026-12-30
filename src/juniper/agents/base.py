"""A small manual tool-use loop on the Claude Messages API.

Each agent supplies a system prompt, tool definitions and a handler per tool. Handlers
return plain dicts; a RuleError becomes an error tool result the model can explain to
the person. Any other failure ends the turn so the router can hand off to the baker.
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import date, timedelta
from typing import Any

import anthropic

from juniper.config import Settings, get_secrets
from juniper.models import Direction, Message
from juniper.services import activity, rules
from juniper.services.rules import RuleError
from juniper.utils import clock, formatting

log = logging.getLogger("juniper.agents")

MAX_TOOL_ROUNDS = 10
FALLBACK_BETA = "server-side-fallback-2026-07-01"

_client: anthropic.Anthropic | None = None


def client() -> anthropic.Anthropic:
    global _client
    if _client is None:
        _client = anthropic.Anthropic()
    return _client


class AgentUnavailable(RuntimeError):
    """The agent could not produce a reply (API error, refusal, runaway loop)."""


@dataclass
class Tool:
    name: str
    description: str
    properties: dict[str, Any]
    handler: Callable[..., dict]
    required: list[str] = field(default_factory=list)

    def definition(self) -> dict:
        return {
            "name": self.name,
            "description": self.description,
            "input_schema": {
                "type": "object",
                "properties": self.properties,
                "required": self.required,
                "additionalProperties": False,
            },
        }


ITEMS_SCHEMA = {
    "type": "array",
    "description": "Items to order. Use menu keys from get_menu.",
    "items": {
        "type": "object",
        "properties": {
            "item_key": {"type": "string", "description": "Menu item key, for example white_sandwich"},
            "quantity": {"type": "integer", "minimum": 1},
            "variant": {"type": "string", "description": "Required when the item has variants, for example Hot"},
        },
        "required": ["item_key", "quantity"],
        "additionalProperties": False,
    },
}


PICKUP_TIME_SCHEMA = {
    "type": "string",
    "description": "Pickup time in 24-hour HH:MM, inside that day's pickup window, for example 15:00",
}


def history_to_messages(history: list[Message]) -> list[dict]:
    """Turn stored texts into alternating user / assistant turns."""
    turns: list[dict] = []
    for msg in history:
        role = "user" if msg.direction == Direction.inbound else "assistant"
        text = msg.body
        if msg.direction == Direction.outbound and msg.author == "system":
            text = f"[Automatic message sent by Juniper] {text}"
        elif msg.direction == Direction.outbound and msg.author == "baker":
            text = f"[Sent by the baker herself] {text}"
        elif msg.direction == Direction.outbound and msg.tools_used:
            text = f"[Looked up before this reply: {'; '.join(msg.tools_used)}]\n{text}"
        if turns and turns[-1]["role"] == role:
            turns[-1]["content"] += "\n\n" + text
        else:
            turns.append({"role": role, "content": text})
        if msg.direction == Direction.inbound and msg.tools_used:
            # The baker's words to a connected customer: handled with no text back to her.
            turns.append({"role": "assistant", "content": f"[Done, no text back: {'; '.join(msg.tools_used)}]"})
    while turns and turns[0]["role"] != "user":
        turns.pop(0)
    return turns


HISTORY_NOTE = """About the conversation history:
- Earlier replies start with a bracketed note of the tools you used for them; the person never saw \
those notes. When an earlier reply says something was done, it was done through a tool, and the list of \
completed actions below is the record. Do not doubt it or ask the person to double-check it.
- Each earlier reply was right for the moment it was sent. New orders and automatic messages arrive \
between turns, so data can change after you answered. That is not a mistake: do not point it out, \
apologize for it, or add corrections about earlier replies. Answer only the latest message. Only revisit an earlier reply if the person asks about it.
- Never comment on how you got an answer (memory, lookups, checks). Just give the answer.
- Facts about orders, customers, dates and prices always come from a tool call made for the current \
message, never from earlier replies.
- If the latest message only declines an offer or closes the chat ("no", "nope", "that's all", \
"thanks"), call no tools and reply with one short friendly line, such as "Sounds good, let me know if \
you need anything else!" If a proposal is waiting for a yes, a "no" means discard it first."""


def done_context(lines: list[str]) -> str:
    if not lines:
        return "Actions completed in this chat in the last week: none."
    return "Actions completed in this chat in the last week:\n" + "\n".join(f"- {line}" for line in lines)


def date_context(settings: Settings) -> str:
    """Today's date plus the next two weeks, so the model can map 'next Tuesday' to a date."""
    now = clock.now()
    today = rules.local_today(settings, now)
    local = now.astimezone(settings.timezone)
    lines = [
        f"Current local time: {formatting.format_datetime(now, settings)} ({local.strftime('%Y-%m-%d %H:%M')}, {settings.timezone.key})."
    ]
    lines.append("Upcoming dates:")
    for offset in range(15):
        day = today + timedelta(days=offset)
        window = rules.window_for_date(settings, day)
        note = rules.closed_note(settings, day)
        if window:
            tag = f"pickup {window.label}"
        elif note is not None:
            tag = "closed" + (f": {note}" if note else "")
        else:
            tag = "no pickup"
        lines.append(f"- {day.isoformat()} {day.strftime('%A')} ({tag})")
    lines.append(next_weekdays(today))
    return "\n".join(lines)


def next_weekdays(today: date) -> str:
    """What "next Wednesday" means: the first one after today, never the one a week later."""
    days = [today + timedelta(days=n) for n in range(1, 8)]
    return '"Next" or "this coming" with a weekday means: ' + ", ".join(f"{d:%A} {d.isoformat()}" for d in days) + "."


def parse_date(value: str) -> date:
    try:
        return date.fromisoformat(str(value).strip())
    except ValueError:
        raise RuleError(f"{value!r} is not a date in YYYY-MM-DD form.") from None


@dataclass
class AgentReply:
    text: str
    tools_used: list[str] = field(default_factory=list)  # for example "list_orders(status=['CREATED'])"


def describe_call(name: str, args: dict | None) -> str:
    args = args or {}
    inner = ", ".join(f"{k}={v!r}" for k, v in args.items())
    return f"{name}({inner})"


def run_agent(system: str, messages: list[dict], tools: list[Tool]) -> AgentReply:
    """Run the tool loop until the model answers. Returns the reply and the tools it used."""
    secrets = get_secrets()
    by_name = {t.name: t for t in tools}
    definitions = [t.definition() for t in tools]
    messages = list(messages)
    used: list[str] = []

    for _ in range(MAX_TOOL_ROUNDS):
        started = time.monotonic()
        try:
            response = client().beta.messages.create(
                model=secrets.model,
                max_tokens=8000,
                system=system,
                messages=messages,
                tools=definitions,
                output_config={"effort": secrets.effort},
                betas=[FALLBACK_BETA],
                fallbacks="default",
            )
        except anthropic.APIError as exc:
            log.exception("Claude API error")
            raise AgentUnavailable(f"Claude API error: {exc}") from exc

        activity.model_called(response, time.monotonic() - started)

        if response.stop_reason == "refusal":
            raise AgentUnavailable("The model declined to answer.")

        messages.append({"role": "assistant", "content": response.content})

        if response.stop_reason == "pause_turn":
            continue
        if response.stop_reason != "tool_use":
            text = "\n".join(b.text for b in response.content if b.type == "text").strip()
            return AgentReply(text, used)

        results = []
        for block in response.content:
            if block.type != "tool_use":
                continue
            tool = by_name.get(block.name)
            started = time.monotonic()
            try:
                if tool is None:
                    raise RuleError(f"Unknown tool {block.name}.")
                output = tool.handler(**(block.input or {}))
                results.append(
                    {"type": "tool_result", "tool_use_id": block.id, "content": json.dumps(output, default=str)}
                )
            except RuleError as exc:
                results.append({"type": "tool_result", "tool_use_id": block.id, "content": str(exc), "is_error": True})
            except TypeError as exc:  # bad arguments from the model
                results.append(
                    {
                        "type": "tool_result",
                        "tool_use_id": block.id,
                        "content": f"Invalid arguments: {exc}",
                        "is_error": True,
                    }
                )
            used.append(describe_call(block.name, block.input) + (" failed" if results[-1].get("is_error") else ""))
            activity.tool_called(
                describe_call(block.name, block.input),
                results[-1]["content"],
                time.monotonic() - started,
                failed=bool(results[-1].get("is_error")),
            )
            log.info("tool %s(%s) -> %s", block.name, block.input, results[-1]["content"][:300])
        messages.append({"role": "user", "content": results})

    raise AgentUnavailable("The agent used too many steps without answering.")
