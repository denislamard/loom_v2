# SPDX-License-Identifier: Apache-2.0
"""Adaptateur ``sdk: anthropic`` : API Messages, en streaming (fonctions B1 et B8).

Sert aussi les fournisseurs compatibles (MiniMax, Hetzner…) via ``base_url`` ; sans
lui, l'adresse officielle d'Anthropic, quelle que soit ``ANTHROPIC_BASE_URL``.

SDK 2.x (docs/analyse-sdk-anthropic-2.md) : la clé part en ``Authorization: Bearer``,
vers l'API officielle comme vers un fournisseur compatible (décision D-2), avec la
version d'API ``2026-10-21`` (D-3). La télémétrie OpenTelemetry du SDK est coupée
(D-1) : ni span du SDK, ni ``traceparent`` vers le fournisseur ; les spans d'un
appel sont ceux de loom.

Traduction des messages :

- le rôle ``tool`` devient ``user`` avec des blocs ``tool_result`` ;
- les messages consécutifs de même rôle sont fusionnés ;
- les blocs de texte vides sont omis (l'API les refuse) ;
- le raisonnement n'est renvoyé que s'il porte des données Anthropic
  (signature ou contenu masqué) ; les autres blocs de raisonnement sont omis ;
- une image (``inline_data``) devient un bloc ``image`` en base64, dans un
  message comme dans un résultat d'outil ;
- ``tool_choice: required`` devient ``{"type": "any"}`` ; un modèle qui le
  refuse est déclaré ``capabilities.forced_tool_choice: false`` (sa requête
  arrive alors en ``auto``), et l'erreur 400 du fournisseur le rappelle ;
- cache de prompt (fonction B5) : les points déclarés par ``cache`` (prompt système,
  dernier outil, dernier bloc de la conversation) et les blocs marqués
  ``cache_breakpoint`` reçoivent un ``cache_control``, au plus quatre par
  requête (les marques les plus récentes d'abord) ; jamais sur un bloc de
  raisonnement. Le state de la session, que le moteur ajoute en fin de requête
  (décision D4 du state de session), n'est pas de la conversation : son point se pose sur le bloc qui le
  précède, et un state qui change ne fait pas perdre le cache de l'historique ;
- le schéma de sortie (``output_schema``) devient ``output_config.format``
  pour un modèle déclaré ``native_json: true``, après adaptation par le SDK
  (``transform_schema`` : mots-clés non pris en charge reportés dans les
  descriptions ; le contrat de sortie vérifie le schéma d'origine) (fonction B9) ;
- fin du flux : ``message_stop`` la dit. Sans lui, le flux a été coupé : l'appel
  échoue en ``transient``, au lieu de rendre un début de réponse sans consommation ;
- coupure, délai ou erreur de protocole du client HTTP (``httpx2``) pendant la lecture du flux :
  le SDK ne les enrobe pas ; elles deviennent des ``ModelError`` ``transient`` (retry, secours,
  disjoncteur). De même un événement de flux, ou une réponse non streamée, au JSON
  invalide. L'annulation (``CancelledError``) n'est jamais convertie.

Les retries du SDK sont désactivés : la politique de loom-ia s'applique.
"""

import json
import logging
from collections.abc import AsyncGenerator, Sequence
from typing import Any, Final, Literal, cast

import anthropic
import anthropic.types as sdk
import httpx2
from pydantic import JsonValue

from loom_ia.adapters.models._common import (
    NO_API_KEY,
    classify_error,
    custom_header_names,
    image_data,
    json_text,
    keyless,
    retry_after,
    unreadable_json,
    unresolved,
)
from loom_ia.core.model import (
    FINALIZE_HINT,
    AnthropicMeta,
    ArtifactRefBlock,
    ContentBlock,
    InlineDataBlock,
    JsonBlock,
    Message,
    ModelChunk,
    ModelRequest,
    ModelSpec,
    PromptCache,
    ProviderMeta,
    ReasoningBlock,
    ReasoningDelta,
    Stopped,
    StopReason,
    TextBlock,
    TextDelta,
    ToolArgsDelta,
    ToolCallBlock,
    ToolCallEnded,
    ToolCallStarted,
    ToolOutput,
    ToolResultBlock,
    Usage,
    UsageDelta,
    is_session_state,
    message_to_chunks,
)
from loom_ia.core.ports import ModelError

logger = logging.getLogger(__name__)

