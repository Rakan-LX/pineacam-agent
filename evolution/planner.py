"""Search only the trusted platform catalog and installed capabilities."""

from dataclasses import dataclass
from types import MappingProxyType

from evolution.workflow import clone, identifier, require, text


@dataclass(frozen=True, slots=True)
class Tool:
    name: str
    capability: str
    description: str
    contract: object


class Catalog:
    def __init__(self, tools=(), *, handlers=None, events=None):
        registered = {}
        contracts = {}
        for tool in tools:
            require(isinstance(tool, Tool), "expected a trusted Tool definition")
            name = identifier(tool.name)
            require(name not in registered and len(registered) < 32, "duplicate tool or catalog limit")
            description = text(tool.description, 800, "tool description")
            capability = identifier(tool.capability)
            contracts[name] = clone(tool.contract)
            registered[name] = Tool(name, capability, description, clone(tool.contract))
        handlers = dict(handlers or {})
        require(
            handlers.keys() <= registered.keys() and all(callable(item) for item in handlers.values()),
            "handlers must be bound to registered tools",
        )
        event_types = {"manual": None} if events is None else dict(events)
        require(len(event_types) <= 16, "too many event types")
        for name, capability in event_types.items():
            identifier(name)
            if capability is not None:
                identifier(capability)
        self.tools = MappingProxyType(registered)
        self.handlers = MappingProxyType(handlers)
        self.events = MappingProxyType(event_types)
        self._contracts = contracts

    @property
    def capabilities(self):
        return frozenset(
            {tool.capability for tool in self.tools.values()}
            | {capability for capability in self.events.values() if capability is not None}
        )

    def inventory(self, allowed=None):
        tools = [
            {"name": tool.name, "capability": tool.capability, "description": tool.description,
             "contract": self._contracts[tool.name]}
            for tool in sorted(self.tools.values(), key=lambda tool: tool.name)
            if allowed is None or tool.capability in allowed
        ]
        events = {
            name: capability for name, capability in self.events.items()
            if allowed is None or capability is None or capability in allowed
        }
        return clone({"tools": tools, "events": events})
