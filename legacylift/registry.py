"""Turn plain Python functions into agent-callable tools.

The JSON schema comes from type hints and the docstring, so an existing function can be
exposed to an LLM without hand-writing a schema. Arguments are validated before the
function runs, and bad calls raise ToolArgumentError so the agent can be told what it got
wrong instead of the call failing silently."""
from __future__ import annotations

import inspect
import re
import typing

_JSON = {str: "string", int: "integer", float: "number", bool: "boolean",
         dict: "object", list: "array"}


class ToolArgumentError(ValueError):
    pass


def _param_docs(doc: str) -> dict[str, str]:
    out = {}
    for line in (doc or "").splitlines():
        m = re.match(r"\s*(\w+)\s*:\s*(.+)", line)
        if m:
            out[m.group(1)] = m.group(2).strip()
    return out


class ToolRegistry:
    def __init__(self):
        self._tools: dict[str, dict] = {}

    def tool(self, fn):
        sig = inspect.signature(fn)
        hints = typing.get_type_hints(fn)
        docs = _param_docs(fn.__doc__ or "")
        props, required = {}, []
        for name, p in sig.parameters.items():
            t = hints.get(name, str)
            props[name] = {"type": _JSON.get(t, "string")}
            if name in docs:
                props[name]["description"] = docs[name]
            if p.default is inspect.Parameter.empty:
                required.append(name)
        summary = (fn.__doc__ or fn.__name__).strip().splitlines()[0]
        self._tools[fn.__name__] = {
            "fn": fn, "description": summary,
            "schema": {"type": "object", "properties": props, "required": required,
                       "additionalProperties": False},
        }
        return fn

    @property
    def names(self):
        return list(self._tools)

    def _check(self, name, args):
        if name not in self._tools:
            raise ToolArgumentError(f"unknown tool {name!r}; available: {self.names}")
        schema = self._tools[name]["schema"]
        missing = [r for r in schema["required"] if r not in args]
        extra = [a for a in args if a not in schema["properties"]]
        if missing or extra:
            raise ToolArgumentError(f"{name}: missing {missing}, unexpected {extra}")
        for k, v in args.items():
            want = schema["properties"][k]["type"]
            ok = {
                "string": isinstance(v, str),
                "integer": isinstance(v, int) and not isinstance(v, bool),
                "number": isinstance(v, (int, float)) and not isinstance(v, bool),
                "boolean": isinstance(v, bool),
                "object": isinstance(v, dict),
                "array": isinstance(v, list),
            }[want]
            if not ok:
                raise ToolArgumentError(f"{name}.{k}: expected {want}, got {type(v).__name__}")

    def call(self, name: str, args: dict):
        self._check(name, args)
        return self._tools[name]["fn"](**args)

    # ---- provider formats ----
    def bedrock_tool_config(self) -> dict:
        """Amazon Bedrock Converse API `toolConfig`."""
        return {"tools": [{"toolSpec": {"name": n, "description": t["description"],
                                        "inputSchema": {"json": t["schema"]}}}
                          for n, t in self._tools.items()]}

    def openai_tools(self) -> list[dict]:
        return [{"type": "function", "function": {"name": n, "description": t["description"],
                                                  "parameters": t["schema"]}}
                for n, t in self._tools.items()]