PROVIDER: Final = "anthropic"
"""Nom du fournisseur, tel que le journal et la télémétrie l'écrivent."""
DEFAULT_BASE_URL: Final = "https://api.anthropic.com"
"""Adresse sans ``base_url`` : passée au SDK pour qu'il ne lise pas ANTHROPIC_BASE_URL."""
CUSTOM_HEADERS_ENV: Final = "ANTHROPIC_CUSTOM_HEADERS"
"""Variable que le SDK lit pour ajouter des en-têtes à chaque requête."""
DEFAULT_MAX_TOKENS: Final = 4096
"""L'API exige max_tokens."""
MAX_CACHE_POINTS: Final = 4
"""Points de cache permis par requête."""
_UNCACHEABLE: Final = frozenset({"thinking", "redacted_thinking"})
"""Blocs qui ne peuvent pas porter de point de cache."""

_STOP_REASONS: Final[dict[str, StopReason]] = {
    "end_turn": "end",
    "stop_sequence": "end",
    "pause_turn": "end",
    "tool_use": "tool_use",
    "max_tokens": "max_tokens",
    "model_context_window_exceeded": "max_tokens",
    "refusal": "refusal",
}

type _Role = Literal["user", "assistant"]
type _ImageType = Literal["image/jpeg", "image/png", "image/gif", "image/webp"]


def _own_headers(api_key: str) -> dict[str, str]:
    """En-têtes par défaut qui rendent le SDK sourd à ``ANTHROPIC_CUSTOM_HEADERS``.

    Comme ``base_url``, ce que le client envoie vient de la config seule : un
    en-tête de l'environnement du process passerait sinon pour tous les clients,
    et ``Authorization`` y remplacerait la clé du client, ou la retirerait. Tout
    en-tête de la variable est omis, sauf ``Authorization``, reposé à la clé du
    client (``Bearer``, comme le SDK l'envoie) ; ``X-Api-Key`` est donc omis lui
    aussi (docs/analyse-sdk-anthropic-2.md, règle A-2).
    """
    headers: dict[str, object] = {}
    for name in custom_header_names(CUSTOM_HEADERS_ENV):
        # Sous le nom même de la variable : c'est lui que le SDK fusionne avec ces en-têtes.
        headers[name] = f"Bearer {api_key}" if name.lower() == "authorization" else anthropic.Omit()
    # ``Omit`` est compris des en-têtes du SDK, que son annotation ne dit pas.
    return cast(dict[str, str], headers)


