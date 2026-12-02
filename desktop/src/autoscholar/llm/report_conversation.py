"""Persist bounded report-writing turns and append the next request to their prefix."""

import hashlib
import json
from dataclasses import asdict

from pydantic import BaseModel, ConfigDict, Field

from autoscholar.llm.models import (
    AssistantToolCallMessage,
    ChatMessage,
    ConversationMessage,
    LLMResult,
    ToolCall,
    ToolDefinition,
    ToolResultMessage,
)

MAX_HISTORY_BYTES = 256 * 1024
MAX_REPORT_CHARS = 16000


class ReportTurn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    inputs: list[str] = Field(min_length=1, max_length=4)
    call: ToolCall
    text: str
    reasoning: str | None = None


class ReportHistory(BaseModel):
    model_config = ConfigDict(extra="forbid")

    system: str
    tool_sha256: str
    seed: tuple[str, str] | None = None
    turns: list[ReportTurn] = Field(default_factory=list)

    def messages(self) -> list[ConversationMessage]:
        messages: list[ConversationMessage] = [ChatMessage(role="system", content=self.system)]
        if self.seed:
            messages.extend(
                [
                    ChatMessage(role="user", content=self.seed[0]),
                    ChatMessage(role="assistant", content=self.seed[1]),
                ]
            )
        for turn in self.turns:
            messages.extend(ChatMessage(role="user", content=text) for text in turn.inputs)
            messages.append(AssistantToolCallMessage((turn.call,), turn.text, turn.reasoning))
            messages.append(
                ToolResultMessage(
                    turn.call.id, "Report draft accepted for this turn. Treat it as history."
                )
            )
        return messages

    def record(self, inputs: list[str], result: LLMResult) -> "ReportHistory | None":
        turn = ReportTurn(
            inputs=inputs,
            call=result.tool_calls[0],
            text=result.text,
            reasoning=result.reasoning_content,
        )
        history = self.model_copy(update={"turns": [*self.turns, turn]})
        return history if len(history.model_dump_json().encode()) <= MAX_HISTORY_BYTES else None


class ReportContinuation(BaseModel):
    model_config = ConfigDict(extra="forbid")

    objective: str
    answer: str = Field(max_length=MAX_REPORT_CHARS)
    history: ReportHistory | None = None


def report_request(
    system: str,
    inputs: list[str],
    tool: ToolDefinition,
    continuation: ReportContinuation | None,
    *,
    history: ReportHistory | None = None,
) -> tuple[ReportHistory, list[ConversationMessage]]:
    tool_sha256 = hashlib.sha256(
        json.dumps(asdict(tool), ensure_ascii=False, sort_keys=True).encode()
    ).hexdigest()
    if history is None and continuation:
        history = continuation.history
    if (
        history is None
        or history.system != system
        or history.tool_sha256 != tool_sha256
        or len(history.model_dump_json().encode()) + sum(len(text.encode()) for text in inputs)
        > MAX_HISTORY_BYTES
    ):
        history = ReportHistory(
            system=system,
            tool_sha256=tool_sha256,
            seed=(
                (
                    "Previous goal, for context only: " + continuation.objective,
                    continuation.answer,
                )
                if continuation
                else None
            ),
        )
    messages = history.messages()
    messages.extend(ChatMessage(role="user", content=text) for text in inputs)
    return history, messages
