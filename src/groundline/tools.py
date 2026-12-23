"""Tools of other systems, reached over MCP and fenced in by policy.

The model sees only the tools listed in the policy file, and never the
arguments that decide whose data is touched: `customer_id` and
`idempotency_key` are cut out of the schemas and filled in by code.
"""

import json
import logging
import time
import tomllib
from collections.abc import Callable, Generator
from dataclasses import dataclass
from pathlib import Path
from string import Template
from typing import Any, Literal

import httpx2
import jsonschema
from mcp import Client
from pydantic import BaseModel, ConfigDict

from groundline.config import Settings
from groundline.telemetry import TOOL_CALLS, span

log = logging.getLogger("groundline.tools")

CUSTOMER = "customer_id"
KEY = "idempotency_key"
_HIDDEN = (CUSTOMER, KEY)
_MAX_RESULT = 8000

type Moment = Literal["queued", "done", "rejected", "failed"]
type Language = Literal["en", "ru"]

_MESSAGES: dict[Language, dict[Moment, str]] = {
    "en": {
        "queued": "I have passed your request to a colleague. Nothing has been changed yet: "
        "they will check it, and you will get the answer here.",
        "done": "Your request has been approved and carried out.",
        "rejected": "A colleague checked your request and could not approve it.",
        "failed": "Your request could not be completed automatically. A colleague will look at it.",
    },
    "ru": {
        "queued": "Я передал ваш запрос коллеге. Пока ничего не изменено: он всё проверит, "
        "и ответ придёт сюда.",
        "done": "Ваш запрос одобрен и выполнен.",
        "rejected": "Коллега проверил запрос и не смог его одобрить.",
        "failed": "Запрос не удалось выполнить автоматически. Им займётся коллега.",
    },
}


class ToolRefused(Exception):
    """The tool said no. The message comes from the tool and may be shown to the model."""


class Policy(BaseModel):
    model_config = ConfigDict(extra="forbid")

    policy: Literal["auto", "approve"]
    subject: list[str] = []
    preview: str | None = None
    always: bool = False
    messages: dict[Language, dict[Moment, str]] = {}

    def message(self, moment: Moment, language: Language, values: dict[str, Any]) -> str:
        """The customer's text. A template that lacks a value falls back to the general text."""
        template = self.messages.get(language, {}).get(moment)
        if template:
            try:
                return Template(template).substitute(values)
            except (KeyError, ValueError):
                log.warning("message %r cannot be filled in", moment)
        return _MESSAGES[language][moment]


def load_policies(path: Path) -> dict[str, Policy]:
    raw = tomllib.loads(path.read_text("utf-8"))
    policies = {name: Policy.model_validate(p) for name, p in raw.items()}
    for name, p in policies.items():
        if p.preview and (p.preview not in policies or policies[p.preview].policy != "auto"):
            raise ValueError(f"{name}: preview must name an auto tool")
        if p.always and p.policy != "auto":
            raise ValueError(f"{name}: only an auto tool can be called always")
    return policies


@dataclass(frozen=True, slots=True)
class ToolSpec:
    """A tool as the model sees it."""

    name: str
    description: str
    parameters: dict[str, Any]
    needs_customer: bool
    takes_key: bool

    def as_function(self) -> dict[str, Any]:
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": self.parameters,
            },
        }


class _Bearer(httpx2.Auth):
    def __init__(self, token: str) -> None:
        self._token = token

    def auth_flow(self, request: httpx2.Request) -> Generator[httpx2.Request, httpx2.Response]:
        request.headers["Authorization"] = f"Bearer {self._token}"
        yield request


class Toolbox:
    def __init__(
        self, connect: Callable[[], Client], policies: dict[str, Policy], *, timeout: float = 20
    ) -> None:
        self._connect = connect
        self._timeout = timeout
        self.policies = policies

    @classmethod
    def over_http(cls, url: str, token: str, policies: dict[str, Policy]) -> "Toolbox":
        return cls(lambda: Client(url, auth=_Bearer(token)), policies)

    async def specs(self) -> dict[str, ToolSpec]:
        async with self._connect() as client:
            listed = await client.list_tools()
        specs = {}
        for tool in listed.tools:
            policy = self.policies.get(tool.name)
            if policy is None:
                continue
            properties = tool.input_schema.get("properties", {})
            if policy.policy == "approve" and KEY not in properties:
                # Without a key a lost reply could mean paying twice.
                log.error("tool %s takes no %s and is not offered", tool.name, KEY)
                continue
            specs[tool.name] = ToolSpec(
                name=tool.name,
                description=" ".join((tool.description or "").split()),
                parameters=_without_hidden(tool.input_schema),
                needs_customer=CUSTOMER in properties,
                takes_key=KEY in properties,
            )
        return specs

    async def call(
        self, spec: ToolSpec, arguments: dict[str, Any], *, customer_id: str | None, key: str
    ) -> dict[str, Any]:
        """Raises ToolRefused if the tool declined; anything else means "outcome unknown"."""
        started = time.perf_counter()
        outcome = "error"
        try:
            with span(f"tool {spec.name}"):
                result = await self._call(spec, arguments, customer_id, key)
            outcome = "ok"
            return result
        except ToolRefused:
            outcome = "refused"
            raise
        finally:
            TOOL_CALLS.labels(spec.name, outcome).observe(time.perf_counter() - started)

    async def _call(
        self, spec: ToolSpec, arguments: dict[str, Any], customer_id: str | None, key: str
    ) -> dict[str, Any]:
        if spec.needs_customer and customer_id is None:
            raise ToolRefused("This needs a customer who is signed in.")
        given = {k: v for k, v in arguments.items() if k not in _HIDDEN}
        if spec.needs_customer:
            given[CUSTOMER] = customer_id
        if spec.takes_key:
            given[KEY] = key
        async with self._connect() as client:
            result = await client.call_tool(spec.name, given, read_timeout_seconds=self._timeout)
        text = "\n".join(c.text for c in result.content if c.type == "text")
        if result.is_error:
            raise ToolRefused(text[:500] or "The tool failed.")
        if isinstance(result.structured_content, dict):
            return result.structured_content
        return {"text": text[:_MAX_RESULT]}


def check_arguments(spec: ToolSpec, raw: str) -> dict[str, Any]:
    """Parse and validate what the model wrote; ToolRefused tells it what is wrong."""
    try:
        arguments = json.loads(raw or "{}")
        jsonschema.validate(arguments, spec.parameters)
    except json.JSONDecodeError:
        raise ToolRefused("The arguments are not valid JSON.") from None
    except jsonschema.ValidationError as e:
        raise ToolRefused(f"Invalid arguments: {e.message[:200]}") from None
    if not isinstance(arguments, dict):
        raise ToolRefused("The arguments must be an object.")
    return arguments


def _without_hidden(schema: dict[str, Any]) -> dict[str, Any]:
    properties = {k: v for k, v in schema.get("properties", {}).items() if k not in _HIDDEN}
    return {
        "type": "object",
        "properties": properties,
        "required": [r for r in schema.get("required", []) if r not in _HIDDEN],
        "additionalProperties": False,
        **({"$defs": schema["$defs"]} if "$defs" in schema else {}),
    }


def create_toolbox(settings: Settings) -> Toolbox | None:
    if settings.mcp_url is None:
        return None
    policies = load_policies(settings.tools_file)
    return Toolbox.over_http(settings.mcp_url, settings.mcp_token.get_secret_value(), policies)