class AnthropicModel:
    """Client ``ModelClient`` pour l'API Messages."""

    def __init__(
        self,
        spec: ModelSpec,
        *,
        api_key: str,
        http_client: httpx2.AsyncClient | None = None,
    ) -> None:
        """Prépare le client du SDK, sans retries et sans rien lire de l'environnement.

        L'adresse vient de ``base_url``, à défaut celle de l'API officielle : le SDK
        ne lit pas ``ANTHROPIC_BASE_URL``. Les en-têtes que l'environnement ajouterait sont
        omis (``ANTHROPIC_CUSTOM_HEADERS``), le délai total est ``timeouts.total``. La clé
        étant toujours donnée, le SDK n'en cherche pas d'autre (``ANTHROPIC_API_KEY``,
        ``ANTHROPIC_AUTH_TOKEN``, profils). Sa télémétrie OpenTelemetry est coupée, et avec
        elle les variables ``ANTHROPIC_OPEN_TELEMETRY*``. Sans ``api_key_env``, aucune clé
        n'est envoyée : un 401 le dira.

        Args:
            spec: Le modèle déclaré.
            api_key: Clé de l'API (``NO_API_KEY`` : aucune).
            http_client: Client HTTP à utiliser, par exemple celui qui garde les
                échanges bruts (``RecordingClient``) ; à défaut, celui du SDK.
        """
        self.spec = spec
        # Sans ``api_key_env``, aucune clé n'est envoyée : un 401 le dira.
        self._sent_key = api_key != NO_API_KEY
        self._client = anthropic.AsyncAnthropic(
            api_key=api_key,
            base_url=spec.base_url or DEFAULT_BASE_URL,
            default_headers=_own_headers(api_key),
            max_retries=0,
            timeout=spec.timeouts.total,
            http_client=http_client,
            open_telemetry=False,
        )

    @property
    def provider(self) -> str:
        """Nom du fournisseur : ``anthropic``."""
        return PROVIDER

    async def aclose(self) -> None:
        """Ferme le client du SDK."""
        await self._client.close()

    def __repr__(self) -> str:
        return f"AnthropicModel({self.spec.id!r}, model={self.spec.model!r})"

    async def stream(self, request: ModelRequest) -> AsyncGenerator[ModelChunk]:
        """Envoie la requête à l'API Messages et rend la réponse en morceaux neutres.

        Pose les points de cache, le choix d'outil, ``max_tokens`` (celui de la
        requête, puis du modèle, puis 4 096) et le schéma de sortie
        (``output_config``) ; les ``params`` du modèle partent dans le corps. Sans ``capabilities.streaming``, la réponse entière est lue puis
        rendue en flux simulé.

        Args:
            request: La requête neutre.

        Yields:
            Les morceaux de la réponse.

        Raises:
            ModelError: Erreur de l'API ou du transport, classée ; flux coupé avant
                sa fin (``transient``) ; JSON illisible (``transient``).
        """
        cache = self.spec.cache
        marks: list[_Mark] = []
        tail: list[_Mark] = []
        messages = to_anthropic_messages(request.messages, marks=marks, tail=tail)
        tools = to_anthropic_tools(request)
        tool_choice: sdk.ToolChoiceParam | anthropic.Omit = anthropic.omit
        if tools:
            tool_choice = _tool_choice(request)
        max_tokens = request.max_tokens or self.spec.max_tokens or DEFAULT_MAX_TOKENS
        system: str | list[sdk.TextBlockParam] | anthropic.Omit = request.system or anthropic.omit
        if request.system and cache is not None and cache.system:
            system = [{"type": "text", "text": request.system}]
        place_cache_points(cache, system, tools, messages, marks, tail=next(iter(tail), None))
        params = dict(request.params)
        output_config = self._output_config(request, params)
        extra_body = params or None
        messages_api = self._client.messages
        try:
            if not self.spec.capabilities.streaming:
                message = await messages_api.create(
                    model=request.model_id,
                    max_tokens=max_tokens,
                    messages=messages,
                    system=system,
                    tools=tools or anthropic.omit,
                    tool_choice=tool_choice,
                    output_config=output_config,
                    extra_body=extra_body,
                )
                chunks = response_to_chunks(message)
            else:
                parser = StreamParser()
                events = await messages_api.create(
                    model=request.model_id,
                    max_tokens=max_tokens,
                    messages=messages,
                    system=system,
                    tools=tools or anthropic.omit,
                    tool_choice=tool_choice,
                    output_config=output_config,
                    extra_body=extra_body,
                    stream=True,
                )
                async with events:
                    async for event in events:
                        for chunk in parser.feed(event):
                            yield chunk
                if not parser.stopped:
                    # ``message_stop`` clôt un flux complet ; sans lui, c'est un début de réponse.
                    raise ModelError("transient", "Flux interrompu : message_stop non reçu du fournisseur")
                return
        except (anthropic.APIError, httpx2.HTTPError) as exc:
            error = _hinted(to_model_error(exc), request)
            raise keyless(error, self.spec, sent_key=self._sent_key) from exc
        except json.JSONDecodeError as exc:
            raise unreadable_json(exc) from exc
        for chunk in chunks:
            yield chunk

    def _output_config(self, request: ModelRequest, params: dict[str, JsonValue]) -> sdk.OutputConfigParam | anthropic.Omit:
        """``output_config`` : schéma de sortie (``native_json``), ajouté à celui des ``params``."""
        schema = request.output_schema
        if schema is None or not self.spec.capabilities.native_json:
            return anthropic.omit
        try:
            transformed = anthropic.transform_schema({**schema})
        except ValueError as exc:
            logger.warning("Modèle %s : schéma de sortie non transmis au fournisseur (%s)", self.spec.id, exc)
            return anthropic.omit
        declared = params.pop("output_config", None)
        config: dict[str, Any] = {**declared} if isinstance(declared, dict) else {}
        config["format"] = {"type": "json_schema", "schema": transformed}
        return cast(sdk.OutputConfigParam, config)


# --- Requête -------------------------------------------------------------------

type _Mark = tuple[int, int]
"""Bloc d'un message marqué ``cache_breakpoint`` : (tour, position dans le tour)."""


