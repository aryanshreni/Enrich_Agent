"""Thin tool-calling loop over a Foundation Model API endpoint, traced with MLflow.

Usage:
    agent = ToolAgent(endpoint="databricks-claude-sonnet-5-5", tools=[...])
    result = agent.run(system_prompt, user_message, response_model=ReviewPacket)

Each tool is a plain Python callable plus a JSON schema for its arguments. Tools must be
read-only (UC metadata, read-only SQL, library and glossary lookups) or write only to the
artifact Volume; data changes happen in the executor after approval, never here.
"""
from __future__ import annotations

import json
import time
from dataclasses import dataclass, field
from typing import Any, Callable, TypeVar

import mlflow
import requests
from databricks.sdk.core import Config
from pydantic import BaseModel, ValidationError

T = TypeVar("T", bound=BaseModel)


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict[str, Any]  # JSON schema
    fn: Callable[..., Any]

    def spec(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {"name": self.name, "description": self.description, "parameters": self.parameters},
        }


@dataclass
class ToolAgent:
    endpoint: str
    tools: list[Tool] = field(default_factory=list)
    max_turns: int = 30
    max_repair_attempts: int = 2
    # databricks-claude-sonnet-5-5 rejects the temperature parameter, so it is only sent when set.
    temperature: float | None = None
    max_tokens: int = 16000

    request_timeout: int = 600

    def __post_init__(self) -> None:
        # Plain REST (OpenAI-compatible chat format) with SDK auth: no openai/httpx dependency.
        self._cfg = Config()
        self._by_name = {t.name: t for t in self.tools}

    @mlflow.trace(span_type="TOOL")
    def _call_tool(self, name: str, arguments: str) -> str:
        tool = self._by_name.get(name)
        if tool is None:
            return json.dumps({"error": f"unknown tool {name}"})
        try:
            args = json.loads(arguments or "{}")
            out = tool.fn(**args)
            return out if isinstance(out, str) else json.dumps(out, default=str)
        except Exception as e:  # tool errors go back to the model so it can recover
            return json.dumps({"error": f"{type(e).__name__}: {e}"})

    def _complete(self, messages: list[dict[str, Any]], use_tools: bool) -> Any:
        """Returns the assistant message as a dict: {content, tool_calls?}."""
        body: dict[str, Any] = {"messages": messages, "max_tokens": self.max_tokens}
        if self.temperature is not None:
            body["temperature"] = self.temperature
        if use_tools and self.tools:
            body["tools"] = [t.spec() for t in self.tools]
        url = f"{self._cfg.host.rstrip('/')}/serving-endpoints/{self.endpoint}/invocations"
        for attempt in range(3):
            r = requests.post(url, json=body, headers=self._cfg.authenticate(), timeout=self.request_timeout)
            if r.status_code in (429, 500, 502, 503, 504) and attempt < 2:
                time.sleep(5 * (attempt + 1))
                continue
            if r.status_code >= 300:
                raise RuntimeError(f"LLM call failed: {r.status_code} {r.text[:500]}")
            return r.json()["choices"][0]["message"]
        raise AssertionError("unreachable")

    @mlflow.trace(span_type="AGENT")
    def run(self, system_prompt: str, user_message: str, response_model: type[T] | None = None,
            extra_checks: Callable[[T], list[str]] | None = None) -> T | str:
        """extra_checks returns problems the schema cannot express (e.g. evidence must cite executed
        queries); they go back to the model through the same repair loop as schema errors."""
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": system_prompt},
            {"role": "user", "content": user_message},
        ]
        self._turns = 0
        content = self._until_answer(messages)
        if response_model is None:
            return content
        return self._parse_with_repair(messages, content, response_model, extra_checks)

    def _until_answer(self, messages: list[dict[str, Any]]) -> str:
        """Call the model, running any tool calls, until it answers with text. The turn budget is
        shared by the first answer and every repair round."""
        while self._turns < self.max_turns:
            self._turns += 1
            msg = self._complete(messages, use_tools=True)
            calls = msg.get("tool_calls") or []
            if not calls:
                return _text(msg.get("content"))
            messages.append({"role": "assistant", "content": msg.get("content") or "", "tool_calls": calls})
            for call in calls:
                messages.append({
                    "role": "tool",
                    "tool_call_id": call["id"],
                    "content": self._call_tool(call["function"]["name"], call["function"].get("arguments")),
                })
        raise RuntimeError(f"agent did not finish within {self.max_turns} turns")

    def _parse_with_repair(self, messages: list[dict[str, Any]], content: str, model: type[T],
                           extra_checks: Callable[[T], list[str]] | None = None) -> T:
        """Validate the final answer; on failure, send the errors back to the model."""
        for attempt in range(self.max_repair_attempts + 1):
            try:
                parsed = model.model_validate_json(_strip_fences(content))
                problems = extra_checks(parsed) if extra_checks else []
                if not problems:
                    return parsed
                errors = json.dumps(problems)
            except ValidationError as e:
                parsed, problems, errors = None, [], e.json(include_url=False)
            if attempt == self.max_repair_attempts:
                if parsed is None:
                    model.model_validate_json(_strip_fences(content))  # re-raise the ValidationError
                raise ValueError("packet failed checks after repair attempts: " + "; ".join(problems))
            messages += [
                {"role": "assistant", "content": content},
                {"role": "user", "content": "Your output failed validation. Fix every error (you may use the "
                                            "tools again) and return only the corrected JSON.\n" + errors},
            ]
            content = self._until_answer(messages)
        raise AssertionError("unreachable")


def _text(content: Any) -> str:
    """Message content can be a string or a list of content parts."""
    if isinstance(content, list):
        return "".join(p.get("text", "") for p in content if isinstance(p, dict))
    return content or ""


def _strip_fences(text: str) -> str:
    t = text.strip()
    if t.startswith("```"):
        t = t.split("\n", 1)[1] if "\n" in t else ""
        if t.rstrip().endswith("```"):
            t = t.rstrip()[:-3]
    return t.strip()
