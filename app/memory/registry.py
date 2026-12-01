"""Schema registry: canonical memory keys and their fixed properties."""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import yaml

from app.models.memory import Durability, MemoryType, Sensitivity

DEFAULT_REGISTRY = Path(__file__).with_name("registry.yaml")


@dataclass(frozen=True)
class KeySpec:
    key: str
    memory_type: MemoryType
    value_type: str
    sensitivity: Sensitivity
    durability: Durability
    description: str = ""
    required: bool = False
    high_impact: bool = False
    scope: str = "global"  # "global" or "country"
    enum: tuple[str, ...] = ()
    question: str | None = None
    aliases: tuple[str, ...] = ()
    reconfirm_after_days: int | None = None
    default_policy: str | None = None

    @property
    def is_list(self) -> bool:
        return self.value_type in ("list_str", "list_enum")


@dataclass
class Registry:
    specs: dict[str, KeySpec] = field(default_factory=dict)

    @classmethod
    def load(cls, path: Path | None = None) -> "Registry":
        raw = yaml.safe_load((path or DEFAULT_REGISTRY).read_text())
        specs = {}
        for item in raw:
            spec = KeySpec(
                key=item["key"],
                memory_type=MemoryType(item["memory_type"]),
                value_type=item["value_type"],
                sensitivity=Sensitivity(item["sensitivity"]),
                durability=Durability(item["durability"]),
                description=item.get("description", ""),
                required=bool(item.get("required", False)),
                high_impact=bool(item.get("high_impact", False)),
                scope=item.get("scope", "global"),
                enum=tuple(item.get("enum", ())),
                question=item.get("question"),
                aliases=tuple(item.get("aliases", ())),
                reconfirm_after_days=item.get("reconfirm_after_days"),
                default_policy=item.get("default_policy"),
            )
            if spec.key in specs:
                raise ValueError(f"Duplicate registry key {spec.key}")
            specs[spec.key] = spec
        return cls(specs)

    def get(self, key: str | None) -> KeySpec | None:
        return self.specs.get(key) if key else None

    def required(self) -> list[KeySpec]:
        return [s for s in self.specs.values() if s.required]

    def catalog_for_prompt(self) -> str:
        lines = []
        for s in self.specs.values():
            extra = f" one of {list(s.enum)}" if s.enum else ""
            scope = " (scope: country ISO code)" if s.scope == "country" else ""
            lines.append(f"- {s.key} [{s.memory_type.value}, {s.value_type}{extra}]{scope}: {s.description}")
        return "\n".join(lines)