def to_anthropic_messages(
    messages: Sequence[Message],
    *,
    marks: list[_Mark] | None = None,
    tail: list[_Mark] | None = None,
) -> list[sdk.MessageParam]:
    """Messages neutres → messages de l'API, fusionnés par rôle.

    ``marks`` reçoit la place des blocs marqués ``cache_breakpoint`` ; ``tail``,
    celle du state de la session (décision D4 du state de session) en fin de requête, où finit la conversation.
    """
    turns: list[tuple[_Role, list[sdk.ContentBlockParam]]] = []
    state = _trailing_state(messages) if tail is not None else None
    for position, message in enumerate(messages):
        role: _Role = "assistant" if message.role == "assistant" else "user"
        converted = [(b, block) for b in message.blocks if (block := _to_block(b)) is not None]
        if not converted:
            continue
        if not (turns and turns[-1][0] == role):
            turns.append((role, []))
        content = turns[-1][1]
        if tail is not None and position == state:
            tail.append((len(turns) - 1, len(content)))
        for neutral, block in converted:
            if neutral.cache_breakpoint and marks is not None:
                marks.append((len(turns) - 1, len(content)))
            content.append(block)
    return [_message(role, content) for role, content in turns]


def _message(role: _Role, content: list[sdk.ContentBlockParam]) -> sdk.MessageParam:
    """Un message de l'API, son rôle écrit en littéral : ``MessageParam`` est une union par rôle (SDK 2.x)."""
    if role == "user":
        return {"role": "user", "content": content}
    return {"role": "assistant", "content": content}


def _trailing_state(messages: Sequence[Message]) -> int | None:
    """Place du state que le moteur ajoute en fin de requête (décision D4 du state de session), ou None.

    C'est le dernier message, ou l'avant-dernier devant la consigne d'une
    réponse forcée, et jamais le premier : la demande le précède toujours.
    Une demande plus ancienne qui commencerait par la balise, ou le message
    d'un rôle qui commence par sa section ``<session_state>``, n'est pas lui :
    ils ne déplacent pas le point de cache.
    """
    last = len(messages) - 1
    if last > 0 and messages[last].role == "user" and messages[last].text == FINALIZE_HINT:
        last -= 1
    return last if last > 0 and is_session_state(messages[last]) else None


def place_cache_points(
    cache: PromptCache | None,
    system: str | list[sdk.TextBlockParam] | anthropic.Omit,
    tools: list[sdk.ToolParam],
    messages: list[sdk.MessageParam],
    marks: Sequence[_Mark] = (),
    *,
    tail: _Mark | None = None,
) -> None:
    """Pose les ``cache_control`` : réglage ``cache`` du modèle, puis blocs marqués (fonction B5).

    Au plus quatre : ceux du réglage d'abord (outils, système, conversation),
    puis les marques, des plus récentes aux plus anciennes. ``tail`` : place du
    state de la session (décision D4 du state de session) ; le point de la conversation se pose avant lui.
    """
    control: sdk.CacheControlEphemeralParam = {"type": "ephemeral"}
    if cache is not None and cache.ttl != "5m":
        control["ttl"] = cache.ttl
    targets: list[dict[str, Any]] = []
    if cache is not None:
        if cache.tools and tools:
            targets.append(cast(dict[str, Any], tools[-1]))
        if cache.system and isinstance(system, list) and system:
            targets.append(cast(dict[str, Any], system[-1]))
        if cache.messages and (last := _last_cacheable(messages, tail)) is not None:
            targets.append(last)
    for turn, index in reversed(marks):
        content = messages[turn]["content"]
        if isinstance(content, str):
            continue
        block = cast(dict[str, Any], list(content)[index])
        if block.get("type") not in _UNCACHEABLE and all(block is not t for t in targets):
            targets.append(block)
    if len(targets) > MAX_CACHE_POINTS:
        logger.warning(
            "%d points de cache demandés : seuls les %d premiers sont posés",
            len(targets),
            MAX_CACHE_POINTS,
        )
    for block in targets[:MAX_CACHE_POINTS]:
        block["cache_control"] = dict(control)


