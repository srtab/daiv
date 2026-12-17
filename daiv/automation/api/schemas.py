from typing import Literal

from ninja import Schema


class ProviderInfo(Schema):
    slug: str
    label: str


class ProviderCatalogEntry(Schema):
    models: list[str]
    error: str | None


class AgentModelsResponse(Schema):
    providers: list[ProviderInfo]
    catalog: dict[str, ProviderCatalogEntry]


class AgentDefaultResponse(Schema):
    source: Literal["repository", "site", ""]
    model: str
    provider: str
    thinking_level: str
    usable: bool
