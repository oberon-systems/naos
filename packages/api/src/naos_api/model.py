from typing import Annotated, Any, Literal

from pydantic import Field, SerializerFunctionWrapHandler, StrictBool, StrictInt, model_serializer

from naos_api.errors import PolicyError
from naos_api.mcp import RawUrl, https_url
from naos_api.secrets import SecretName
from naos_api.spec import Harness, StrictModel

MAX_PROVIDERS = 16
MAX_MODELS = 64
MAX_TOKENS = 10_000_000_000

ProviderName = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9-]{0,31}$")]
ModelName = Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/@-]{0,127}$")]
Dialect = Literal["openai", "anthropic", "gemini"]
ProviderTool = Literal["web_fetch", "web_search"]
# The provider runs these itself, so what they reach is outside the Run's network policy.
PROVIDER_TOOLS: dict[Dialect, frozenset[ProviderTool]] = {
    "anthropic": frozenset({"web_fetch", "web_search"}),
    "openai": frozenset({"web_search"}),
    "gemini": frozenset(),
}
Tokens = Annotated[StrictInt, Field(ge=1, le=MAX_TOKENS)]
# The gateway forwards a subscription's token to this host only.
SUBSCRIPTION_HOST = "api.anthropic.com"


class ProviderIn(StrictModel):
    name: ProviderName
    api: Dialect
    url: RawUrl
    credential: SecretName
    models: Annotated[list[ModelName], Field(min_length=1, max_length=MAX_MODELS)]
    timeout_seconds: Annotated[StrictInt, Field(ge=1, le=900)] = 600
    max_requests_per_minute: Annotated[StrictInt, Field(ge=1, le=600)] = 60
    provider_tools: Annotated[list[ProviderTool], Field(max_length=2)] = []
    subscription: StrictBool = False


class ModelPolicyIn(StrictModel):
    providers: Annotated[list[ProviderIn], Field(max_length=MAX_PROVIDERS)] = []
    max_input_tokens: Tokens
    max_output_tokens: Tokens
    # The model an agent starts on; an agent left out keeps its own pick.
    start: dict[Harness, ModelName] = {}


class Provider(StrictModel):
    name: str
    api: Dialect
    url: str
    credential: str
    models: list[str]
    timeout_seconds: int
    max_requests_per_minute: int
    provider_tools: list[ProviderTool] = []
    subscription: bool = False

    # Without a grant or a subscription the document, and so its digest, is what it was before.
    @model_serializer(mode="wrap")
    def _granted(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        document: dict[str, Any] = handler(self)
        if not self.provider_tools:
            del document["provider_tools"]
        if not self.subscription:
            del document["subscription"]
        return document


class ModelPolicy(StrictModel):
    providers: list[Provider]
    max_input_tokens: int
    max_output_tokens: int
    start: dict[str, str] = {}

    @model_serializer(mode="wrap")
    def _started(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        document: dict[str, Any] = handler(self)
        if not self.start:
            del document["start"]
        return document


def _provider(provider: ProviderIn) -> Provider:
    if len(set(provider.models)) != len(provider.models):
        raise PolicyError(f"provider {provider.name} repeats a model", code="model_repeated")
    granted = set(provider.provider_tools)
    if unknown := sorted(granted - PROVIDER_TOOLS[provider.api]):
        raise PolicyError(
            f"a provider of api {provider.api} has no {', '.join(unknown)} tool",
            code="provider_tool_unknown",
        )
    # The gateway appends the request path, so the base keeps no trailing slash.
    url = https_url(provider.url, "provider").rstrip("/")
    if provider.subscription and (
        provider.api != "anthropic" or url.split("/")[2].split(":")[0] != SUBSCRIPTION_HOST
    ):
        raise PolicyError(
            f"provider {provider.name}: only an anthropic provider at "
            f"https://{SUBSCRIPTION_HOST} can be a subscription",
            code="subscription_provider_invalid",
        )
    return Provider(
        name=provider.name,
        api=provider.api,
        url=url,
        credential=provider.credential,
        models=sorted(provider.models),
        timeout_seconds=provider.timeout_seconds,
        max_requests_per_minute=provider.max_requests_per_minute,
        provider_tools=sorted(granted),
        subscription=provider.subscription,
    )


def resolve_model_policy(policy: ModelPolicyIn) -> ModelPolicy:
    if not policy.providers:
        raise PolicyError(
            "a model policy must name at least one provider", code="model_policy_empty"
        )
    names = [provider.name for provider in policy.providers]
    if len(set(names)) != len(names):
        raise PolicyError("provider names must be unique", code="provider_name_repeated")
    if sum(provider.subscription for provider in policy.providers) > 1:
        raise PolicyError(
            "a model policy holds at most one subscription", code="subscription_repeated"
        )
    providers = sorted((_provider(p) for p in policy.providers), key=lambda p: p.name)
    served: dict[str, str] = {}
    for provider in providers:
        for model in provider.models:
            if model in served:
                raise PolicyError(
                    f"model {model} is served by {served[model]} and {provider.name}",
                    code="model_served_twice",
                )
            served[model] = provider.name
    for harness, model in policy.start.items():
        if model not in served:
            raise PolicyError(
                f"the start model {model} of agent {harness} is not in the policy",
                code="start_model_unknown",
            )
    return ModelPolicy(
        providers=providers,
        max_input_tokens=policy.max_input_tokens,
        max_output_tokens=policy.max_output_tokens,
        start=dict(sorted(policy.start.items())),
    )


def start_provider(document: dict[str, Any], harness: str) -> dict[str, Any] | None:
    """The provider serving the model a stored policy starts this agent on, if it names one."""
    model = document.get("start", {}).get(harness)
    return next((p for p in document["providers"] if model in p["models"]), None)