def _last_cacheable(messages: list[sdk.MessageParam], tail: _Mark | None = None) -> dict[str, Any] | None:
    """Dernier bloc de la conversation qui peut porter un point de cache.

    Sans ``tail``, dans le dernier message. Avec, avant ce bloc — le state de
    la session (décision D4 du state de session) —, en remontant les messages s'il le faut : un point posé
    sur le state, qui change, ne servirait à aucun appel suivant.
    """
    if not messages:
        return None
    blocks: list[dict[str, Any]] = []
    if tail is None:
        content = messages[-1]["content"]
        if isinstance(content, str):
            return None
        blocks = [cast(dict[str, Any], block) for block in content]
    else:
        turn, index = tail
        for position, message in enumerate(messages[: turn + 1]):
            content = message["content"]
            if isinstance(content, str):
                continue
            kept = list(content)[:index] if position == turn else list(content)
            blocks += [cast(dict[str, Any], block) for block in kept]
    for block in reversed(blocks):
        if block.get("type") not in _UNCACHEABLE:
            return block
    return None


def _hinted(error: ModelError, request: ModelRequest) -> ModelError:
    """Erreur d'un outil imposé refusé : elle dit quelle capacité déclarer.

    Claude Opus 5.5 et Fable 5.1 refusent ``tool_choice`` ``any`` et ``tool``
    (400, « tool_choice: type "tool" and "any" are not supported for this
    model. ») ; le message du fournisseur ne dit pas quoi changer dans la config.
    """
    if error.kind == "invalid_request" and request.tool_choice == "required" and "tool_choice" in error.message:
        error.message = f"{error.message} — ce modèle refuse l'outil imposé : déclarer capabilities.forced_tool_choice: false"
        error.args = (error.message,)
    return error


def _tool_choice(request: ModelRequest) -> sdk.ToolChoiceParam:
    """``required`` devient ``any`` : le modèle doit appeler au moins un outil (backlog #012)."""
    match request.tool_choice:
        case "none":
            return {"type": "none"}
        case "required":
            return {"type": "any"}
        case "auto":
            return {"type": "auto"}


def to_anthropic_tools(request: ModelRequest) -> list[sdk.ToolParam]:
    """Les outils proposés, au format de l'API : nom, description et schéma d'entrée.

    Args:
        request: La requête neutre.
    """
    tools: list[sdk.ToolParam] = []
    for tool in request.tools:
        schema: dict[str, object] = {**tool.input_schema}
        tools.append({"name": tool.name, "description": tool.description, "input_schema": schema})
    return tools


def _to_block(block: ContentBlock) -> sdk.ContentBlockParam | None:
    """Un bloc neutre au format de l'API ; ``None`` pour un bloc qui ne part pas.

    Un texte vide ne part pas, ni un raisonnement venu d'un autre fournisseur
    ou sans signature ; un JSON part en texte, une image en base64. Une
    référence de fichier non remplacée par le moteur lève ``ModelError``.
    """
    match block:
        case TextBlock(text=text):
            return {"type": "text", "text": text} if text else None
        case JsonBlock(data=data):
            return {"type": "text", "text": json_text(data)}
        case InlineDataBlock():
            return _image(block)
        case ArtifactRefBlock():
            raise unresolved(block)
        case ReasoningBlock(text=text, provider_meta=meta):
            own = meta.get(PROVIDER)
            if not isinstance(own, AnthropicMeta):
                return None
            if own.redacted_data is not None:
                return {"type": "redacted_thinking", "data": own.redacted_data}
            if own.signature is not None:
                return {"type": "thinking", "thinking": text, "signature": own.signature}
            return None
        case ToolCallBlock(call_id=call_id, name=name, arguments=arguments):
            arguments_object: dict[str, object] = {**arguments}
            return {"type": "tool_use", "id": call_id, "name": name, "input": arguments_object}
        case ToolResultBlock(call_id=call_id, output=output):
            result: sdk.ToolResultBlockParam = {
                "type": "tool_result",
                "tool_use_id": call_id,
                "is_error": output.is_error,
            }
            content = _result_content(output)
            if content:
                result["content"] = content
            return result


def _image(block: InlineDataBlock) -> sdk.ImageBlockParam:
    data = image_data(block)
    media_type = cast(_ImageType, block.media_type)
    return {"type": "image", "source": {"type": "base64", "media_type": media_type, "data": data}}


def _result_content(output: ToolOutput) -> list[sdk.tool_result_block_param.Content]:
    """Contenu d'un résultat : ses textes réunis, et ses images à leur place."""
    content: list[sdk.tool_result_block_param.Content] = []
    texts: list[str] = []

    def flush() -> None:
        text = "\n".join(texts)
        if text:
            content.append({"type": "text", "text": text})
        texts.clear()

    for block in output.blocks:
        match block:
            case TextBlock(text=text):
                texts.append(text)
            case JsonBlock(data=data):
                texts.append(json_text(data))
            case InlineDataBlock():
                flush()
                content.append(_image(block))
            case ArtifactRefBlock():
                raise unresolved(block)
    if not output.blocks and output.data is not None:
        texts.append(json_text(output.data))
    if output.state_note:
        texts.append(output.state_note)
    flush()
    return content


# --- Réponse -------------------------------------------------------------------


def _beyond(total: Usage, sent: Usage) -> Usage:
    """Ce que ``total`` ajoute à ce qui a déjà été transmis (compteurs cumulés)."""
    return Usage(
        input_tokens=max(total.input_tokens - sent.input_tokens, 0),
        output_tokens=max(total.output_tokens - sent.output_tokens, 0),
        cache_read_tokens=max(total.cache_read_tokens - sent.cache_read_tokens, 0),
        cache_write_tokens=max(total.cache_write_tokens - sent.cache_write_tokens, 0),
        reasoning_tokens=max(total.reasoning_tokens - sent.reasoning_tokens, 0),
    )


def _meta(**fields: str) -> dict[str, ProviderMeta]:
    return {PROVIDER: AnthropicMeta.model_validate(fields)}


class StreamParser:
    """Événements bruts du flux → morceaux neutres."""

    def __init__(self) -> None:
        self._tools: dict[int, int] = {}
        self._usage: dict[str, int] = {}
        # Usage déjà transmis en ``UsageDelta`` : celui du ``message_start``.
        self._sent = Usage()
        self._stop: StopReason | None = None
        self._model: str | None = None
        # ``message_stop`` reçu : le flux est allé jusqu'à sa fin.
        self.stopped = False

    def feed(self, event: sdk.RawMessageStreamEvent) -> list[ModelChunk]:
        """Traduit un événement du flux en morceaux neutres.

        L'entrée est facturée dès ``message_start`` et part tout de suite en
        ``UsageDelta`` ; le reste de la consommation et la raison d'arrêt suivent
        au ``message_stop``, qui marque le flux complet (``stopped``).

        Args:
            event: Événement brut du SDK.
        """
        match event:
            case sdk.RawMessageStartEvent(message=message):
                # L'entrée est facturée dès ici : un flux coupé ensuite (délai,
                # réseau, annulation) la doit quand même. Elle part donc tout de
                # suite ; le reste suivra au ``message_stop`` (essai de la fonction J1, 21/10).
                self._model = message.model
                self.record_usage(message.usage)
                self._sent = self.usage()
                return [UsageDelta(usage=self._sent)]
            case sdk.RawContentBlockStartEvent(index=index, content_block=block):
                return self._block_start(index, block)
            case sdk.RawContentBlockDeltaEvent(index=index, delta=delta):
                return self._block_delta(index, delta)
            case sdk.RawContentBlockStopEvent(index=index):
                if index in self._tools:
                    return [ToolCallEnded(index=self._tools[index])]
                return []
            case sdk.RawMessageDeltaEvent(delta=delta, usage=usage):
                if delta.stop_reason is not None:
                    self._stop = _STOP_REASONS.get(delta.stop_reason, "end")
                self.record_usage(usage)
                return []
            case sdk.RawMessageStopEvent():
                self.stopped = True
                return [
                    UsageDelta(usage=_beyond(self.usage(), self._sent)),
                    Stopped(reason=self._stop or "end", model_id=self._model),
                ]

    def record_usage(self, usage: sdk.Usage | sdk.MessageDeltaUsage) -> None:
        """Retient les compteurs ; ceux d'un ``message_delta`` sont cumulés."""
        details = usage.output_tokens_details
        values = {
            "input": usage.input_tokens,
            "output": usage.output_tokens,
            "cache_read": usage.cache_read_input_tokens,
            "cache_write": usage.cache_creation_input_tokens,
            "reasoning": details.thinking_tokens if details is not None else None,
        }
        self._usage.update({key: value for key, value in values.items() if value is not None})

    def usage(self) -> Usage:
        """La consommation retenue jusqu'ici."""
        return Usage(
            input_tokens=self._usage.get("input", 0),
            output_tokens=self._usage.get("output", 0),
            cache_read_tokens=self._usage.get("cache_read", 0),
            cache_write_tokens=self._usage.get("cache_write", 0),
            reasoning_tokens=self._usage.get("reasoning", 0),
        )

    def _block_start(self, index: int, block: sdk.ContentBlock) -> list[ModelChunk]:
        """Le début d'un bloc : texte, raisonnement (signé ou masqué), ou appel d'outil, numéroté dans l'ordre des appels ; un autre type de bloc est ignoré."""
        match block:
            case sdk.TextBlock(text=text):
                return [TextDelta(text=text)] if text else []
            case sdk.ThinkingBlock(thinking=thinking, signature=signature):
                meta = _meta(signature=signature) if signature else {}
                return [ReasoningDelta(text=thinking, start=True, provider_meta=meta)]
            case sdk.RedactedThinkingBlock(data=data):
                return [ReasoningDelta(start=True, provider_meta=_meta(redacted_data=data))]
            case sdk.ToolUseBlock(id=call_id, name=name):
                position = len(self._tools)
                self._tools[index] = position
                return [ToolCallStarted(index=position, call_id=call_id, name=name)]
            case _:
                logger.debug("Bloc Anthropic ignoré : %s", block.type)
                return []

    def _block_delta(self, index: int, delta: sdk.RawContentBlockDelta) -> list[ModelChunk]:
        match delta:
            case sdk.TextDelta(text=text):
                return [TextDelta(text=text)]
            case sdk.InputJSONDelta(partial_json=fragment) if index in self._tools:
                return [ToolArgsDelta(index=self._tools[index], json_fragment=fragment)]
            case sdk.ThinkingDelta(thinking=thinking):
                return [ReasoningDelta(text=thinking)]
            case sdk.SignatureDelta(signature=signature):
                return [ReasoningDelta(provider_meta=_meta(signature=signature))]
            case _:
                return []


def response_to_chunks(message: sdk.Message) -> list[ModelChunk]:
    """Réponse non streamée → flux simulé."""
    blocks: list[ContentBlock] = []
    for block in message.content:
        match block:
            case sdk.TextBlock(text=text):
                blocks.append(TextBlock(text=text))
            case sdk.ThinkingBlock(thinking=thinking, signature=signature):
                blocks.append(ReasoningBlock(text=thinking, provider_meta=_meta(signature=signature)))
            case sdk.RedactedThinkingBlock(data=data):
                blocks.append(ReasoningBlock(provider_meta=_meta(redacted_data=data)))
            case sdk.ToolUseBlock(id=call_id, name=name, input=arguments):
                json_arguments = cast(dict[str, JsonValue], arguments)
                blocks.append(ToolCallBlock(call_id=call_id, name=name, arguments=json_arguments))
            case _:
                logger.debug("Bloc Anthropic ignoré : %s", block.type)
    parser = StreamParser()
    parser.record_usage(message.usage)
    return message_to_chunks(
        Message(role="assistant", blocks=tuple(blocks) or (TextBlock(text=""),)),
        usage=parser.usage(),
        stop_reason=_STOP_REASONS.get(message.stop_reason or "end_turn", "end"),
        model_id=message.model,
    )


# --- Erreurs -------------------------------------------------------------------


def to_model_error(exc: anthropic.APIError | httpx2.HTTPError) -> ModelError:
    """Une erreur du SDK ou du transport, classée en ``ModelError``.

    Une coupure, un délai ou une erreur de protocole pendant la lecture du flux
    est transitoire. Une erreur HTTP est classée par son statut (sauf le 200
    d'un flux ouvert), son type et son ``Retry-After``.

    Args:
        exc: L'erreur levée.
    """
    if isinstance(exc, httpx2.HTTPError):
        # Coupure, délai ou protocole en cours de flux : le SDK n'enrobe que l'envoi de la
        # requête, pas la lecture du corps. Sans code HTTP ni indice : transitoire.
        detail = f" ({exc})" if str(exc) else ""
        return classify_error(f"Flux interrompu : {type(exc).__name__}{detail}", http_status=None)
    if isinstance(exc, anthropic.APIStatusError):
        status = exc.status_code
        return classify_error(
            exc.message,
            # Une erreur reçue dans un flux ouvert porte le statut 200 de ce flux.
            http_status=status if status >= 400 else None,
            hints=(exc.type,),
            retry_after=retry_after(exc.response.headers),
        )
    return classify_error(exc.message, http_status=None)
