# SPDX-License-Identifier: Apache-2.0
"""Accès Python : la façade ``Loom`` (fonction N1).

Une instance rassemble ce qui était jusqu'ici assemblé à la main : la
configuration, les agents, le journal, les clients de modèle. Les deux autres
accès du jalon J1.6 — l'API REST et le serveur MCP — passent par elle, si
bien qu'un run donne le même journal quel que soit le chemin emprunté.

    async with Loom.from_config("loom-boot.yaml") as loom:
        result = await loom.run("demo", "Bonjour")
        print(result.text)

``stream`` mêle les événements du journal et les morceaux du modèle, dans
l'ordre où ils arrivent : c'est la même source pour le direct de la CLI et
pour le flux SSE.

Sous-runs (fonction C5) : ``stream``, ``follow`` et ``events`` rendent par défaut
l'arbre du run — ses événements et ceux de ses sous-runs, dans l'ordre du
journal ; chaque événement dit à quel run il appartient (``run_id``,
``agent``). ``subruns=False`` s'en tient au run lui-même. Les morceaux du
modèle d'un sous-run ne sont pas diffusés : sa réponse arrive avec le
``tool.completed`` de l'appel.

Fichiers (fonctions G1 à G3) : ``run`` et ``stream`` acceptent des pièces jointes
(``Attachment``), validées puis rangées dans le stockage d'artefacts de
l'instance ; ``RunResult.artifacts`` liste les fichiers du run, et
``artifact(uri)`` en rend les octets.

    photo = Attachment.from_path("photo.jpg")
    result = await loom.run("assistant", "Que montre la photo ?", attachments=[photo])

Disjoncteurs (point 10) : ceux des modèles et des serveurs MCP sont communs à
tous les runs de l'instance. Un modèle écarté après ses échecs l'est pour
tous ses agents, qui passent directement à leur secours.

Clients (fonction L1, point 33) : un run appartient toujours à un client — ``default``
en mode librairie, où il ne surcharge rien. ``tenant=`` le nomme sur
``run``, ``stream`` et ``submit``, et il se relit ensuite sur chaque
opération qui vise un run ou une session. Les agents sont montés **par
client** : deux clients du même agent n'ont ni les mêmes modèles, ni les
mêmes secrets, ni les mêmes connexions MCP.

Budgets et quotas d'un client (fonction L3, jalon J5.1b) : ils bornent ce qu'un client a le
droit de **lancer**, et sont donc vérifiés avant d'ouvrir le run — un budget
de journée épuisé lève ``BudgetExhausted``, un débit dépassé
``QuotaExceeded``, et rien n'est écrit au journal. Les deux portent les
secondes à attendre.

Résultat (fonction J3) : ``RunResult`` dit, en plus de la réponse, si elle a été
gardée sans respecter son contrat ou son juge (``unverified``), la
consommation ventilée du run et de ses sous-runs (``report`` : par run, par
rôle, par modèle) et les verdicts des juges (``verdicts``). Un échec a un
type (``error_type`` : ``guard.judge``, ``model.auth``…) et un message
lisible (``error``). Les trois accès rendent ce même résultat.
"""

import asyncio
import logging
import mimetypes
from collections.abc import AsyncGenerator, Callable, Mapping, Sequence
from contextlib import ExitStack, asynccontextmanager, suppress
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Final, Literal, NamedTuple, Self

from pydantic import AwareDatetime, Field, JsonValue, NonNegativeInt, PositiveInt, ValidationError

from loom_ia import __version__
from loom_ia.access import audit
from loom_ia.access.audit import audited, audited_stream
from loom_ia.access.authz import (
    AccessDenied,
    Actor,
    Approvable,
    can_decide,
    require,
    require_decision,
)
from loom_ia.access.authz import can as permitted
from loom_ia.adapters.models import create_model_client
from loom_ia.adapters.queue import Handler
from loom_ia.adapters.stores import PLAIN, JournalCodec, NotifyingEventStore, SealingCodec
from loom_ia.adapters.usage import InMemoryUsageCounter
from loom_ia.agents.registry import AgentRegistry, UnknownAgent
from loom_ia.agents.spec import AgentSpec
from loom_ia.config import ConfigError, LoomConfig, load_config
from loom_ia.config.compaction import COMPACTION_AGENT
from loom_ia.config.console import ConsoleConfig
from loom_ia.config.models import Permission, TriggerSpec
from loom_ia.config.references import Registry
from loom_ia.console.contract import CONTRACTS, AckPayload, CommandPayload, Envelope, ErrorPayload, HelloPayload, SecurityPayload, SecuritySyncPayload
from loom_ia.console.contract import Payload as ConsolePayload
from loom_ia.console.security import security_payload
from loom_ia.core import tool_threads
from loom_ia.core.closing import Closing
from loom_ia.core.events import (
    ApprovalExpired,
    ApprovalGranted,
    ApprovalRejected,
    ApprovalRequested,
    ArtifactStored,
    Event,
    EventDraft,
    EventQuery,
    GuardChecked,
    JudgeEvaluated,
    QuestionAnswered,
    QuestionAsked,
    QuestionExpired,
    RunCancelled,
    RunCompleted,
    RunFailed,
    RunStarted,
    SessionCompacted,
    ToolCalled,
)
from loom_ia.core.model import (
    DEFAULT_TENANT,
    SAFE_ID,
    Answerer,
    ApprovalDecision,
    Approved,
    Approver,
    ArtifactLocation,
    ArtifactOrigin,
    ArtifactRecord,
    Attachment,
    BudgetPeriod,
    CallerContext,
    CriterionScore,
    JudgesMode,
    LimitedApprover,
    Message,
    ModelChunk,
    ModelSpec,
    PendingApproval,
    PendingQuestion,
    QuestionReply,
    Rejected,
    RunId,
    RunKind,
    RunState,
    RunStatus,
    SessionId,
    SkipReason,
    SpanId,
    Spent,
    TenantId,
    Unknown,
    Usage,
    new_id,
    new_run_id,
)
from loom_ia.core.model.base import DomainModel
from loom_ia.core.model.question import NoAnswer
from loom_ia.core.ports import (
    ArtifactNotFound,
    ArtifactStore,
    ChunkCallback,
    EventStore,
    Job,
    JobKind,
    JournalCorrupted,
    ModelClient,
    SealError,
    SecretProvider,
    ServedQueue,
    SessionRecord,
    TaskQueue,
    ToolError,
    UnusableId,
    UsageCounter,
)
from loom_ia.core.projections import (
    OpeningSummaries,
    ProjectionError,
    RunTree,
    asking_in_session,
    fold,
    session_state,
    unfinished_roots,
)
from loom_ia.core.template import Template
from loom_ia.engine import (
    CircuitBreakers,
    ClaimConflict,
    RunContext,
    RunExists,
    RunMoved,
    SessionUnreadable,
    SessionWriter,
    SessionWriters,
    ToolReplay,
    begin_run,
    cancellation,
    check_state,
    drive,
    run_scope,
    subruns_cancellation,
)
from loom_ia.engine.questions import reply_problem
from loom_ia.guards import JUDGE_POLICY_PREFIX
from loom_ia.replay import (
    Double,
    EvalReport,
    EvalSuite,
    JournalReplay,
    JournalRun,
    JournalTools,
    ReplayBook,
    ReplayError,
    ReplayMode,
    ReplayModelClient,
    ReplayReport,
    VariantModelClient,
    VariantTools,
    journal_runs,
    load_suite,
    read_journal,
    replay_run,
    swap_models,
)
from loom_ia.runtime import (
    Agent,
    announce,
    build_agent,
    console_advice,
    console_enabled,
    console_export_mode,
    console_instance_id,
    console_warnings,
    create_artifact_store,
    create_bus,
    create_console,
    create_console_cursor,
    create_event_store,
    create_idempotency_store,
    create_keyring,
    create_mcp_pool,
    create_run_exporter,
    create_task_queue,
    encryption_warnings,
    key_warnings,
    load_registry,
    model_warnings,
    shared_security,
    storage_warnings,
)
from loom_ia.sessions import CompactionJob, CompactionPlan, write_snapshot
from loom_ia.telemetry import RunExporter, Trace, run_trace
from loom_ia.tenancy import (
    EnvironmentSecrets,
    Quota,
    RoutedArtifactStore,
    RoutedEventStore,
    Tenant,
    TenantConsumption,
    TenantRouter,
    Tenants,
    TenantUsage,
    UnknownTenant,
)
from loom_ia.tools.configured import cited_bytes, cited_files, previewed, previews
from loom_ia.usage import UsageReport, usage_report

if TYPE_CHECKING:
    from loom_ia.console.channel import ConsoleChannel
    from loom_ia.console.commands import CommandExecutor
    from loom_ia.console.cursor import ConsoleCursor
    from loom_ia.console.exporter import ConsoleExporter
    from loom_ia.console.shared import Received, SecurityCache

logger = logging.getLogger(__name__)

type StreamItem = Event | ModelChunk
"""Ce qu'un run donne à voir pendant qu'il se déroule."""

type RunKey = tuple[TenantId, SessionId, RunId]
"""Un run dans son journal : le même ``run_id`` peut exister chez deux clients,
ou dans deux sessions d'un même client.
"""

MAX_CLAIM_WAITS: Final = 20
"""File servie par un courtier (jalon J5.3b) : combien de fois un travail attend la fin d'un bail avant d'être laissé au journal."""
CLAIM_MARGIN: Final = 0.5
"""Ce dont on dépasse la fin du bail avant de reprendre le travail, en secondes."""

RUNS_LIMIT: Final = 50
"""Liste de runs (fonction K5) : runs rendus par défaut."""
SESSIONS_READ: Final = 50
"""Liste de runs : journaux de session ouverts par défaut pour les trouver ; c'est la borne qui tient le coût d'une lecture sans projection."""
_UNREADABLE: Final = (JournalCorrupted, SealError, ValidationError, ProjectionError)
"""Ce que lève la lecture d'un journal de session illisible : une ligne qu'on
ne décode pas, un sceau qui ne s'ouvre pas (clé effacée), des événements que
la projection refuse. Un balayage de sessions (``runs``, ``recover``) saute
celle-là.
"""

RUNS_MAX: Final = 200
"""Runs qu'un appelant peut demander au plus dans une liste."""
SESSIONS_MAX: Final = 200
"""Journaux qu'un appelant peut faire ouvrir au plus pour une liste de runs :
une lecture par journal, donc une borne bien plus basse que celle d'une
recherche d'événements.
"""


def is_final(event: Event) -> bool:
    """Vrai sur l'événement qui clôt un run : fin, échec ou annulation."""
    return isinstance(event.payload, RunCompleted | RunFailed | RunCancelled)


def check_deletable_id(kind: str, value: str) -> None:
    """Refuse, avant toute suppression, un identifiant vide.

    Il ne désigne aucune session ni aucun client précis, et un magasin ne doit
    jamais le lire comme « tout le client » (``UnusableId``).
    """
    if not value:
        raise UnusableId(f"{kind} {value!r} inutilisable : un identifiant vide ne désigne rien de précis à supprimer")


class AgentNotAllowed(PermissionError):
    """Cet agent n'est pas ouvert à ce client (fonction L1)."""

    def __init__(self, agent: str, tenant_id: TenantId) -> None:
        super().__init__(f"Agent {agent!r} non ouvert au client {tenant_id!r}")
        self.agent = agent
        self.tenant_id = tenant_id


class UnknownRun(Unknown):
    """Aucun run de cet identifiant dans le journal."""

    def __init__(self, run_id: RunId) -> None:
        super().__init__(f"Run {run_id} inconnu")
        self.run_id = run_id


class UnknownApproval(Unknown):
    """Aucune demande d'approbation en attente pour cet appel."""

    def __init__(self, run_id: RunId, call_id: str) -> None:
        super().__init__(f"Run {run_id} : aucune approbation en attente pour l'appel {call_id!r}")


class _AlreadyDecided(Exception):
    """Une autre décision est passée entre la lecture et l'écriture de la nôtre."""


class UnknownQuestion(Unknown):
    """Aucune question en attente pour cet appel (wait_answer)."""

    def __init__(self, run_id: RunId, call_id: str | None) -> None:
        which = f" pour l'appel {call_id!r}" if call_id else ""
        super().__init__(f"Run {run_id} : aucune question en attente{which}")


class InvalidAnswer(ValueError):
    """La réponse ne convient pas aux questions posées : rien n'est écrit."""


class QuestionStale(ValueError):
    """Question périmée : elle ne prend plus de réponse ; la reprise du run la clôt."""


class ApprovalStale(ValueError):
    """Demande d'approbation périmée : elle ne se tranche plus (point 17).

    L'``expire_at`` du journal fait foi, même quand le réveil différé qui
    devait l'appliquer a été perdu (process arrêté, file en mémoire). Rien
    n'est écrit : c'est la reprise du run qui conclut la demande, selon
    ``approval.on_expiry``. À l'essai de la fonction H4 du 20/10, un ``loom approve`` lancé
    45 s après l'échéance accordait l'appel, qui s'exécutait.
    """

    def __init__(self, run_id: RunId, session_id: SessionId, expired: Sequence[PendingApproval]) -> None:
        calls = ", ".join(f"{asked.tool_name} (appel {asked.call_id}) a expiré le {_local(asked.expire_at)}" for asked in expired)
        super().__init__(
            f"Run {run_id} : la demande d'approbation de {calls} ; elle ne peut plus être "
            f"tranchée. Reprendre le run (loom resume {run_id} --session {session_id}, "
            "Loom.resume ou recover()) le conclut selon approval.on_expiry"
        )
        self.run_id = run_id
        self.expired = tuple(expired)


def _local(moment: datetime | None) -> str:
    """Date et heure à l'heure locale de la machine, avec son fuseau."""
    if moment is None:
        return "?"
    return moment.astimezone().strftime("%Y-%m-%d à %H:%M:%S (%Z)")


class UnknownSession(Unknown):
    """Aucune session de cet identifiant dans le journal."""

    def __init__(self, session_id: SessionId) -> None:
        super().__init__(f"Session {session_id} inconnue")
        self.session_id = session_id


class UnknownTrigger(Unknown):
    """Aucune porte d'entrée de ce nom dans la configuration (fonction H6)."""

    def __init__(self, name: str, declared: Sequence[str]) -> None:
        known = ", ".join(declared) or "aucun"
        super().__init__(f"Déclencheur {name!r} non déclaré (déclencheurs : {known})")
        self.name = name


class DeliveryRefused(ValueError):
    """La livraison porte un identifiant ou une session inutilisables (fonction H6)."""


class Triggered(DomainModel):
    """Ce qu'une livraison a ouvert (fonction H6, jalon J5.4c).

    Attributes:
        trigger: Nom du déclencheur.
        run_id: Run ouvert, ou retrouvé.
        session_id: Session du run.
        status: Statut du run à la réponse.
        repeated: Vrai si cette livraison avait déjà été reçue : le run est
            retrouvé, pas rouvert. Les plateformes réessaient, et une relance
            ne part qu'une fois.
    """

    trigger: str
    run_id: RunId
    session_id: SessionId
    status: RunStatus
    repeated: bool = False


class SessionDeletion(DomainModel):
    """Ce qu'a retiré la suppression d'une session (RGPD, F7).

    Attributes:
        session_id: La session supprimée.
        events: Événements retirés du journal.
        artifacts: Fichiers retirés.
        keys: Clés d'idempotence oubliées : celles d'un magasin partagé, le
            magasin ``journal`` gardant les siennes dans les événements
            ci-dessus.
    """

    session_id: SessionId
    events: NonNegativeInt = 0
    artifacts: NonNegativeInt = 0
    keys: NonNegativeInt = 0


class SessionSwept(DomainModel):
    """Une session que la rétention a retirée, ou retirerait (jalon J5.5c).

    Attributes:
        tenant_id: Client de la session.
        session_id: La session.
        last_write: Dernière écriture : c'est elle, et elle seule, qui décide.
        events: Longueur du journal, connue par la marque de la session : vraie
            dans les deux modes, sans rien ouvrir.
        artifacts: Fichiers retirés : connus en supprimant, donc ``None`` en
            essai à blanc. Un zéro y mentirait — « aucun fichier » n'est pas «
            je n'ai pas regardé ».
        keys: Clés d'idempotence oubliées ; ``None`` en essai à blanc, comme
            ``artifacts``.
    """

    tenant_id: TenantId
    session_id: SessionId
    last_write: AwareDatetime
    events: NonNegativeInt = 0
    artifacts: NonNegativeInt | None = None
    keys: NonNegativeInt | None = None


class AuditSwept(DomainModel):
    """Les lignes du fichier d'audit que la rétention a retirées, ou retirerait (décision D-9 des utilisateurs et rôles).

    Attributes:
        days: La borne lue : ``security.audit.retention_days``.
        scanned: Lignes lues.
        removed: Lignes plus vieilles que la borne : retirées, ou qui le
            seraient.
    """

    days: PositiveInt
    scanned: NonNegativeInt = 0
    removed: NonNegativeInt = 0


class RetentionReport(DomainModel):
    """Ce qu'un balayage a fait, ou ferait (jalon J5.5c).

    ``dry_run`` dit lequel des deux : sans lui, rien n'a été supprimé. Le
    rapport dit aussi son **prix** — combien de sessions ont été regardées —
    et la borne appliquée à chaque client, parce qu'une rétention qui n'efface
    rien et une rétention non déclarée se ressemblent trop.

    Attributes:
        dry_run: Essai à blanc : rien n'a été supprimé.
        days: Borne par client, telle qu'elle a été lue ; ``None`` : aucune
            règle.
        scanned: Sessions examinées.
        kept: Sessions gardées.
        swept: Sessions retirées, ou qui le seraient.
        audit: Le fichier d'audit, balayé avec tous les clients quand sa borne
            est déclarée ; ``None`` sinon. Il les mêle tous : un balayage borné
            à un client n'y touche pas.
    """

    dry_run: bool
    days: dict[TenantId, NonNegativeInt | None] = Field(default_factory=dict[TenantId, NonNegativeInt | None])
    scanned: NonNegativeInt = 0
    kept: NonNegativeInt = 0
    swept: tuple[SessionSwept, ...] = ()
    audit: AuditSwept | None = None

    @property
    def events(self) -> int:
        """Événements retirés, ou qui le seraient."""
        return sum(session.events for session in self.swept)


def _masked_approvals(approvals: tuple[PendingApproval, ...]) -> tuple[PendingApproval, ...]:
    """Demandes d'approbation sans leurs arguments ni leur motif.

    Conséquence assumée : **approuver demande de lire**. Une clé qui a
    ``approve`` sans ``read_content`` trancherait à l'aveugle, et
    ``loom validate`` le signale.
    """
    return tuple(approval.model_copy(update={"arguments": {}, "reason": ""}) for approval in approvals)


def _approvals_redacted(approvals: tuple[PendingApproval, ...]) -> list[str]:
    """Chemins que ``_masked_approvals`` retire de ces demandes, s'ils portaient quelque chose."""
    removed: list[str] = []
    if any(a.arguments for a in approvals):
        removed.append("pending_approvals[].arguments")
    if any(a.reason for a in approvals):
        removed.append("pending_approvals[].reason")
    return removed


def _masked_questions(questions: tuple[PendingQuestion, ...]) -> tuple[PendingQuestion, ...]:
    """Questions sans leur texte : il est écrit par le modèle, donc du contenu."""
    return tuple(q.model_copy(update={"questions": (), "reply": None}) for q in questions)


def _questions_redacted(questions: tuple[PendingQuestion, ...]) -> list[str]:
    return ["pending_questions[].questions"] if questions else []


def unpiloted(state: RunState, now: datetime | None = None) -> bool:
    """Vrai pour un run ni fini ni en pause que personne ne pilote : à reprendre.

    Un pilote tient une concession qu'il renouvelle ; absente ou échue, plus
    personne ne fait avancer le run (process arrêté, plantage). Au test H1 du
    20/10, ni ``sessions show`` ni ``inspect`` ne le disaient, ni ne donnaient
    la commande, comme ils le font pour une approbation. Un run tout juste mis
    en file, pas encore pris par un worker, est sans concession lui aussi :
    d'où « si aucun worker ne s'en charge ».
    """
    if state.finished or state.status is RunStatus.PAUSED:
        return False
    moment = now or datetime.now(UTC)
    return state.claim is None or state.claim.lease_until <= moment


class RunSummary(DomainModel):
    """Un run de la session, tel que la fiche le montre (fonction F7).

    Attributes:
        run_id: Identifiant du run.
        agent: Son agent.
        status: Son statut.
        parent_run_id: Run délégant, pour le run d'un sous-agent (point 4).
        iterations: Itérations de la boucle.
        usage: Tokens consommés.
        cost_usd: Coût, en dollars.
        unpiloted: Ni fini ni en pause, et personne ne le pilote (concession
            absente ou échue).
    """

    run_id: RunId
    agent: str
    status: RunStatus
    parent_run_id: RunId | None = None
    iterations: NonNegativeInt = 0
    usage: Usage = Usage()
    cost_usd: float = 0.0
    unpiloted: bool = False

    @classmethod
    def of(cls, state: RunState, now: datetime | None = None) -> Self:
        """La ligne d'un run tirée de son état ; ``now`` sert à dire s'il n'est plus piloté."""
        return cls(
            run_id=state.run_id,
            agent=state.agent,
            status=state.status,
            parent_run_id=state.parent_run_id,
            iterations=state.iterations,
            usage=state.usage,
            cost_usd=state.cost_usd,
            unpiloted=unpiloted(state, now),
        )


class RunListed(DomainModel):
    """Un run tel qu'une liste le montre (fonction K5) : de quoi le situer et le retrouver.

    Aucun contenu ici, et c'est voulu : ni la réponse, ni le message d'erreur,
    seulement son **type**. Une liste n'a donc pas à être masquée (jalon J5.2a), et la
    portée ``read`` suffit à la lire.

    Attributes:
        run_id: Identifiant du run.
        session_id: Sa session.
        agent: Son agent.
        status: Son statut.
        kind: Genre du run : ``normal``, ou ``compaction`` (résumé de
            session).
        parent_run_id: Run délégant, pour le run d'un sous-agent.
        started_at: Premier événement du run au journal.
        updated_at: Dernier événement du run au journal.
        iterations: Itérations de la boucle.
        usage: Tokens consommés.
        cost_usd: Coût, en dollars.
        error_type: Type de l'échec (``guard.judge``, ``model.auth``,
            ``timeout``…), jamais son message : celui-là est du contenu, et se
            lit sur le run.
    """

    run_id: RunId
    session_id: SessionId
    agent: str
    status: RunStatus
    kind: RunKind = "normal"
    parent_run_id: RunId | None = None
    started_at: AwareDatetime
    updated_at: AwareDatetime
    iterations: NonNegativeInt = 0
    usage: Usage = Usage()
    cost_usd: float = 0.0
    error_type: str | None = None

    @classmethod
    def of(cls, state: RunState, events: Sequence[Event]) -> Self:
        """La ligne d'une liste tirée de l'état du run et de ses événements (premier et dernier)."""
        return cls(
            run_id=state.run_id,
            session_id=state.session_id,
            agent=state.agent,
            status=state.status,
            kind=state.kind,
            parent_run_id=state.parent_run_id,
            started_at=events[0].ts,
            updated_at=events[-1].ts,
            iterations=state.iterations,
            usage=state.usage,
            cost_usd=state.cost_usd,
            error_type=state.error_type,
        )


class RunPage(DomainModel):
    """Une page de runs, et ce qu'il a fallu lire pour l'obtenir (fonction K5).

    ``scanned`` et ``truncated`` disent le prix et l'incomplétude : la liste
    est tirée du journal, session par session, sans projection à tenir à jour.

    Attributes:
        runs: Les runs de la page.
        scanned: Journaux de session ouverts pour cette page.
        truncated: Vrai si une borne a arrêté la recherche : il peut y en avoir
            d'autres.
    """

    runs: tuple[RunListed, ...] = ()
    scanned: NonNegativeInt = 0
    truncated: bool = False


class SessionInfo(DomainModel):
    """Ce qu'une session contient, sans dérouler son journal (fonction F7).

    Les événements eux-mêmes se relisent avec ``export_session``.

    Attributes:
        session_id: La session.
        last_seq: Dernier ``seq`` écrit : la taille du journal.
        updated_at: Dernière écriture.
        runs: Les runs de la session, dans l'ordre où ils y sont entrés ; ceux
            des sous-agents compris, chacun nommant son délégant.
        pending_approvals: Ce qui attend un humain, tous runs confondus (point
            17) : sans cela, l'appelant devrait ouvrir chaque run pour savoir
            ce qu'on lui demande.
        pending_questions: Questions posées à l'utilisateur sans réponse
            (wait_answer), tous runs confondus.
        decidable: Les ``call_id`` des demandes de ``pending_approvals`` que
            le lecteur (``session(user=…)``) peut trancher lui-même ; vide sans
            lecteur. Indicatif : ``approve()`` reste le contrôle qui fait foi.
        answerable: Les ``call_id`` des questions de ``pending_questions``
            auxquelles le lecteur peut répondre (``answer`` sur l'agent qui
            les a posées) ; vide sans lecteur. Indicatif : ``answer()`` reste
            le contrôle qui fait foi.
        redacted: Ce que le masquage a retiré (clé sans ``read_content``), par
            chemin : sans lui, un champ vidé ne se distinguait pas d'un champ
            vide (essai de la fonction N2, 23/10). Même règle que pour un
            événement (``redacted``).
    """

    session_id: SessionId
    last_seq: NonNegativeInt = 0
    updated_at: AwareDatetime
    runs: tuple[RunSummary, ...] = ()
    pending_approvals: tuple[PendingApproval, ...] = ()
    pending_questions: tuple[PendingQuestion, ...] = ()
    decidable: tuple[str, ...] = ()
    answerable: tuple[str, ...] = ()
    redacted: tuple[str, ...] = ()

    def masked(self) -> Self:
        """Fiche sans le contenu : les runs et leurs coûts, pas les arguments."""
        return self.model_copy(
            update={
                "pending_approvals": _masked_approvals(self.pending_approvals),
                "pending_questions": _masked_questions(self.pending_questions),
                "redacted": (
                    *_approvals_redacted(self.pending_approvals),
                    *_questions_redacted(self.pending_questions),
                ),
            }
        )


ApprovalFileCode = Literal["not_cited", "unreadable", "too_large", "no_preview", "preview_failed", "preview_timeout"]
"""Pourquoi le fichier d'une demande ne peut pas être servi."""


class ApprovalFileRefused(ValueError):
    """Le fichier d'une demande ne peut pas être servi : non désigné, illisible, trop gros, sans aperçu, ou délai dépassé.

    Attributes:
        code: Le motif, court.
    """

    def __init__(self, code: ApprovalFileCode, said: str) -> None:
        super().__init__(f"{code} : {said}")
        self.code: ApprovalFileCode = code


class ApprovalDetail(PendingApproval):
    """Une demande en attente, telle que la voit qui peut la trancher (§ 6.7 de l'analyse de l'exportateur).

    Ses ``arguments`` et son ``reason`` sont ceux de l'appel, sans les motifs
    de ``telemetry.redaction`` : seul qui a ``read_content`` sur l'agent les
    obtient (``Loom.approval_details``).

    Attributes:
        files: Les fichiers que l'appel lit, remplace ou supprime, que l'outil
            désigne (``CitingTool``) : ``approval_file`` les sert.
        preview: Vrai si l'outil sait rendre le fichier que l'appel écrirait
            (``PreviewingTool``) : ``approval_preview`` le sert.
    """

    files: tuple[str, ...] = ()
    preview: bool = False


@dataclass(frozen=True, slots=True, kw_only=True)
class ApprovalFile:
    """Un fichier servi à l'approbateur : désigné par une demande, ou son aperçu.

    Attributes:
        name: Nom du fichier.
        media_type: Type MIME.
        data: Les octets.
        warnings: Ce que le rendu d'un aperçu a signalé.
    """

    name: str
    media_type: str
    data: bytes
    warnings: tuple[str, ...] = ()


APPROVAL_FILE_MAX: Final = 25 * 1024 * 1024
"""Taille au plus d'un fichier servi à l'approbateur, sans section ``console`` (sinon ``console.files.max_size``)."""
PREVIEW_TIMEOUT: Final = 30.0
"""Délai d'un aperçu, en secondes, sans section ``console`` (sinon ``console.files.preview_timeout``)."""


class SessionFile(DomainModel):
    """Un fichier d'une session, tel que le journal le décrit (``artifact.stored``).

    Le stockage range les fichiers sous leur condensé (``file``) ; le journal
    seul dit ce qu'ils sont. Un même contenu rangé plusieurs fois est un seul
    fichier (l'URI est adressée par le contenu) : sa première production le
    décrit, et ``count`` dit combien de fois il a été rangé.

    Attributes:
        uri: URI du fichier (``artifact://…``).
        file: Nom dans le stockage (``<condensé>.<extension>``) : c'est lui
            qu'on demande au téléchargement.
        name: Nom donné par l'outil ou la pièce jointe ; contenu, donc masqué
            sans ``read_content``.
        media_type: Type du fichier.
        size: Taille, en octets.
        origin: Origine : ``attachment``, ``tool_output`` ou ``offload``.
        run_id: Run qui l'a rangé.
        agent: Agent de ce run.
        call_id: Appel qui l'a produit (sortie d'outil ou déport).
        tool_name: Outil de cet appel.
        stored_at: Quand il a été rangé.
        count: Fois où ce même contenu a été rangé dans la session.
        redacted: Ce que le masquage a retiré (``name``), pour ne pas le
            prendre pour un fichier sans nom.
    """

    uri: str
    file: str
    name: str | None = None
    media_type: str
    size: NonNegativeInt
    origin: ArtifactOrigin
    run_id: RunId
    agent: str | None = None
    call_id: str | None = None
    tool_name: str | None = None
    stored_at: AwareDatetime
    count: PositiveInt = 1
    redacted: tuple[str, ...] = ()

    def masked(self) -> Self:
        """Sans le nom : il peut dire ce que contient le fichier (``facture-Dupont.pdf``)."""
        return self.model_copy(update={"name": None, "redacted": ("name",) if self.name is not None else ()})


class JudgeVerdict(DomainModel):
    """Verdict d'un juge sur une sortie du run ou d'un de ses sous-runs (``judge.evaluated``).

    Attributes:
        run_id: Run jugé.
        agent: Son agent.
        judge: Nom du juge.
        target: ``output`` (réponse finale) ou ``role:<nom>``.
        call_id: Appel du rôle jugé (``tool.called``) ; ``None`` pour la
            réponse finale.
        model_id: Nom du modèle du juge chez le fournisseur.
        model: Identifiant de ce modèle dans la config ; ``None`` pour un
            journal antérieur.
        passed: Tous les critères atteignent leur seuil.
        blocked: Un critère bloquant est sous son seuil : la sortie a été
            refusée.
        attempt: Tentative jugée, à partir de 1.
        criteria: Note de chaque critère.
    """

    run_id: RunId
    agent: str
    judge: str
    target: str
    call_id: str | None = None
    model_id: str
    model: str | None = None
    passed: bool
    blocked: bool
    attempt: PositiveInt = 1
    criteria: tuple[CriterionScore, ...] = ()

    def masked(self) -> Self:
        """Verdict sans ses motifs : les notes restent, la prose part."""
        return self.model_copy(update={"criteria": tuple(c.model_copy(update={"reason": ""}) for c in self.criteria)})

    @classmethod
    def of(cls, event: Event, verdict: JudgeEvaluated) -> Self:
        """Le verdict tiré d'un événement ``judge.evaluated``."""
        return cls(
            run_id=event.run_id,
            agent=event.agent or "",
            judge=verdict.judge,
            target=verdict.target,
            call_id=verdict.call_id,
            model_id=verdict.model_id,
            model=verdict.model,
            passed=verdict.passed,
            blocked=verdict.blocked,
            attempt=verdict.attempt,
            criteria=verdict.criteria,
        )


class JudgeSkip(DomainModel):
    """Juge déclaré qui n'a pas jugé une sortie du run (``guard.checked`` ``skipped``).

    Sans lui, un juge sauté ne laissait aucune trace dans le résultat : rien ne
    distinguait une sortie jugée et acceptée d'une sortie jamais jugée (test
    E3 du 19/10). Le motif est un code, pas du contenu.

    Attributes:
        run_id: Run concerné.
        agent: Son agent.
        judge: Nom du juge.
        target: ``output`` (réponse finale) ou ``role:<nom>``.
        reason: Pourquoi il n'a pas jugé : appelant, échantillon, client,
            condition ou profil.
    """

    run_id: RunId
    agent: str
    judge: str
    target: str
    reason: SkipReason

    @classmethod
    def of(cls, event: Event, checked: GuardChecked) -> Self | None:
        """Le juge sauté que dit ce contrôle, ou None s'il ne dit pas un juge sauté."""
        if checked.guard != "judge" or checked.outcome != "skipped":
            return None
        policy = checked.policy or ""
        prefix = f"{JUDGE_POLICY_PREFIX}."
        try:
            return cls.model_validate(
                {
                    "run_id": event.run_id,
                    "agent": event.agent or "",
                    "judge": policy.removeprefix(prefix) if policy.startswith(prefix) else policy,
                    "target": checked.target,
                    "reason": checked.reason,
                }
            )
        except ValidationError:
            return None


class RunResult(DomainModel):
    """Ce qu'un run a produit, tiré de son état final et de son journal.

    Attributes:
        run_id: Identifiant du run.
        session_id: Sa session.
        agent: Son agent.
        status: Statut final.
        text: Texte de la réponse.
        output: Le message de la réponse, blocs compris.
        error_type: Échec : son type (``guard.judge``, ``guard.contract``,
            ``model.auth``, ``policy.<nom>``…).
        error: Échec : son message, lisible tel quel.
        iterations: Itérations de la boucle.
        usage: Tokens consommés par le run.
        cost_usd: Coût du run, en dollars.
        artifacts: Fichiers du run : pièces jointes, fichiers produits par les
            outils, déports (fonction G3).
        data: Réponse structurée : l'objet JSON validé par le schéma de sortie
            (fonction A7).
        unverified: Réponse gardée bien qu'elle ne respecte pas son contrat
            (``on_failure: unverified``).
        fallback: Réponse remplacée par le message de repli d'un contrat ou
            d'un juge (``on_failure: fallback``) : le run a abouti sans vraie
            réponse.
        report: Consommation ventilée du run et de ses sous-runs : par run, par
            rôle, par modèle.
        verdicts: Verdicts des juges du run et de ses sous-runs, dans l'ordre
            du journal.
        skipped_judges: Juges déclarés qui n'ont pas jugé (appelant,
            échantillon, client, condition, profil).
        pending_approvals: Approbations qu'il faut trancher pour que ce run
            avance (point 17), celles de ses sous-runs comprises : l'appelant
            n'a pas à savoir qu'un sous-agent existe pour savoir ce qu'on lui
            demande.
        pending_questions: Questions posées à l'utilisateur qui attendent sa
            réponse (wait_answer), celles des sous-runs comprises :
            ``answer()`` y répond.
        decidable: Les ``call_id`` des demandes de ``pending_approvals`` que
            l'appelant (``user``) peut trancher lui-même. Une demande absente
            attend un autre approbateur habilité. Vide sans appelant connu (run
            de fond, ``result()`` sans ``user``). Indicatif : ``approve()``
            reste le contrôle qui fait foi.
        answerable: Les ``call_id`` des questions de ``pending_questions``
            auxquelles l'appelant peut répondre : ``answer`` sur l'agent du run
            qui les a posées, sous-agent compris. Les autres attendent la
            réponse d'un utilisateur habilité ; un message de l'appelant n'y
            répond pas, il ouvre un nouveau tour. Vide sans appelant connu.
            Indicatif : ``answer()`` reste le contrôle qui fait foi.
        redacted: Ce que le masquage a retiré, par chemin (``text``,
            ``artifacts[].name``…) : un ``text`` vidé ne se distinguait pas
            d'une réponse vide (essai de la fonction N2, 23/10).
    """

    run_id: RunId
    session_id: SessionId
    agent: str
    status: RunStatus
    text: str = ""
    output: Message | None = None
    error_type: str | None = None
    error: str | None = None
    iterations: int = 0
    usage: Usage = Usage()
    cost_usd: float = 0.0
    artifacts: tuple[ArtifactRecord, ...] = ()
    data: JsonValue = None
    unverified: bool = False
    fallback: bool = False
    report: UsageReport | None = None
    verdicts: tuple[JudgeVerdict, ...] = ()
    skipped_judges: tuple[JudgeSkip, ...] = ()
    pending_approvals: tuple[PendingApproval, ...] = ()
    pending_questions: tuple[PendingQuestion, ...] = ()
    decidable: tuple[str, ...] = ()
    answerable: tuple[str, ...] = ()
    redacted: tuple[str, ...] = ()

    def masked(self) -> Self:
        """Résultat sans le contenu, pour une clé qui n'a pas ``read_content``.

        Ce qui reste est ce dont une supervision a besoin : l'agent, le
        statut, les itérations, la consommation, la ventilation, et le verdict
        de chaque juge — sans les motifs, qui citent la sortie. Ce qui part est
        la correspondance : réponse, objet structuré, message d'erreur, noms de
        fichiers et arguments des approbations en attente.

        Le type de l'erreur reste : « pourquoi ça a échoué » n'est pas du
        contenu, et sans lui il n'y aurait plus rien à superviser.

        ``redacted`` nomme ce qui a été retiré, et seulement ce qui avait une
        valeur : comme pour un événement, une absence n'est pas un vide.
        """
        removed = [
            name
            for name, present in (
                ("text", bool(self.text)),
                ("output", self.output is not None),
                ("error", self.error is not None),
                ("data", self.data is not None),
                ("artifacts[].name", any(a.name is not None for a in self.artifacts)),
                (
                    "verdicts[].criteria[].reason",
                    any(c.reason for v in self.verdicts for c in v.criteria),
                ),
            )
            if present
        ]
        removed += _approvals_redacted(self.pending_approvals)
        removed += _questions_redacted(self.pending_questions)
        return self.model_copy(
            update={
                "redacted": tuple(removed),
                "text": "",
                "output": None,
                "error": None,
                "data": None,
                "artifacts": tuple(a.model_copy(update={"name": None}) for a in self.artifacts),
                "verdicts": tuple(v.masked() for v in self.verdicts),
                "pending_approvals": _masked_approvals(self.pending_approvals),
                "pending_questions": _masked_questions(self.pending_questions),
            }
        )

    def restricted(self, allows: Callable[[str], bool]) -> Self:
        """Résultat sans les agents que le lecteur n'a pas le droit de voir.

        Relire un run, c'est relire tout son arbre, et une clé limitée à
        certains agents n'a pas forcément le droit sur chacun de ceux qui y ont
        travaillé : ``masked`` retire le contenu, celui-ci retire **les agents
        refusés** — leurs lignes du rapport (par run et par rôle) et leurs
        verdicts —, pour que ni leur nom ni ce qu'ils ont consommé ne se lisent
        à part. Il ne refuse rien : le run de l'agent permis reste lisible.

        Le total, l'usage et le coût restent ceux du run : ce qu'il a coûté ne
        dépend pas de qui le lit. Restent aussi, parce qu'ils ne portent aucun
        agent ou qu'il faut pouvoir les trancher pour que le run reparte, les
        fichiers et les approbations en attente.
        """
        runs = self.report.runs if self.report is not None else ()
        named = {run.agent for run in runs} | {verdict.agent for verdict in self.verdicts}
        hidden = {agent for agent in named if agent and not allows(agent)}
        if not hidden:
            return self
        report = self.report
        if report is not None:
            prefixes = tuple(f"{agent} · " for agent in hidden)
            report = report.model_copy(
                update={
                    "runs": tuple(run for run in report.runs if run.agent not in hidden),
                    "roles": tuple(line for line in report.roles if not line.name.startswith(prefixes)),
                }
            )
        return self.model_copy(
            update={
                "report": report,
                "verdicts": tuple(v for v in self.verdicts if v.agent not in hidden),
                "skipped_judges": tuple(s for s in self.skipped_judges if s.agent not in hidden),
            }
        )

    @classmethod
    def of(cls, state: RunState, events: Sequence[Event] = ()) -> Self:
        """Résultat d'un état final.

        ``events`` : le journal de sa session, d'où viennent le rapport et les verdicts.
        """
        tree = RunTree(state.run_id).select(events)
        return cls(
            run_id=state.run_id,
            session_id=state.session_id,
            agent=state.agent,
            status=state.status,
            text=state.output.text if state.output else _asked_with(state, tree),
            output=state.output,
            error_type=state.error_type,
            error=state.error,
            iterations=state.iterations,
            usage=state.usage,
            cost_usd=state.cost_usd,
            artifacts=(*state.artifacts, *_produced_below(state, tree)),
            data=state.output_data,
            unverified=state.unverified,
            fallback=state.fallback,
            report=usage_report(tree, state.session_id, state.run_id) if tree else None,
            verdicts=tuple(JudgeVerdict.of(event, payload) for event in tree if isinstance(payload := event.payload, JudgeEvaluated)),
            skipped_judges=tuple(
                skip for event in tree if isinstance(checked := event.payload, GuardChecked) and (skip := JudgeSkip.of(event, checked)) is not None
            ),
            pending_approvals=_awaited(state, tree),
            pending_questions=_asked(state, tree),
        )

    @property
    def ok(self) -> bool:
        """Vrai si le run a abouti (``completed``)."""
        return self.status is RunStatus.COMPLETED

    @property
    def produced(self) -> tuple[ArtifactRecord, ...]:
        """Fichiers produits par les outils du run."""
        return tuple(a for a in self.artifacts if a.origin == "tool_output")


def _produced_below(state: RunState, tree: Sequence[Event]) -> tuple[ArtifactRecord, ...]:
    """Fichiers produits par les outils des sous-agents du run, qu'il n'a pas rangés lui-même.

    Un enfant range ses fichiers dans son propre run : le parent ne reçoit que
    leurs URI, dans le ``ToolOutput.artifacts`` de l'appel. Le résultat de la
    racine les liste aussi — ses déports et ses pièces jointes, eux, restent à
    chaque run. Aucun état n'est touché : c'est une lecture du journal.
    """
    known = {a.uri for a in state.artifacts}
    below: list[ArtifactRecord] = []
    for event in tree:
        payload = event.payload
        if event.run_id != state.run_id and isinstance(payload, ArtifactStored) and payload.origin == "tool_output" and payload.uri not in known:
            known.add(payload.uri)
            below.append(payload.record)
    return tuple(below)


def _awaited(state: RunState, tree: Sequence[Event]) -> tuple[PendingApproval, ...]:
    """Demandes d'approbation en attente dans tout l'arbre d'un run (point 17).

    Un sous-agent qui se met en pause arrête son parent : ce qu'il faut
    trancher pour que le run avance n'est pas forcément dans le run lui-même.
    Un run fini n'avance plus : ses sous-runs restés en pause (journaux d'avant
    leur fermeture avec le parent) n'attendent plus personne.
    """
    if state.finished:
        return state.awaiting
    inner = [approval for run_id, own in _by_run(tree).items() if run_id != state.run_id for approval in fold(own, run_id).awaiting]
    return (*state.awaiting, *inner)


def _asked(state: RunState, tree: Sequence[Event]) -> tuple[PendingQuestion, ...]:
    """Questions sans réponse dans tout l'arbre d'un run comme ``_awaited`` (wait_answer)."""
    return tuple(question for owner in _asking_runs(state, tree) for question in owner.asking)


def _asking_runs(state: RunState, tree: Sequence[Event]) -> list[RunState]:
    """Le run et ceux de ses sous-runs qui ont une question sans réponse."""
    if state.finished:
        return [state] if state.asking else []
    inner = [folded for run_id, own in _by_run(tree).items() if run_id != state.run_id and (folded := fold(own, run_id)).asking]
    return [state, *inner] if state.asking else inner


def _asked_with(state: RunState, tree: Sequence[Event]) -> str:
    """Ce que le modèle a écrit en posant les questions en attente, ou ``""``.

    Le modèle peut écrire avant d'appeler ``ask`` : à l'essai Haiku (ask-09),
    il donnait l'heure demandée puis reposait sa question. Sans ce texte, le
    résultat du run en pause n'en disait rien : seule la question restait.
    """
    said: list[str] = []
    for owner in _asking_runs(state, tree):
        open_calls = {question.call_id for question in owner.asking}
        carrier = next(
            (message for message in reversed(owner.messages) if message.role == "assistant" and any(call.call_id in open_calls for call in message.tool_calls)),
            None,
        )
        if carrier is not None and carrier.text.strip():
            said.append(carrier.text.strip())
    return "\n\n".join(said)


def _usable(what: str, value: str) -> str:
    """Un identifiant qui peut servir de nom de journal, ou un refus qui le dit.

    Une livraison porte ce que l'appelant veut : l'en-tête d'un service tiers
    finit en ``run_id``, donc en nom de session, donc en nom de fichier pour le
    journal JSONL. Il est contrôlé à la porte, et non au moment d'écrire.
    """
    if not SAFE_ID.fullmatch(value):
        raise DeliveryRefused(f"{what} inutilisable : {value!r} (attendu lettres, chiffres, '.', '_' ou '-')")
    return value


def _keeps(
    run: RunListed,
    *,
    agent: str | None,
    status: Sequence[RunStatus],
    since: datetime | None,
    until: datetime | None,
) -> bool:
    """Vrai si ce run passe les filtres d'une liste."""
    return all(
        (
            agent is None or run.agent == agent,
            not status or run.status in status,
            since is None or run.updated_at >= since,
            until is None or run.updated_at < until,
        )
    )


def _by_run(events: Sequence[Event]) -> dict[RunId, list[Event]]:
    """Événements d'un journal rangés par run, dans l'ordre où les runs y sont entrés.

    Les marqueurs de session sont écartés : ils portent l'identifiant de leur
    session, pas celui d'un run.
    """
    owned: dict[RunId, list[Event]] = {}
    for event in events:
        if event.category != "session":
            owned.setdefault(event.run_id, []).append(event)
    return owned


def _run_states(events: Sequence[Event]) -> list[RunState]:
    """État de chaque run d'un journal, dans l'ordre où ils y sont entrés."""
    return [fold(own, run_id) for run_id, own in _by_run(events).items()]


class Unchecked:
    """Le chemin interne sans contrôle de droits (§ 6.7) : évaluations et banc d'essai.

    Ils font tourner un agent pour l'éprouver, pas au nom de quelqu'un : aucun
    droit n'est vérifié, et le journal ne nomme aucun utilisateur. Seul
    ``run`` l'accepte, et seul le code de loom s'en sert (``UNCHECKED``).
    """

    __slots__ = ()


UNCHECKED: Final = Unchecked()
"""Le seul jeton ``Unchecked`` : passé à ``run``, il lance sans contrôle d'accès, pour le code de loom seul."""


class _Routed(NamedTuple):
    """Une question qui attend, à laquelle un message écrit dans la session répond.

    Attributes:
        root: Run racine, celui qui reprend.
        question: La question en attente.
        asker: Agent du run qui l'a posée : un sous-agent, s'il y en a un (§
            6.5).
    """

    root: RunState
    question: PendingQuestion
    asker: str


@dataclass(frozen=True, slots=True)
class _Signed:
    """Qui tranche une demande, et à quel titre : ce que la décision écrit (§ 7)."""

    by: str
    via: str | None = None
    roles: tuple[str, ...] = ()
    self_approved: bool = False


def _launched_by(actor: Actor, context: CallerContext | None, tenant: TenantId | None) -> tuple[CallerContext, TenantId | None]:
    """Le contexte d'un run lancé par cet utilisateur, et son client (règle 1, décision D-7 des utilisateurs et rôles).

    Le contexte porte son identifiant — et la passerelle, s'il est endossé :
    c'est le lanceur, qu'une auto-approbation reconnaît. Sans client nommé,
    c'est le sien ; un client nommé qui n'est pas le sien est refusé par le
    contrôle des droits, pas ici.
    """
    given = context or CallerContext()
    if given.user_id is not None and given.user_id != actor.user:
        raise ValueError(f"Utilisateur contradictoire : user={actor.user!r} et context.user_id={given.user_id!r}")
    named = tenant is not None or (context is not None and "tenant_id" in context.model_fields_set)
    return (
        given.model_copy(update={"user_id": actor.user, "via": actor.via}),
        tenant if named else actor.tenant,
    )


def _decidable(
    actor: Actor,
    asked: Sequence[tuple[RunState, PendingApproval]],
    tree: Sequence[Event],
    tenant: TenantId,
    *,
    amend: bool,
) -> _Decidable:
    """Les demandes que l'acteur peut trancher, la signature de chacune, et les autres (§ 4.4).

    Une seule demande visée, ou aucune qu'il puisse trancher parmi celles qui
    attendent : ``AccessDenied``, avec le motif de la première — un succès vide
    laisserait croire que le run n'attendait rien. Sinon, celles qu'il ne peut
    pas trancher sont laissées de côté, et rendues avec leur refus
    (``skipped``) : c'est à qui agit de les écrire au journal d'audit.
    """
    kept: list[tuple[RunState, PendingApproval]] = []
    signed: dict[tuple[RunId, str], _Signed] = {}
    skipped: list[tuple[PendingApproval, AccessDenied]] = []
    refused: AccessDenied | None = None
    for owner, request in asked:
        launcher = _launcher(tree, owner)
        approvable = Approvable(
            agent=owner.agent,
            tool=request.tool_name,
            approvers=request.approvers,
            self_approval=request.self_approval,
            launcher=launcher,
        )
        try:
            roles = require_decision(actor, approvable, tenant=tenant, amend=amend)
        except AccessDenied as error:
            refused = refused or error
            skipped.append((request, error))
            continue
        kept.append((owner, request))
        signed[owner.run_id, request.call_id] = _Signed(
            by=actor.user,
            via=actor.via,
            roles=tuple(role.id for role in roles),
            self_approved=launcher == actor.user,
        )
    if refused is not None and not kept:
        raise refused
    return _Decidable(kept, signed, tuple(skipped))


class _Decidable(NamedTuple):
    """Ce que ``_decidable`` rend : les demandes gardées, leurs signatures, les écartées."""

    kept: list[tuple[RunState, PendingApproval]]
    signed: dict[tuple[RunId, str], _Signed]
    skipped: tuple[tuple[PendingApproval, AccessDenied], ...]


def _for_launcher(actor: Actor, agent: str, approver: Approver) -> LimitedApprover:
    """Un approbateur en ligne qui agit pour le lanceur ``actor`` (§ 6.2).

    Il ne prend que les demandes que le lanceur peut trancher — c'est son
    propre run : ``self_approve`` est exigé, et un agent qui l'interdit le
    retire. Les autres attendent en pause. La décision est signée du lanceur,
    quoi qu'ait écrit l'approbateur. Un accord qui corrige les arguments sans
    ``amend`` n'autorise rien : il devient un refus, qui dit pourquoi.
    """
    inner = approver.takes if isinstance(approver, LimitedApprover) else None

    def approvable(pending: PendingApproval) -> Approvable:
        return Approvable(
            agent=pending.agent or agent,
            tool=pending.tool_name,
            approvers=pending.approvers,
            self_approval=pending.self_approval,
            launcher=actor.user,
        )

    def takes_it(pending: PendingApproval) -> bool:
        return (inner is None or inner(pending)) and can_decide(actor, approvable(pending))

    async def decide(pending: PendingApproval) -> ApprovalDecision:
        decided = await approver(pending)
        amend = isinstance(decided, Approved) and decided.arguments is not None
        try:
            roles = require_decision(actor, approvable(pending), amend=amend)
        except AccessDenied as refused:
            return Rejected(reason=f"accord sans effet : {refused}", by=actor.user, via=actor.via)
        return replace(
            decided,
            by=actor.user,
            via=actor.via,
            roles=tuple(role.id for role in roles),
            self_approved=True,
        )

    return LimitedApprover(decide=decide, takes=takes_it)


def _launcher(tree: Sequence[Event], state: RunState) -> str | None:
    """L'utilisateur qui a lancé le run racine de ``state`` (§ 4.4)."""
    for event in tree:
        if event.run_id == state.root_run_id and isinstance(event.payload, RunStarted):
            return event.payload.context.user_id
    return state.context.user_id


def _decidable_by(actor: Actor, approvals: Sequence[PendingApproval], events: Sequence[Event], tenant: TenantId) -> tuple[str, ...]:
    """Les ``call_id`` des demandes en attente que l'acteur peut trancher lui-même, dans leur ordre.

    Mêmes règles que ``approve()`` (``_decidable``) : rôles de l'acteur (ceux
    qu'une passerelle endosse), approbateurs figés dans la demande,
    auto-approbation selon le lanceur du run racine. Une demande périmée n'en
    fait pas partie : ``approve()`` la refuserait (``ApprovalStale``).
    """
    if not approvals:
        return ()
    owners = {state.run_id: state for state in _run_states(events)}
    now = datetime.now(UTC)
    found: list[str] = []
    for request in approvals:
        owner = owners.get(request.run_id) if request.run_id is not None else None
        if owner is None or request.stale(now):
            continue
        approvable = Approvable(
            agent=owner.agent,
            tool=request.tool_name,
            approvers=request.approvers,
            self_approval=request.self_approval,
            launcher=_launcher(events, owner),
        )
        if can_decide(actor, approvable, tenant=tenant):
            found.append(request.call_id)
    return tuple(found)


def _answerable_by(
    actor: Actor,
    questions: Sequence[PendingQuestion],
    events: Sequence[Event],
    agents: AgentRegistry,
) -> tuple[str, ...]:
    """Les ``call_id`` des questions en attente auxquelles l'acteur peut répondre, dans leur ordre.

    Même règle que ``answer()`` : ``answer`` sur l'agent du run qui a posé la
    question (un sous-agent, s'il y en a un), chez le client de ce run. Une
    question périmée n'en fait pas partie : ``answer()`` la refuserait.
    """
    if not questions:
        return ()
    owners = {state.run_id: state for state in _run_states(events)}
    now = datetime.now(UTC)
    found: list[str] = []
    for question in questions:
        owner = owners.get(question.run_id) if question.run_id is not None else None
        if owner is None or question.stale(now):
            continue
        try:
            spec = agents.get(owner.agent)
        except UnknownAgent:
            # Un agent retiré de la config depuis la question : personne ne peut y répondre ici.
            continue
        if permitted(actor, "answer", agent=spec, tenant=owner.context.tenant_id):
            found.append(question.call_id)
    return tuple(found)


def _awaiting_runs(tree: Sequence[Event]) -> list[RunState]:
    """Runs de l'arbre qui attendent une approbation, dans l'ordre du journal."""
    return [state for state in _run_states(tree) if state.awaiting]


def _where(tree: Sequence[Event], run_id: RunId, call_id: str) -> tuple[SpanId | None, SpanId | None]:
    """Span de la demande qu'une décision vient trancher (point 17).

    Une décision prise hors de la boucle — par REST, par la CLI, par
    ``approve()`` — n'a pas d'étape à elle : elle se range donc **là où la
    demande attendait**, et les deux se lisent d'un bloc, comme lorsqu'un
    approbateur en ligne tranche dans le lot. Il en va de même d'une réponse à
    une question (wait_answer), rangée là où la question attendait. Sans demande
    retrouvée, le span racine du run vaut.
    """
    for event in reversed(tree):
        if event.run_id == run_id and isinstance(request := event.payload, ApprovalRequested | QuestionAsked) and request.call_id == call_id:
            return event.span_id, event.parent_span_id
    return None, None


def _unreadable(what: str, tenant: TenantId, session: SessionId, error: Exception) -> None:
    """Avertit qu'un balayage a sauté une session dont le journal ne se lit pas."""
    logger.warning(
        "%s : journal de la session %s (client %s) illisible, session ignorée — %s : %s",
        what,
        session,
        tenant,
        type(error).__name__,
        error,
    )


def traced_agents(trace: Trace) -> list[str]:
    """Les agents d'une trace — celui du run, puis ceux de ses sous-runs —, chacun une fois.

    Une relecture vérifie le droit sur chacun : la trace d'un run montre ce
    qu'ont fait ses sous-agents.
    """
    named = (span.attributes.get("gen_ai.agent.name") for span in trace.spans)
    return list(dict.fromkeys([trace.agent, *(str(n) for n in named if n is not None)]))


def tree_tools(config: LoomConfig, agent: str, context_of: Callable[[str], RunContext]) -> tuple[dict[str, str], tuple[str, ...]]:
    """Les outils de l'agent et de ses sous-agents (nom → genre), et les préfixes de ses sources.

    ``context_of`` monte chaque agent de l'arbre. Un outil MCP ou de paquet est
    connu par son préfixe (``serveur__``, ``source__``) : ses outils ne sont
    listés qu'à l'ouverture de la source, au début d'un run.
    """
    known: dict[str, str] = {}
    prefixes: list[str] = []
    waiting, seen = [agent], set[str]()
    registry = AgentRegistry.from_config(config)
    while waiting:
        name = waiting.pop()
        if name in seen:
            continue
        seen.add(name)
        spec = registry.get(name)
        prefixes += [f"{ref.prefix}__" for ref in (*spec.mcp_tools, *spec.source_tools)]
        for tool in context_of(name).tools.specs:
            known.setdefault(tool.name, tool.kind)
        waiting += [ref.agent for ref in spec.subagents]
    return known, tuple(prefixes)


def doubles_problem(
    config: LoomConfig,
    agent: str,
    doubles: Mapping[str, object],
    context_of: Callable[[str], RunContext],
) -> str | None:
    """Ce qui ne va pas dans des doublures, ou ``None`` : chacune vise un outil de l'agent.

    Un outil de l'agent ou de l'un de ses sous-agents (``context_of`` monte
    chacun), ou d'un de leurs serveurs MCP ou sources de paquet (par son
    préfixe) ; jamais un rôle,
    qui est de la logique et tourne. Commun au rejeu en variante et aux évals.
    """
    known, prefixes = tree_tools(config, agent, context_of)
    for name in sorted(doubles):
        if known.get(name) == "role":
            return f"{name!r} est un rôle — de la logique, qui tourne ; il ne se double pas"
        if name not in known and not name.startswith(prefixes):
            return f"doublure pour un outil inconnu, {name!r} (outils : {', '.join(sorted(known)) or 'aucun'})"
    return None


def _check_mode(mode: ReplayMode, models: Mapping[str, str] | None, doubles: Mapping[str, Double] | None) -> None:
    if mode == "exact" and (models or doubles):
        raise ReplayError("Rejeu identique : 'models' et 'doubles' ne servent qu'en variante (mode='variant')")


def _no_subagent(agent: str) -> RunContext:
    """Au rejeu identique, un sous-agent est servi par le journal : il n'est jamais monté."""
    raise ReplayError(f"Rejeu : le sous-agent {agent!r} ne se relance pas, il se relit")


class _ReplayMount:
    """Les agents montés pour un rejeu : celui du run, et en variante ses sous-agents.

    Tous partagent le journal en mémoire, le livre, les outils du rejeu et des
    disjoncteurs à part — un rejeu ne doit ni ouvrir ni fermer ceux des runs
    vivants. Au rejeu identique, les clients de modèle répondent depuis le
    journal ; en variante, ce que le journal connaît est servi, le reste part
    pour de vrai, et un sous-agent qui n'est pas lu au journal est monté ici —
    en variante lui aussi.
    """

    def __init__(
        self,
        build: Callable[..., Agent],
        tenant: Tenant,
        config: LoomConfig,
        store: EventStore,
        book: ReplayBook,
        tools: JournalTools | VariantTools,
    ) -> None:
        """Prépare le montage, sans rien monter : les agents le sont au premier besoin.

        Args:
            build: ``build_agent``, avec ce que l'instance partage (registre, MCP,
                fichiers).
            tenant: Le client du run.
            config: La config du rejeu (en variante, modèles changés compris).
            store: Le journal en mémoire du rejeu.
            book: Le livre qui sert les réponses du journal.
            tools: Les outils du rejeu : ceux du journal, ou ceux de la variante.
        """
        # ``build_agent``, avec ce que l'instance partage (registre, MCP, fichiers).
        self._build = build
        self._tenant = tenant
        self._config = config
        self._store = store
        self._book = book
        self._tools = tools
        self._breakers = CircuitBreakers()
        self._contexts: dict[str, RunContext] = {}
        self.mounted: list[Agent] = []

    @property
    def variant(self) -> bool:
        """Vrai pour un rejeu en variante."""
        return isinstance(self._tools, VariantTools)

    def __call__(self, agent: str) -> RunContext:
        """Le contexte de l'agent ``agent``, monté une fois (résolveur des sous-agents)."""
        context = self._contexts.get(agent)
        if context is None:
            context = self._mount(agent)
            self._contexts[agent] = context
        return context

    def _mount(self, agent: str) -> RunContext:
        """Monte un agent pour le rejeu.

        Clients de modèle du journal (ou de la variante), disjoncteurs à part,
        outils du rejeu qui tranchent aussi les approbations.
        """
        if agent not in AgentRegistry.from_config(self._config).names:
            raise ReplayError(f"Rejeu : l'agent {agent!r} n'est plus dans la config")
        book, secrets = self._book, self._tenant.secrets

        def client(spec: ModelSpec) -> ModelClient:
            if not self.variant:
                return ReplayModelClient(book, spec)
            return VariantModelClient(book, spec, lambda: create_model_client(spec, environ=secrets))

        built = self._build(
            self._config,
            agent,
            self._store,
            agents=self if self.variant else _no_subagent,
            breakers=self._breakers,
            tenant=self._tenant,
            models=client,
        )
        self.mounted.append(built)
        # Les outils du rejeu tranchent aussi les approbations, en ligne.
        built.context.tools.replay = self._tools
        return replace(built.context, worker_id=None)

    def check_doubles(self, agent: str, doubles: Mapping[str, Double]) -> None:
        """Chaque doublure vise un outil de l'agent ou de ses sous-agents — jamais un rôle."""
        problem = doubles_problem(self._config, agent, doubles, self)
        if problem is not None:
            raise ReplayError(f"Variante : {problem}")

    async def aclose(self) -> None:
        """Ferme les agents montés ; la première erreur remonte une fois tous tentés."""
        closing = Closing()
        for built in self.mounted:
            with closing:
                await built.aclose()
        closing.raise_if_failed()


class Loom:
    """Une configuration chargée, prête à faire tourner ses agents."""

    def __init__(
        self,
        config: LoomConfig,
        *,
        store: EventStore | None = None,
        registry: Registry | None = None,
        environ: Mapping[str, str] | None = None,
        artifacts: ArtifactStore | None = None,
        breakers: CircuitBreakers | None = None,
        secrets: SecretProvider | None = None,
        counter: UsageCounter | None = None,
        intercept: ToolReplay | None = None,
        models: Mapping[str, ModelClient] | None = None,
    ) -> None:
        """Ouvre l'instance : clients, journal, fichiers, bus, export, idempotence et file de tâches.

        Un agent n'est monté, pour un client, qu'au premier besoin. Ce que
        l'appelant fournit lui reste : il le ferme lui-même.

        Args:
            config: La configuration chargée.
            store: Journal à utiliser ; à défaut, celui de la config
                (``storage.events``).
            registry: Registre des outils et politiques ; à défaut, chargé d'après
                la config.
            environ: Variables lues pour les secrets ; à défaut, celles du process.
            artifacts: Stockage des fichiers ; à défaut, celui de la config.
            breakers: Disjoncteurs des modèles et des serveurs MCP ; à défaut, neufs.
            secrets: Fournisseur des secrets des clients ; à défaut,
                l'environnement.
            counter: Compteur de consommation par client ; à défaut, en mémoire.
            intercept: Outils servis à part, posés sur chaque agent monté : une éval
                double ou refuse ainsi les outils à effets de bord.
            models: Clients de modèle à la place de ceux que la config déclare, par
                identifiant de modèle.

        Raises:
            ConfigError: Client fourni pour un modèle non déclaré, ou avertissement
                qui refuse en profil prod.
        """
        self._config = config
        # Le pool des outils synchrones de l'instance (décisions B-2/D-4 du délai et des threads) : ses threads sont des
        # démons, que ``aclose`` attend au plus ``execution.tools.grace`` secondes.
        self._threads = tool_threads.ToolThreads(config.execution.tools.threads, grace=config.execution.tools.grace)
        # Outils servis à part, posés sur chaque agent monté (sous-agents
        # compris) : c'est ainsi qu'une éval double ou refuse un outil à effets
        # de bord (jalon J6.3a). Sans lui, chaque outil s'exécute.
        self._intercept = intercept
        # Clients de modèle fournis, par identifiant de la config (fonction O2, jalon J6.3c) :
        # ils servent à la place de ceux qu'elle déclare, pour chaque agent
        # monté ; ils restent à l'appelant, qui les ferme.
        declared = {spec.id for spec in config.models}
        unknown = sorted(set(models or {}) - declared)
        if unknown:
            raise ConfigError(
                f"Clients de modèle fournis pour des modèles non déclarés : {', '.join(unknown)} (modèles : {', '.join(sorted(declared)) or 'aucun'})"
            )
        self._models: dict[str, ModelClient] = dict(models or {})
        # Fournisseur de secrets de l'appelant, s'il en a donné un : une éval le
        # transmet aux instances qu'elle monte (celui de la config, lui, se refait).
        self._secrets = secrets
        # Identité de cette instance : c'est elle qui prend les concessions sur
        # les runs qu'elle pilote (point 27), et qui signe ses nouvelles sur le bus
        # (jalon J5.3c) pour ne pas se réécouter.
        self._worker_id = f"worker-{new_id()[-12:]}"
        self._registry = registry if registry is not None else load_registry(config)
        self._agents = AgentRegistry.from_config(config)
        # Clients (fonction L1) : résolus ici, pour qu'une surcharge incohérente soit
        # une erreur de démarrage et non une erreur au premier run du client.
        provider: SecretProvider = secrets if secrets is not None else EnvironmentSecrets(config, environ)
        self._tenants = Tenants(config, environ=environ, secrets=provider)
        # Sceau des contenus au repos (jalon J5.5b) : un trousseau quand la config le
        # déclare, et c'est lui qui donne son codec au journal et sa clé aux
        # fichiers. Un seul trousseau pour l'instance : les clés d'un client
        # sont résolues une fois, pas à chaque événement.
        self._keyring = create_keyring(config, provider)
        codec: JournalCodec = PLAIN if self._keyring is None else SealingCodec(self._keyring)
        shared = store if store is not None else create_event_store(config, codec=codec)
        self._shared_store = shared
        # Un journal fourni par l'appelant reste à lui de fermer.
        self._owns_store = store is None
        # Stockage des fichiers, commun aux agents ; même règle de fermeture.
        self._shared_artifacts = artifacts if artifacts is not None else create_artifact_store(config, keyring=self._keyring)
        self._owns_artifacts = artifacts is None
        # Isolation physique (point 34) : un client qui déclare son propre stockage
        # a le sien, les autres partagent celui de la racine. Le routeur est
        # un journal comme un autre : le reste de l'instance ne le voit pas.
        self._router = TenantRouter(
            self._tenants,
            events=partial(create_event_store, codec=codec),
            artifacts=partial(create_artifact_store, keyring=self._keyring),
            shared_events=shared,
            shared_artifacts=self._shared_artifacts,
        )
        inner: EventStore = RoutedEventStore(self._router) if self._router.routed else shared
        self._artifacts: ArtifactStore = RoutedArtifactStore(self._router) if self._router.routed else self._shared_artifacts
        # Bus des nouvelles d'écriture (jalon J5.3c) : sans lui, un abonné ne voit
        # que ce que son propre process écrit. Un journal notifiant fourni par
        # l'appelant garde le sien, s'il en a un.
        self._bus = create_bus(config) if not isinstance(inner, NotifyingEventStore) else None
        self._store = inner if isinstance(inner, NotifyingEventStore) else NotifyingEventStore(inner, bus=self._bus, source=self._worker_id)
        # Tâche qui suit le bus, lancée à l'entrée du contexte.
        self._following: asyncio.Task[None] | None = None
        # Export des runs terminés vers les collecteurs (jalon J6.1a) : un abonné du
        # journal, qui n'écoute que ce que ce process écrit — chaque worker
        # exporte sa part, et aucune trace ne part deux fois.
        self._exporter, said = create_run_exporter(config, self._store, environ)
        announce(config, said)
        self._exporting = ExitStack()
        # Canal vers la console d'administration (docs/analyse-exortateur-loom.md) : ouvert
        # par ``start_console`` — ``loom serve`` l'appelle, une librairie le fait elle-même.
        self._console: ConsoleChannel | None = None
        self._console_exporter: ConsoleExporter | None = None
        self._console_commands: CommandExecutor | None = None
        self._console_cursor: ConsoleCursor | None = None
        self._console_listening = ExitStack()
        self._console_grace = config.execution.shutdown_timeout
        self._console_tasks: list[asyncio.Task[None]] = []
        if self._exporter is not None:
            self._exporting.enter_context(self._store.listen(self._exporter, own=True))
        # Profil prod : ce qui avertit ailleurs refuse ici (fonction M4, jalon J5.5a).
        announce(config, storage_warnings(config))
        # Une capacité à déclarer n'empêche pas de partir, en prod non plus.
        announce(config, model_warnings(config), refuse=False)
        # Un modèle qui n'enverra aucune clé, si : chacun de ses appels serait refusé.
        announce(config, key_warnings(config))
        # Le sceau, lui, avertit dans tous les profils : un client dont la clé a
        # été effacée est un état voulu, pas une config à corriger, et refuser
        # de démarrer arrêterait le service de tous les autres (jalon J5.5b).
        announce(config, encryption_warnings(config, self._keyring), refuse=False)
        # Magasin d'idempotence partagé par les agents de l'instance (point 49) ;
        # ``None`` quand chaque run se sert de son journal.
        self._idempotency = create_idempotency_store(config)
        self._environ = environ
        # Sécurité partagée (``security.source: console``) : la dernière part appliquée,
        # relue de son cache ; la console enverra la sienne à la connexion (console/shared.py).
        shared = shared_security(config, environ)
        self._config = shared.config
        self._security_part: SecuritySyncPayload | None = shared.part
        self._security_cache: SecurityCache | None = shared.cache
        self._security_ready = asyncio.Event()
        if shared.part is not None:
            self._security_ready.set()
        self._console_part_seen = asyncio.Event()
        self._console_refusal: str | None = None
        # La part du jour : celle que la console envoie à chaque connexion. Un appel au nom d'un
        # utilisateur inconnu l'attend tant que la fenêtre ouverte au lancement du canal ou à la
        # connexion n'est pas passée (``FRESH_PART_TIMEOUT``, horloge de la boucle).
        self._console_fresh = asyncio.Event()
        self._console_window: float | None = None
        self._security_applied_at: datetime | None = shared.applied_at
        self._security_heard_at: datetime | None = None
        # Un agent monté par client : ses modèles, ses secrets et ses
        # connexions MCP ne sont pas ceux du voisin.
        self._built: dict[tuple[str, TenantId], Agent] = {}
        # Connexions MCP de portée shared, communes à tous les agents.
        self._mcp = create_mcp_pool(config, environ)
        # Disjoncteurs des modèles et des serveurs MCP, communs à tous les runs.
        self._breakers = breakers if breakers is not None else CircuitBreakers()
        # Consommation par client et par période (jalon J5.1b) : le compteur est un
        # cache du journal, et c'est lui qui rend un budget de journée lisible
        # avant chaque lancement sans relire toutes les sessions du client.
        self._counter = counter if counter is not None else InMemoryUsageCounter()
        self._owns_counter = counter is None
        self._usage = TenantUsage(self._counter, self._store)
        # Débit accordé aux clients, commun aux runs de l'instance (fonction L3).
        self._quota = Quota()
        # Un écrivain par session : deux runs d'une même session écrivent par
        # le même, et ne se refusent pas l'un l'autre (point 22).
        self._writers = SessionWriters()
        # Runs pilotés ici, pour que ``cancel`` puisse les atteindre (fonction A5).
        self._driving: dict[RunKey, asyncio.Task[RunState]] = {}
        # Runs tenus ici par un pilote, ou par un arrêt en cours : un seul à la
        # fois, car la concession ne départage pas deux pilotes d'un même
        # worker. L'événement se lève quand le run est lâché.
        self._held: dict[RunKey, asyncio.Event] = {}
        # Compaction : agent interne et file de tâches, seulement si la config
        # la déclare (point 23).
        compaction = config.sessions.compaction
        self._compaction = (
            CompactionJob(
                self.context,
                self._store,
                self._writers,
                CompactionPlan(
                    agent=COMPACTION_AGENT,
                    over_tokens=compaction.over_tokens,
                    hard_tokens=compaction.hard_tokens,
                    keep_last=compaction.keep_last,
                    fidelity_check=compaction.fidelity_check,
                    blocking=compaction.blocking,
                ),
            )
            if compaction is not None
            else None
        )
        handlers: dict[JobKind, Handler] = {
            "run": self._piloted_job,
            "resume": self._piloted_job,
            "expire_approval": self._piloted_job,
        }
        if self._compaction is not None:
            handlers["compaction"] = self._compacted
        # La file existe toujours depuis le jalon J4.2b : elle porte les runs de fond,
        # que la compaction soit configurée ou non. Servie par un courtier
        # (jalon J5.3b), elle ne fait que publier : les traitements ci-dessus ne
        # servent alors qu'aux workers, où la même instance les consomme.
        self._queue: TaskQueue = create_task_queue(config, handlers)

    @classmethod
    def from_config(
        cls,
        path: Path | str,
        *,
        environ: Mapping[str, str] | None = None,
        profile: str | None = None,
    ) -> Self:
        """Charge la config que désigne l'amorce, et ouvre l'instance.

        ``path`` est l'amorce (``loom-boot.yaml``), qui dit où lire la config
        (décision A-1). ``profile`` l'emporte sur ``LOOM_PROFILE`` et sur
        ``profile:`` de l'amorce (fonction M4).
        """
        return cls(load_config(Path(path), profile=profile), environ=environ)

    # --- Ce que l'instance héberge -------------------------------------------

    @property
    def config(self) -> LoomConfig:
        """La configuration de l'instance."""
        return self._config

    @property
    def worker_id(self) -> str:
        """Identité que ce process inscrit dans la concession d'un run (point 27).

        C'est elle qui départage deux pilotes au journal : un `run.claimed`
        la porte, et la lire dit qui tient le run — utile dès qu'il y a
        plusieurs workers (jalon J5.3b).
        """
        return self._worker_id

    @property
    def store(self) -> NotifyingEventStore:
        """Journal de l'instance, abonnable pendant qu'un run se déroule."""
        return self._store

    @property
    def exporter(self) -> RunExporter | None:
        """Export des runs terminés ici vers les collecteurs ; ``None`` sans collecteur monté."""
        return self._exporter

    @property
    def console(self) -> ConsoleChannel | None:
        """Le canal vers la console, une fois ouvert par ``start_console`` ; ``None`` sinon."""
        return self._console

    async def start_console(self, *, grace: float | None = None) -> bool:
        """Ouvre le canal vers la console d'administration, si la config en déclare un actif (``console.enable: true``).

        ``loom serve`` l'appelle à son démarrage ; une application qui se sert
        de loom en librairie l'appelle elle-même, comme elle lit son ``.env``
        (décision D-6) : ``Loom(config)`` seul n'ouvre aucune connexion. Le
        canal tourne dans sa propre tâche, se reconnecte seul, et n'arrête ni
        ne ralentit jamais un run ; ``aclose`` le ferme (``bye``).

        La clé de l'instance absente : un avertissement, et rien n'est ouvert ;
        en profil ``prod``, ``ConfigError`` (Q-5).

        Args:
            grace: Délai laissé à la fermeture pour envoyer ce qui reste et
                recevoir les acquittements, en secondes ; à défaut,
                ``execution.shutdown_timeout``. Une commande courte le
                raccourcit (``loom run`` : 5 s) : ce qui n'est pas acquitté à
                temps sera rattrapé plus tard, le journal l'a. Donné, c'est une
                commande courte : ses tentatives de connexion manquées se
                journalisent en ``INFO``, et seul le message final avertit.

        Returns:
            Vrai si le canal est lancé (ou l'était déjà) ; faux sans section
            active ou sans clé.

        En sécurité partagée sans cache, cet appel attend la première part de la
        console (au plus ``FIRST_PART_TIMEOUT`` secondes) avant de rendre la main :
        c'est lui qui fait connaître les utilisateurs de la console. Une
        application qui sert loom en librairie doit donc l'appeler avant
        ``run(user=…)`` : sans lui, aucun utilisateur de la console n'est connu,
        et toute action au nom d'un utilisateur est refusée.

        Raises:
            ConfigError: Clé absente en profil ``prod`` ; ``ws://`` hors profil
                ``dev`` ; extra ``console`` absent ; TLS impossible à préparer ;
                en sécurité partagée, ni cache, ni sécurité de départ, ni part dans le délai
                en profil ``prod``.
        """
        if self._console is not None:
            return True
        console = console_enabled(self._config)
        if console is None:
            return False
        announce(self._config, console_warnings(self._config, self._environ))
        announce(self._config, console_advice(self._config), refuse=False)
        served = self._console_agents(console)
        shared = self._config.security.source == "console"
        hello = HelloPayload(
            instance_id=console_instance_id(self._config),
            worker_id=self._worker_id,
            loom_version=__version__,
            contracts=CONTRACTS,
            tenant=console.tenant,
            agents=tuple(spec.name for spec in served),
            commands=console.commands.user is not None,
            export_mode=console_export_mode(self._config),
            security_source="console" if shared else "file",
            gateway_user=console.commands.user if shared else None,
        )
        channel = create_console(
            self._config,
            hello,
            self._environ,
            on_message=self._console_message,
            on_connected=self._console_connected,
            retry_level=logging.WARNING if grace is None else logging.INFO,
            # En sécurité partagée, ``security`` confirme chaque part appliquée (``_console_sync``).
            security=None if shared else security_payload(self._config.security, served, console),
        )
        if channel is None:
            if shared and self._security_part is None:
                logger.warning("Sécurité partagée : ni cache, ni canal vers la console — aucun utilisateur, toute action est refusée")
            return False
        from loom_ia.console.commands import CommandExecutor
        from loom_ia.console.exporter import ConsoleExporter

        cursor = create_console_cursor(self._config)
        exporter = ConsoleExporter(
            self._store,
            cursor,
            channel,
            tenant=console.tenant,
            mode=hello.export_mode,
            redactor=self._config.telemetry.redaction.redactor(),
            exclude=console.export.exclude_events,
            buffer_size=console.export.buffer_size,
            batch_size=console.export.batch_size,
            batch_delay=console.export.batch_delay,
        )
        self._console, self._console_exporter, self._console_cursor = channel, exporter, cursor
        self._console_commands = CommandExecutor(self, channel, console)
        self._console_grace = self._config.execution.shutdown_timeout if grace is None else grace
        # Chaque process exporte ce qu'il écrit (``own``), comme l'export OpenTelemetry.
        self._console_listening.enter_context(self._store.listen(exporter.offer, own=True))
        self._console_tasks = [
            asyncio.create_task(exporter.run(), name="loom-console-export"),
            asyncio.create_task(channel.run(), name="loom-console"),
        ]
        self._expect_fresh_part()
        if shared:
            await self._first_part(console.url or "")
        return True

    async def _first_part(self, url: str) -> None:
        """Sans cache valide, attend la première part de la console (décisions RU-4 et Q-4 du référentiel).

        Sans part dans le délai, la sécurité de départ de ``loom.yaml`` (décision D-A)
        sert, avec un avertissement, jusqu'à la première part. Sans sécurité de
        départ, le message dit la cause : la dernière part refusée, à défaut son absence.

        Raises:
            ConfigError: Aucune part ni sécurité de départ dans le délai, en profil ``prod``.
        """
        if self._security_ready.is_set():
            return
        from loom_ia.console.shared import FIRST_PART_TIMEOUT

        try:
            async with asyncio.timeout(FIRST_PART_TIMEOUT):
                await self._security_ready.wait()
        except TimeoutError:
            if self._config.security.seeded:
                logger.warning(
                    "Sécurité partagée : aucune part de la console (%s) en %g s — la sécurité de départ de loom.yaml sert jusqu'à la première part",
                    url,
                    FIRST_PART_TIMEOUT,
                )
                return
            cause = (
                f"aucun cache valide, {self._console_refusal}"
                if self._console_refusal is not None
                else f"ni cache, ni part reçue de la console ({url}) en {FIRST_PART_TIMEOUT:g} s"
            )
            if self._config.strict:
                raise ConfigError(
                    f"Sécurité partagée : {cause} — "
                    "loom ne démarre pas en profil prod ; vérifier la part de la console, ou que la console est joignable et la clé d'instance"
                ) from None
            logger.warning("Sécurité partagée : %s — aucun utilisateur, toute action est refusée jusqu'à la première part", cause)

    async def wait_for_console_part(self, seconds: float) -> None:
        """Attend au plus ``seconds`` la première part de la console, reçue ou refusée, depuis le lancement du canal.

        Une fois cette première part vue, l'appel rend la main tout de suite, même après une
        reconnexion : la part du jour d'une connexion neuve, elle, est attendue par les appels
        qui nomment un utilisateur inconnu (``_acting``).

        Args:
            seconds: Le délai, en secondes.
        """
        with suppress(TimeoutError):
            async with asyncio.timeout(seconds):
                await self._console_part_seen.wait()

    def _console_agents(self, console: ConsoleConfig) -> tuple[AgentSpec, ...]:
        """Les agents du client de la console."""
        tenant = self._tenants.get(console.tenant)
        return tuple(spec for spec in self.agents if tenant.allows(spec.name))

    @property
    def security_part(self) -> SecuritySyncPayload | None:
        """La part de la console appliquée, en sécurité partagée ; ``None`` sinon, ou avant la première."""
        return self._security_part

    @property
    def security_applied_at(self) -> datetime | None:
        """Quand la part appliquée l'a été : à sa réception, ou à l'écriture du cache dont elle est relue ; ``None`` sans part."""
        return self._security_applied_at

    @property
    def security_heard_at(self) -> datetime | None:
        """Quand la console a envoyé une part à ce process pour la dernière fois, nouvelle, identique ou refusée ; ``None`` depuis son démarrage sans elle."""
        return self._security_heard_at

    def apply_security(self, part: SecuritySyncPayload) -> Received:
        """Applique à chaud une part de la console : chaque accès s'en sert dès l'appel suivant.

        La part est contrôlée comme une section ``security`` de ``loom.yaml``,
        puis gardée dans le cache. Une part identique à celle appliquée n'est
        ni réappliquée ni réécrite ; une version plus basse, ou une même version
        au contenu différent, est appliquée avec un avertissement (décision Q-13
        du référentiel).

        Args:
            part: La part reçue.

        Returns:
            Ce qu'elle est au regard de la précédente.

        Raises:
            PartRefused: Instance en sécurité locale, empreinte fausse, autre
                client, ou contrôle manqué ; la précédente reste appliquée.
        """
        from loom_ia.console.shared import applied, compared

        previous = self._security_part
        received = compared(previous, part)
        self._security_heard_at = datetime.now(UTC)
        if received == "same":
            return received
        self._config = applied(self._config, part)
        if previous is not None and received == "older":
            logger.warning(
                "Sécurité partagée : version %d reçue, plus basse que la %d appliquée (contenu %s) — appliquée, la console fait foi",
                part.version,
                previous.version,
                "identique" if part.fingerprint == previous.fingerprint else "différent",
            )
        elif previous is not None and received == "rewritten":
            logger.warning("Sécurité partagée : version %d reçue avec un autre contenu que celle appliquée — appliquée, la console fait foi", part.version)
        self._security_part = part
        self._security_applied_at = self._security_heard_at
        if self._security_cache is not None:
            self._security_cache.write(part)
        self._security_ready.set()
        logger.info("Sécurité partagée : version %d appliquée (%d utilisateurs)", part.version, len(part.users))
        return received

    async def _console_sync(self, envelope: Envelope, part: SecuritySyncPayload) -> None:
        """Une part de la console : appliquée et confirmée par ``security`` ; refusée, ``error`` et la précédente reste."""
        from loom_ia.console.shared import PartRefused

        channel, console = self._console, console_enabled(self._config)
        try:
            self.apply_security(part)
        except PartRefused as error:
            self._console_refusal = str(error)
            self._security_heard_at = datetime.now(UTC)
            self._console_part_seen.set()
            self._console_fresh.set()
            logger.warning("Sécurité partagée : part version %d refusée, %s — %s", part.version, self._kept_security(), error)
            if channel is not None:
                await channel.send(ErrorPayload(code="invalid_message", message=str(error), about=envelope.id))
            return
        self._console_refusal = None
        self._console_part_seen.set()
        self._console_fresh.set()
        if channel is not None and console is not None:
            await channel.send(self._confirmation(console, part))

    def _kept_security(self) -> str:
        """Ce qui reste appliqué après une part refusée : la part d'avant, la sécurité de départ de ``loom.yaml``, ou rien."""
        if self._security_part is not None:
            return f"la version {self._security_part.version} reste appliquée"
        if self._config.security.seeded:
            return "la sécurité de départ de loom.yaml reste appliquée"
        return "aucune sécurité appliquée : toute action est refusée"

    def _confirmation(self, console: ConsoleConfig, part: SecuritySyncPayload) -> SecurityPayload:
        """Le message ``security`` qui confirme une part appliquée."""
        return security_payload(self._config.security, self._console_agents(console), console, version=part.version, part_fingerprint=part.fingerprint)

    def _console_connected(self) -> None:
        """Une connexion neuve vers la console : sa part du jour est attendue, et l'exportateur rattrape ce qui n'est pas acquitté."""
        self._expect_fresh_part()
        if self._console_exporter is not None:
            self._console_exporter.connected()

    def _expect_fresh_part(self) -> None:
        """Ouvre l'attente de la part du jour, que la console envoie à chaque connexion (sécurité partagée)."""
        if self._config.security.source != "console":
            return
        from loom_ia.console.shared import FRESH_PART_TIMEOUT

        self._console_fresh.clear()
        self._console_window = asyncio.get_running_loop().time() + FRESH_PART_TIMEOUT

    async def _fresh_part(self, user: str) -> bool:
        """Attend la part du jour pour un utilisateur inconnu, si elle est en route ; vrai si elle est arrivée.

        Elle est en route quand le canal vient d'être lancé ou de se connecter et que la console n'a
        pas encore envoyé sa part sur cette connexion. L'attente s'arrête à l'échéance de cette
        fenêtre, comptée depuis le lancement ou la connexion et non depuis l'appel : un canal
        qui n'aboutit pas ne retarde les refus que pendant ``FRESH_PART_TIMEOUT`` secondes.
        """
        window = self._console_window
        if window is None or self._console is None or self._console_fresh.is_set():
            return False
        left = window - asyncio.get_running_loop().time()
        if left <= 0:
            return False
        logger.info("Sécurité partagée : utilisateur %r inconnu de la part appliquée — part du jour de la console attendue, %.1f s au plus", user, left)
        try:
            async with asyncio.timeout(left):
                await self._console_fresh.wait()
        except TimeoutError:
            return False
        return True

    def _say_kept_part(self, user: str) -> None:
        """Dit l'âge de la part sur laquelle un utilisateur est refusé, quand la console ne l'a pas confirmée sur la connexion en cours."""
        part, console = self._security_part, self._console
        if part is None or (console is not None and console.connected and self._console_fresh.is_set()):
            return
        from loom_ia.console.shared import age_said

        now = datetime.now(UTC)
        applied = "" if self._security_applied_at is None else f", appliquée il y a {age_said((now - self._security_applied_at).total_seconds())}"
        if console is None:
            heard = "canal vers la console non lancé"
        elif self._security_heard_at is None:
            heard = "aucune part reçue de la console depuis le démarrage"
        else:
            heard = f"dernière part reçue de la console il y a {age_said((now - self._security_heard_at).total_seconds())}"
        logger.warning("Sécurité partagée : utilisateur %r inconnu de la version %d%s ; %s", user, part.version, applied, heard)

    async def _console_message(self, envelope: Envelope, payload: ConsolePayload) -> None:
        """Ce que la console envoie : les acquittements à l'exportateur, les commandes à l'exécuteur, chacune dans sa tâche."""
        if isinstance(payload, AckPayload):
            if self._console_exporter is not None:
                await self._console_exporter.received(payload)
            return
        if isinstance(payload, CommandPayload) and self._console_commands is not None:
            self._console_commands.receive(payload)
            return
        if isinstance(payload, SecuritySyncPayload):
            await self._console_sync(envelope, payload)
            return
        logger.debug("Console : message %s ignoré", envelope.type)

    @property
    def artifacts(self) -> ArtifactStore:
        """Stockage des fichiers des runs de l'instance."""
        return self._artifacts

    @property
    def registry(self) -> Registry:
        """Registre des outils et politiques de l'instance."""
        return self._registry

    @property
    def agents(self) -> tuple[AgentSpec, ...]:
        """Les agents déclarés."""
        return tuple(self._agents)

    @property
    def names(self) -> tuple[str, ...]:
        """Noms des agents déclarés."""
        return self._agents.names

    def exposed(self, access: str, tenant_id: TenantId | None = None) -> tuple[AgentSpec, ...]:
        """Agents publiés par un point d'accès (``rest`` ou ``mcp``), pour un client."""
        published = self._agents.exposed("rest" if access == "rest" else "mcp")
        if tenant_id is None:
            # Personne n'est nommé : rien à filtrer, et surtout pas au nom
            # d'un client par défaut qui n'existe peut-être pas.
            return published
        allowed = self._tenants.get(tenant_id)
        return tuple(spec for spec in published if allowed.allows(spec.name))

    def register(self, name: str, obj: object) -> None:
        """Rend un objet Python référençable par son nom dans la config.

        À faire avant le premier run de l'agent qui s'en sert : les outils
        sont résolus au premier montage de l'agent, puis gardés.
        """
        self._registry.add(name, obj, source="register()")

    # --- Faire tourner un agent ----------------------------------------------

    @property
    def tenants(self) -> tuple[TenantId, ...]:
        """Clients de l'instance ; ``default`` seul quand la config n'en nomme aucun."""
        return self._tenants.ids

    def tenant(self, tenant_id: TenantId | None = None) -> Tenant:
        """Un client et ses surcharges ; lève ``UnknownTenant`` s'il n'est pas déclaré."""
        return self._tenants.get(tenant_id)

    def _for(self, agent: str, context: CallerContext | None, tenant: TenantId | None) -> tuple[CallerContext, Tenant]:
        """Contexte appelant et client d'un lancement, l'agent vérifié ouvert à lui."""
        caller = context or CallerContext()
        if tenant is not None and tenant != caller.tenant_id:
            if context is not None and "tenant_id" in context.model_fields_set:
                raise ValueError(f"Client contradictoire : tenant={tenant!r} et context.tenant_id={caller.tenant_id!r}")
            caller = caller.model_copy(update={"tenant_id": tenant})
        found = self._tenants.get(caller.tenant_id)
        if not found.allows(agent):
            raise AgentNotAllowed(agent, found.id)
        return caller, found

    async def _admitted(
        self,
        agent: str,
        context: CallerContext | None,
        tenant: TenantId | None,
        actor: Actor | None = None,
    ) -> tuple[CallerContext, Tenant]:
        """Ce qu'il faut vérifier avant d'ouvrir un run, dans l'ordre du moins cher.

        Le client, puis l'agent qu'on lui ouvre, puis les droits de
        l'utilisateur (``actor``, § 4.3), puis son débit (en mémoire), puis son
        budget de période (qui peut relire le journal). Rien n'est écrit tant
        que tout n'est pas passé : un run refusé n'a pas existé, et ne
        consomme pas le débit de son client.

        Avec un utilisateur, le client est le sien (règle 1) et le contexte
        porte son identifiant : c'est le lanceur, dont dépend l'auto-approbation
        (décision D-7 des utilisateurs et rôles).
        """
        if actor is not None:
            context, tenant = _launched_by(actor, context, tenant)
        caller, found = self._for(agent, context, tenant)
        if actor is not None:
            require(actor, "run", agent=self._agents.get(agent), tenant=found.id)
        self._quota.check(found.id, found.quotas.runs_per_minute)
        await self._usage.check(found)
        return caller, found

    async def can(
        self,
        user: str | Actor,
        permission: Permission,
        *,
        agent: str | None = None,
        run_id: RunId | None = None,
        call_id: str | None = None,
        session_id: SessionId | None = None,
        tenant_id: TenantId | None = None,
    ) -> bool:
        """Vrai si l'utilisateur peut faire cette action ; rien n'est écrit (§ 6.3).

        Pour n'afficher une action qu'à qui peut s'en servir — le bouton
        « Approuver », par exemple. Les mêmes règles que les méthodes qui
        agissent : un ``True`` ici, et l'action passera ses contrôles de droits.

        - ``approve`` ou ``amend`` : sur un run (``run_id``), la demande
          ``call_id`` — ou l'une au moins de celles qui attendent ; ``amend``,
          c'est l'accorder en corrigeant ses arguments. ``self_approve`` ne se
          demande pas : il se déduit de qui a lancé le run.
        - Toute autre permission : sur l'agent nommé (``agent``), ou sur celui
          du run (``run_id``) ; sans l'un ni l'autre, hors de tout agent.

        Un utilisateur inconnu ne peut rien, et la réponse est immédiate : seules les méthodes qui
        agissent attendent la part du jour de la console (``_acting``). Un run inconnu lève ``UnknownRun``.
        """
        if permission == "self_approve":
            raise ValueError("self_approve se déduit du lanceur du run : demander 'approve' sur ce run")
        try:
            actor = user if isinstance(user, Actor) else Actor.of(self.config.security, user)
        except AccessDenied:
            return False
        tenant = tenant_id or actor.tenant
        if permission in ("approve", "amend"):
            if run_id is None:
                raise ValueError(f"{permission!r} se demande sur un run : indiquer run_id")
            events = await self._store.read(tenant, session_id or SessionId(run_id))
            tree = RunTree(run_id).select(events)
            if not tree:
                raise UnknownRun(run_id)
            asked = [(owner, request) for owner in _awaiting_runs(tree) for request in owner.awaiting if call_id is None or request.call_id == call_id]
            if not asked:
                return False
            try:
                _decidable(actor, asked, tree, tenant, amend=permission == "amend")
            except AccessDenied:
                return False
            return True
        spec: AgentSpec | None = None
        if agent is not None:
            spec = self._agents.get(agent)
        elif run_id is not None:
            state = await self.state(run_id, session_id=session_id, tenant_id=tenant)
            spec = self._agents.get(state.agent)
        try:
            require(actor, permission, agent=spec, tenant=tenant)
        except AccessDenied:
            return False
        return True

    def _actor(self, user: str | Actor) -> Actor:
        """L'acteur d'un appel : un identifiant déclaré, ou un ``Actor`` déjà résolu.

        Un accès le résout lui-même quand il le peut — clé d'API, passerelle
        (``as_user``) — pour que les restrictions de la clé suivent.
        ``AccessDenied`` pour un utilisateur inconnu.
        """
        if isinstance(user, Actor):
            return user
        return Actor.of(self.config.security, user)

    async def _acting(self, user: str | Actor) -> Actor:
        """L'acteur d'un appel de la librairie ; un utilisateur inconnu attend d'abord la part du jour, si elle est en route.

        En sécurité partagée, la console envoie sa part à chaque connexion. Un appel qui nomme un
        utilisateur créé pendant que l'instance était arrêtée ou coupée de la console peut arriver
        avant elle : il l'attend (``_fresh_part``) au lieu d'être refusé sur la part gardée. Passé ce
        court délai, ou hors de lui, le refus est celui de ``_actor``, et le journal dit l'âge de
        la part gardée. Un ``Actor`` déjà résolu par un accès (clé d'API, passerelle) n'attend jamais.
        """
        if isinstance(user, Actor):
            return user
        try:
            return Actor.of(self.config.security, user)
        except AccessDenied:
            if not await self._fresh_part(user):
                self._say_kept_part(user)
                raise
        return Actor.of(self.config.security, user)

    def _in_line(
        self,
        actor: Actor | None,
        agent: str,
        approver: Approver | None,
        answerer: Answerer | None,
    ) -> tuple[Approver | None, Answerer | None]:
        """L'approbateur et le répondeur en ligne, bornés aux droits du lanceur (§ 6.2, § 6.5).

        Ils agissent pour qui a lancé le run : ils ne prennent que ce qu'il peut
        trancher ou répondre, et c'est lui qui signe. Le reste attend un humain
        habilité, par un autre accès.
        """
        if actor is None:
            return approver, answerer
        return (
            None if approver is None else _for_launcher(actor, agent, approver),
            None if answerer is None else self._answering_for(actor, agent, answerer),
        )

    def _answering_for(self, actor: Actor, agent: str, answerer: Answerer) -> Answerer:
        """Le répondeur en ligne du lanceur : ``answer`` sur l'agent qui demande, sinon rien."""

        async def answer(pending: PendingQuestion) -> QuestionReply | NoAnswer:
            try:
                require(actor, "answer", agent=self._agents.get(pending.agent or agent))
            except AccessDenied as refused:
                # La question reste posée : un utilisateur habilité y répondra.
                return NoAnswer(reason=str(refused))
            reply = await answerer(pending)
            if isinstance(reply, QuestionReply):
                return reply.model_copy(update={"by": actor.user, "via": actor.via})
            return reply

        return answer

    def _require_on_run(self, actor: Actor, permission: Permission, state: RunState) -> None:
        """Les droits de l'acteur sur l'agent d'un run existant, chez le client du run."""
        require(actor, permission, agent=self._agents.get(state.agent), tenant=state.context.tenant_id)

    def _judged(self, judges: JudgesMode) -> JudgesMode:
        """Ce que l'appelant demande aux juges, si le profil le permet (fonction M4).

        ``skip`` retire un contrôle : c'est bon pour une mise au point, et
        c'est précisément ce qu'un profil ``prod`` refuse. Sans profil déclaré,
        rien ne change — la portée ``admin`` de l'accès REST reste la seule
        barrière, comme depuis 3.3.
        """
        if judges == "skip" and self.config.strict:
            raise ConfigError("Profil prod : judges='skip' retire un contrôle et n'y est pas permis")
        return judges

    @audited
    async def run(
        self,
        agent: str,
        message: str | Message,
        *,
        attachments: Sequence[Attachment] = (),
        session_id: SessionId | None = None,
        context: CallerContext | None = None,
        run_id: RunId | None = None,
        on_chunk: ChunkCallback | None = None,
        judges: JudgesMode = "auto",
        approver: Approver | None = None,
        tenant: TenantId | None = None,
        state: Mapping[str, JsonValue] | None = None,
        answerer: Answerer | None = None,
        user: str | Actor | Unchecked,
    ) -> RunResult:
        """Fait tourner un run jusqu'au bout et renvoie ce qu'il a produit.

        ``user`` : l'utilisateur qui lance (docs/loom_role_user.md). Ses droits
        sont vérifiés — ``run`` sur l'agent, et ``answer`` si le message répond
        à une question qui attend —, le client est le sien, et il devient le
        lanceur du run. ``AccessDenied`` sinon, avant que rien ne soit écrit.
        ``UNCHECKED`` est le chemin interne des évaluations : rien n'y est
        contrôlé.

        Une session où une question de cet agent attend sa réponse (wait_answer)
        prend le message comme réponse : la question reçoit ce texte, et c'est
        le run qui l'avait posée qui reprend — son résultat est rendu, avec son
        ``run_id``. ``answerer`` répond aux questions dans la boucle.

        Une pièce jointe refusée (format, taille) lève ``AttachmentError``
        avant que le run ne commence. ``judges`` (point 21) : ``auto``, chaque juge
        selon son ``when`` ; ``force``, tous (audit, évals) ; ``skip``, aucun.

        ``state`` : écritures du state de la session par l'application (décision D5 du state de session),
        ``None`` effaçant une clé. Contrôlées comme celles d'un outil, elles
        vont dans le ``run.started`` ; une écriture refusée, ou une clé
        ``required`` sans valeur, lève ``StateRefused`` (une ``ValueError``)
        avant que rien ne soit écrit (décision D13 du state de session). ``session_state(session_id)`` relit
        ensuite le state de la session.

        ``approver`` (point 28) : un approbateur en ligne, appelé dans la boucle
        pour chaque appel qui demande une approbation. Le run ne passe alors
        pas en pause — c'est le mode des scripts, de la CLI et des tests. Un
        autre accès peut trancher pendant qu'il attend (``approve()``, la
        console) : la première décision au journal vaut, et l'approbateur est
        abandonné. À l'échéance de la demande, le run se met en pause et
        l'expire (``approval.on_expiry``). Sans approbateur, l'approbation est
        asynchrone : le run s'arrête en ``PAUSED`` et ``approve()`` le reprend.
        Avec ``user``, l'approbateur en ligne agit
        pour lui (§ 6.2) : il ne tranche que ce que ses rôles lui permettent
        — ``self_approve`` compris, puisqu'il a lancé le run —, laisse le reste
        en pause, et c'est l'utilisateur qui signe. ``answerer`` de même : sans
        ``answer`` sur l'agent qui demande, la question attend.

        Un run arrêté par ``cancel()`` rend son résultat, au statut
        ``CANCELLED`` : l'appelant n'est pas annulé, et ne reçoit pas
        ``CancelledError``. Si c'est la tâche appelante qui est annulée
        (``task.cancel()``, délai), ``CancelledError`` se propage, sans
        ``run.cancelled`` : le run reste reprenable.

        Une file qui refuse un travail de suite (résumé, échéance d'une
        approbation) alors que le run est écrit ne fait pas échouer l'appel : la
        panne est journalisée (ERROR) et le résultat est celui du run.
        """
        actor = None if isinstance(user, Unchecked) else await self._acting(user)
        caller, who = await self._admitted(agent, context, tenant, actor)
        approver, answerer = self._in_line(actor, agent, approver, answerer)
        ctx = self.context(agent, who.id, on_chunk=on_chunk, approver=approver, answerer=answerer)
        routed = await self._routed(agent, who.id, session_id, message, attachments, state, run_id, actor=actor)
        if routed is not None:
            self._may_answer(actor, routed)
            return await self._answered_run(ctx, routed, message, caller, actor)
        await self._unclaimed(run_id, session_id, who.id)
        started = await self._start(ctx, message, attachments, session_id, caller, run_id, judges, state)
        return await self._result(started, actor)

    async def _routed(
        self,
        agent: str,
        tenant: TenantId,
        session_id: SessionId | None,
        message: str | Message,
        attachments: Sequence[Attachment],
        state: Mapping[str, JsonValue] | None,
        run_id: RunId | None,
        *,
        actor: Actor | None = None,
    ) -> _Routed | None:
        """La question de cet agent qui attend une réponse dans la session, s'il y en a une.

        Le message ne lui est donné que s'il n'est qu'un texte : avec des pièces
        jointes, des écritures du state ou un ``run_id`` choisi, c'est un
        nouveau tour, et le modèle apprend par une note que la question attend.
        De même quand ``actor`` ne peut pas y répondre (``answer`` sur l'agent
        qui l'a posée) : son message n'est pas une réponse, c'est un nouveau
        tour, et une ligne ``INFO`` le dit. Sans ``actor`` (évaluations), rien
        n'est contrôlé ici.
        """
        if session_id is None or attachments or state or run_id is not None:
            return None
        if not isinstance(message, str) or not message.strip():
            return None
        if not self._asks(tenant):
            # Aucun agent de ce client ne pose de question : rien à relire.
            return None
        events = await self._store.read(tenant, session_id)
        try:
            waiting = asking_in_session(events)
        except ProjectionError, ValidationError:
            # Session illisible : le démarrage du run le dira (``SessionUnreadable``).
            return None
        if not waiting:
            return None
        states = {s.run_id: s for s in _run_states(events)}
        for question in waiting:
            asker = states.get(question.run_id) if question.run_id else None
            owner = asker
            while owner is not None and owner.parent_run_id is not None:
                owner = states.get(owner.parent_run_id)
            if owner is not None and asker is not None and owner.agent == agent:
                if actor is not None and not permitted(actor, "answer", agent=self._agents.get(asker.agent), tenant=owner.context.tenant_id):
                    logger.info(
                        "Message de %s pris comme nouveau tour : il ne peut pas répondre à la question %s (agent %s)",
                        actor.user,
                        question.call_id,
                        asker.agent,
                        extra={"run_id": owner.run_id, "tenant_id": owner.context.tenant_id},
                    )
                    return None
                return _Routed(owner, question, asker.agent)
        return None

    def _may_answer(self, actor: Actor | None, routed: _Routed) -> None:
        """Répondre en écrivant, c'est aussi répondre : ``answer`` sur l'agent qui a demandé.

        Celui du run qui a posé la question — un sous-agent, s'il y en a un :
        c'est son ``access`` qui dit qui lui répond (§ 5.2, § 6.5).
        """
        if actor is not None:
            require(
                actor,
                "answer",
                agent=self._agents.get(routed.asker),
                tenant=routed.root.context.tenant_id,
            )

    async def _answered_later(
        self,
        routed: _Routed,
        message: str | Message,
        caller: CallerContext,
    ) -> RunId:
        """Le message devient la réponse, et la reprise du run part en file (``submit``)."""
        root, question, _ = routed
        text = message if isinstance(message, str) else message.text
        await self._write_answer(
            root.run_id,
            question.call_id,
            QuestionReply(text=text, by=caller.user_id, via=caller.via),
            session_id=root.session_id,
            tenant_id=root.context.tenant_id,
        )
        await self._queue.submit(
            Job(
                kind="resume",
                tenant_id=root.context.tenant_id,
                session_id=root.session_id,
                run_id=root.root_run_id,
            ),
            key=f"run:{root.root_run_id}",
        )
        return root.run_id

    def _asks(self, tenant: TenantId) -> bool:
        """Un agent de ce client a-t-il ``loom.ask`` ? Sans lui, aucune question n'attend."""
        config = self._tenants.get(tenant).config
        return any(getattr(tool, "python", None) == "loom.ask" for agent in config.agents for tool in agent.tools)

    async def _answered_run(
        self,
        ctx: RunContext,
        routed: _Routed,
        message: str | Message,
        caller: CallerContext,
        actor: Actor | None = None,
    ) -> RunResult:
        """Le message devient la réponse à la question, et le run qui l'a posée reprend.

        ``actor`` : l'appelant, pour qui le résultat dit ce qu'il peut trancher (``decidable``).
        """
        root, question, _ = routed
        text = message if isinstance(message, str) else message.text
        await self._write_answer(
            root.run_id,
            question.call_id,
            QuestionReply(text=text, by=caller.user_id, via=caller.via),
            session_id=root.session_id,
            tenant_id=root.context.tenant_id,
        )
        state = await self.state(root.run_id, session_id=root.session_id, tenant_id=root.context.tenant_id)
        writer = await self._writer(state.context.tenant_id, state.session_id)
        return await self._result(await self._piloted(ctx, state, writer), actor)

    @audited_stream
    async def stream(
        self,
        agent: str,
        message: str | Message,
        *,
        attachments: Sequence[Attachment] = (),
        session_id: SessionId | None = None,
        context: CallerContext | None = None,
        run_id: RunId | None = None,
        subruns: bool = True,
        judges: JudgesMode = "auto",
        approver: Approver | None = None,
        tenant: TenantId | None = None,
        state: Mapping[str, JsonValue] | None = None,
        answerer: Answerer | None = None,
        user: str | Actor,
    ) -> AsyncGenerator[StreamItem]:
        """Événements du journal et morceaux du modèle, dans l'ordre d'arrivée.

        Le run est lancé en tâche de fond ; abandonner l'itération l'annule.
        Son résultat se relit ensuite avec ``result(run_id)``. Avec
        ``subruns``, les événements des sous-runs sont mêlés au flux. Le flux
        ne montre que le journal de ce run — son client, sa session : le run
        d'un autre client qui aurait choisi le même ``run_id`` n'y paraît pas
        (dans un même client, ce ``run_id`` pris ailleurs est refusé :
        ``RunExists``).
        ``judges``, ``approver``, ``state`` et ``user`` : comme pour ``run``.

        Un run arrêté par ``cancel()`` termine le flux proprement, après
        ``run.cancelled`` ; l'arrêt de la tâche qui itère, lui, se propage.
        """
        chosen = run_id
        run_id = run_id or new_run_id()
        items: asyncio.Queue[StreamItem | None] = asyncio.Queue()

        async def on_chunk(chunk: ModelChunk) -> None:
            items.put_nowait(chunk)

        actor = await self._acting(user)
        caller, who = await self._admitted(agent, context, tenant, actor)
        approver, answerer = self._in_line(actor, agent, approver, answerer)
        ctx = self.context(agent, who.id, on_chunk=on_chunk, approver=approver, answerer=answerer)
        # Une question de cet agent attend dans la session : le message y répond, et
        # le flux est celui du run qui l'a posée (wait_answer).
        routed = await self._routed(agent, who.id, session_id, message, attachments, state, chosen, actor=actor)
        if routed is not None:
            self._may_answer(actor, routed)
            run_id = routed.root.run_id
        else:
            await self._unclaimed(chosen, session_id, who.id)
        tree = RunTree(run_id, subruns=subruns)
        summaries = OpeningSummaries(run_id)
        session = session_id or SessionId(run_id)

        def accept(event: Event) -> bool:
            # Comme ``follow`` : le journal du run d'abord. L'arbre ne doit rien
            # apprendre d'un autre client ni d'une autre session qui auraient
            # choisi le même ``run_id``, ni de leurs sous-runs. Le résumé de la
            # session fait à l'ouverture du run passe aussi : il est hors de
            # l'arbre, mais c'est ce run qui l'a déclenché.
            if event.tenant_id != who.id or event.session_id != session:
                return False
            return summaries.admit(event) or tree.admit(event)

        # Écoute posée avant le démarrage : l'arbre se reconnaît dans l'ordre d'écriture.
        with self._store.listen(items.put_nowait, accept=accept):
            task = asyncio.create_task(
                self._answered_run(ctx, routed, message, caller)
                if routed is not None
                else self._start(ctx, message, attachments, session_id, caller, run_id, judges, state)
            )
            task.add_done_callback(lambda _: items.put_nowait(None))
            try:
                while (item := await items.get()) is not None:
                    yield item
            finally:
                if not task.done():
                    task.cancel()
                # Attendre la fin du run sans avaler une annulation de l'appelant ; une
                # erreur du run (hors annulation) ressort, comme avant.
                await asyncio.wait({task})
                if not task.cancelled():
                    task.result()
            # Le run est terminé : une erreur de la boucle ressort ici.
            await task

    @audited
    async def resume(
        self,
        run_id: RunId,
        *,
        session_id: SessionId | None = None,
        tenant_id: TenantId | None = None,
        on_chunk: ChunkCallback | None = None,
        user: str | Actor,
    ) -> RunResult:
        """Reprend un run interrompu, là où son journal s'est arrêté.

        ``user`` : reprendre, c'est faire tourner l'agent — ``run`` sur lui,
        chez son client. ``AccessDenied`` sinon.
        """
        actor = await self._acting(user)
        tenant_id = tenant_id or actor.tenant
        state = await self.state(run_id, session_id=session_id, tenant_id=tenant_id)
        self._require_on_run(actor, "run", state)
        ctx = self.context(state.agent, state.context.tenant_id, on_chunk=on_chunk)
        writer = await self._writer(state.context.tenant_id, state.session_id)
        return await self._result(await self._piloted(ctx, state, writer), actor)

    def context(
        self,
        agent: str,
        tenant_id: TenantId | None = None,
        *,
        on_chunk: ChunkCallback | None = None,
        approver: Approver | None = None,
        answerer: Answerer | None = None,
    ) -> RunContext:
        """Contexte d'exécution d'un agent pour un client, monté au premier appel.

        Le client de modèle et les outils sont gardés d'un run à l'autre ; le
        contexte est gelé, ``on_chunk`` en donne donc une copie. Le montage a
        lieu **par client** (fonction L1) : la configuration qu'il voit, ses secrets,
        ses outils et ses connexions MCP lui appartiennent.
        """
        tenant = self._tenants.get(tenant_id)
        key = (agent, tenant.id)
        built = self._built.get(key)
        if built is None:
            built = build_agent(
                tenant.config,
                agent,
                self._store,
                registry=self._registry,
                environ=self._environ,
                mcp_pool=self._mcp,
                artifacts=self._artifacts,
                idempotency=self._idempotency,
                agents=partial(self.context, tenant_id=tenant.id),
                breakers=self._breakers,
                tenant=tenant,
                provided=self._models,
                threads=self._threads,
            )
            if self._intercept is not None:
                built.context.tools.replay = self._intercept
            self._built[key] = built
        # La concession appartient à l'instance, pas à la config de l'agent.
        context = replace(built.context, worker_id=self._worker_id, lease=self._config.execution.lease)
        if on_chunk is None and approver is None and answerer is None:
            return context
        return replace(
            context,
            on_chunk=on_chunk or context.on_chunk,
            approver=approver or context.approver,
            answerer=answerer or context.answerer,
        )

    # --- Rejouer un run ---------------------------------------------------------

    async def replay(
        self,
        run_id: RunId,
        *,
        session_id: SessionId | None = None,
        tenant_id: TenantId | None = None,
        mode: ReplayMode = "exact",
        models: Mapping[str, str] | None = None,
        doubles: Mapping[str, Double] | None = None,
        export: Path | None = None,
    ) -> ReplayReport:
        """Rejoue un run fini, à l'identique ou en variante, et dit où il s'écarte (fonction K6).

        La logique de l'agent — boucle, politiques, contrats, juges, budgets —
        tourne avec la config **d'aujourd'hui**. Au rejeu identique
        (``exact``), le monde — modèles, outils, sous-agents, approbateurs —
        est servi par le journal, sans appeler personne : un run qui se rejoue
        à l'identique prouve que la config produit encore exactement les mêmes
        requêtes, et le premier écart est rapporté avec la partie de la requête
        qui a changé.

        En variante (``variant``, J6.2b), une requête identique à une requête
        du journal reçoit sa réponse, les autres partent pour de vrai ; un
        outil est lu au journal sous les mêmes nom et arguments, sinon doublé
        (``doubles``, par nom d'outil), relancé pour un sous-agent, refusé s'il
        a des effets de bord, exécuté sinon ; le rapport compare les deux runs.
        ``models`` change le modèle d'une étape de l'agent : ``main``, un rôle,
        ou ``judge:<nom>``. Ce qu'une variante dépense n'entre pas dans les
        compteurs du client : seul le rapport le dit.

        Rien n'est écrit dans le journal ; ``export`` garde celui du rejeu en JSONL.
        """
        _check_mode(mode, models, doubles)
        tenant = self._tenants.get(tenant_id)
        session = session_id or SessionId(run_id)
        events = await self._store.read(tenant.id, session)
        return await self._replay_events(events, run_id, tenant, mode=mode, models=models, doubles=doubles, export=export)

    async def replay_journal(
        self,
        journal: Path | str | Sequence[Event],
        *,
        run_id: RunId | None = None,
        mode: ReplayMode = "exact",
        models: Mapping[str, str] | None = None,
        doubles: Mapping[str, Double] | None = None,
        export: Path | None = None,
    ) -> JournalReplay:
        """Rejoue les runs d'un journal JSONL, fichier ou événements déjà lus (jalon J6.3b).

        Le journal est celui qu'écrivent ``loom sessions export``, ``loom eval
        --export`` ou ``loom replay --export`` : il n'a pas à être dans le
        journal de l'instance. Chaque run racine fini est rejoué comme
        ``replay`` le ferait — à l'identique par défaut —, avec la config de
        l'instance et celle de son client, nommé par le journal ; ``run_id``
        n'en rejoue qu'un. Un run inachevé n'est pas rejoué : le rapport le
        nomme. ``export`` garde le journal d'un rejeu, donc d'un seul run.

        ``ReplayError`` si le journal ne se lit pas, ne donne aucun run fini à
        rejouer, ou si l'un de ses runs ne peut pas l'être (client ou agent
        absents de la config) : le message nomme le run.
        """
        _check_mode(mode, models, doubles)
        if isinstance(journal, (Path, str)):
            path: Path | None = Path(journal)
            events = await asyncio.to_thread(read_journal, Path(journal))
        else:
            path, events = None, list(journal)
        said = f"le journal {path}" if path is not None else "le journal"
        runs = journal_runs(events)
        if run_id is not None:
            found = next((e for e in events if e.run_id == run_id), None)
            if found is None:
                raise ReplayError(f"Run {run_id} introuvable dans {said}")
            # ``replay_run`` dit pourquoi un sous-run, un run système ou un
            # run inachevé ne se rejoue pas.
            runs = [JournalRun(found.tenant_id, found.session_id, run_id, found.agent or "", True)]
        finished = [run for run in runs if run.finished]
        unfinished = tuple(run.run_id for run in runs if not run.finished)
        if not finished:
            raise ReplayError(f"Rien à rejouer dans {said} : aucun run fini" + (f" ({len(unfinished)} inachevé(s))" if unfinished else ""))
        if export is not None and len(finished) > 1:
            raise ReplayError(f"'export' garde le journal d'un rejeu : {said} a {len(finished)} runs à rejouer, en nommer un (run_id)")
        reports: list[ReplayReport] = []
        for run in finished:
            try:
                tenant = self._tenants.get(run.tenant_id)
            except UnknownTenant as exc:
                raise ReplayError(f"Run {run.run_id} de {said} : {exc.args[0]}") from exc
            session = [e for e in events if e.tenant_id == run.tenant_id and e.session_id == run.session_id]
            reports.append(
                await self._replay_events(
                    session,
                    run.run_id,
                    tenant,
                    mode=mode,
                    models=models,
                    doubles=doubles,
                    export=export,
                )
            )
        return JournalReplay(journal=path, reports=tuple(reports), unfinished=unfinished)

    async def _replay_events(
        self,
        events: Sequence[Event],
        run_id: RunId,
        tenant: Tenant,
        *,
        mode: ReplayMode,
        models: Mapping[str, str] | None,
        doubles: Mapping[str, Double] | None,
        export: Path | None,
    ) -> ReplayReport:
        """Rejoue le run ``run_id`` des événements de sa session, pour ce client."""
        mounts: list[_ReplayMount] = []

        def context_for(
            store: EventStore,
            book: ReplayBook,
            tools: JournalTools | VariantTools,
            agent: str,
            _: TenantId,
        ) -> RunContext:
            config = swap_models(tenant.config, agent, models or {})
            build = partial(
                build_agent,
                registry=self._registry,
                environ=self._environ,
                mcp_pool=self._mcp,
                artifacts=self._artifacts,
            )
            mount = _ReplayMount(build, tenant, config, store, book, tools)
            mounts.append(mount)
            context = mount(agent)
            if doubles:
                mount.check_doubles(agent, doubles)
            return context

        try:
            return await replay_run(
                events,
                run_id,
                context_for,
                mode=mode,
                doubles=doubles,
                swapped=models,
                export=export,
            )
        finally:
            closing = Closing()
            for mount in mounts:
                with closing:
                    await mount.aclose()
            closing.raise_if_failed()

    # --- Évaluer un agent -------------------------------------------------------

    async def evaluate(
        self,
        suite: EvalSuite | Path | str,
        *,
        cases: Sequence[str] = (),
        variants: Sequence[str] = (),
        export: Path | None = None,
    ) -> EvalReport:
        """Joue une suite d'évals et dit, cas par cas et variante par variante, ce qui passe (fonction O1).

        La suite (``EvalSuite``, ou le chemin de son fichier YAML) porte des
        cas — une demande et ses attendus — et les variantes à comparer. Sans
        ``config`` dans la suite, c'est celle de cette instance qui sert.
        Chaque variante est montée **à part, en mémoire** : rien n'est écrit
        dans le journal de l'instance, rien n'entre dans les compteurs de ses
        clients ; ``export`` garde le journal de chaque run (un JSONL par run).
        Un outil à effets de bord n'est jamais exécuté : sa doublure répond,
        sinon le modèle reçoit une erreur. ``cases`` et ``variants`` n'en
        jouent qu'une partie. Ce qui est enregistré ici (``register``) — un
        outil, une doublure — sert aux variantes qui gardent la config de la
        suite.

        Les secrets de l'instance (``secrets``) et son profil servent comme
        pour ``run`` : aux instances que l'éval monte, et à son juge. Les
        clients de modèle fournis (``models``) servent à la place de ceux de la
        config, juge compris, mais seulement tant que l'éval joue la config de
        l'instance — ils portent des identifiants de **cette** config, pas de
        celle qu'une suite ou une variante désigne. L'éval ne les ferme pas.
        """
        # Import différé : le module des évals monte des instances de cette classe.
        from loom_ia.access.evals import evaluate

        loaded = suite if isinstance(suite, EvalSuite) else load_suite(suite)
        return await evaluate(
            loaded,
            config=self._config,
            environ=self._environ,
            profile=self._config.profile,
            cases=cases,
            variants=variants,
            export=export,
            registry=self._registry,
            secrets=self._secrets,
            models=self._models,
        )

    # --- Relire un run --------------------------------------------------------

    async def events(
        self,
        run_id: RunId,
        *,
        session_id: SessionId | None = None,
        tenant_id: TenantId | None = None,
        after_seq: int = 0,
        subruns: bool = True,
    ) -> list[Event]:
        """Événements d'un run dans l'ordre du journal, et ceux de ses sous-runs.

        ``subruns=False`` s'en tient au run. ``after_seq`` ne rend que la
        suite ; l'arbre, lui, se reconnaît depuis le début de la session.
        """
        tenant = tenant_id or DEFAULT_TENANT
        session = session_id or SessionId(run_id)
        if not subruns:
            own = RunTree(run_id, subruns=False)
            read = await self._store.read(tenant, session, after_seq=after_seq, run_id=run_id)
            return own.select(read)
        tree = RunTree(run_id)
        return [event for event in tree.select(await self._store.read(tenant, session)) if event.seq > after_seq]

    async def trace(
        self,
        run_id: RunId,
        *,
        session_id: SessionId | None = None,
        tenant_id: TenantId | None = None,
        content: bool = True,
    ) -> Trace:
        """La trace d'un run et de ses sous-runs : ses spans, tirés du journal (fonction K5, jalon J6.2c).

        Ce sont les spans de l'export OTel, avec un en-tête (statut, usage,
        coût, durée de pilotage) ; un run inachevé a la sienne, ses spans
        encore ouverts le disant. ``content=False`` la rend sans aucun contenu
        — ce que voit une clé sans ``read_content``. Pas de masquage par
        motifs : c'est la portée qui décide, les motifs sont pour les exports.
        """
        events = await self.events(run_id, session_id=session_id, tenant_id=tenant_id)
        if not any(event.run_id == run_id for event in events):
            raise UnknownRun(run_id)
        return run_trace(events, run_id, content=content)

    async def follow(
        self,
        run_id: RunId,
        *,
        session_id: SessionId | None = None,
        tenant_id: TenantId | None = None,
        after_seq: int = 0,
        subruns: bool = True,
    ) -> AsyncGenerator[Event]:
        """Événements déjà écrits, puis les suivants si le run tourne encore.

        Avec ``subruns``, ceux de ses sous-runs suivent aussi. L'itération
        s'arrête sur la clôture du run demandé, même si elle précède
        ``after_seq``. Un run inconnu lève ``UnknownRun``.
        """
        tenant = tenant_id or DEFAULT_TENANT
        session = session_id or SessionId(run_id)
        tree = RunTree(run_id, subruns=subruns)

        def in_session(event: Event) -> bool:
            return event.tenant_id == tenant and event.session_id == session

        # Abonnement posé avant la lecture : rien ne se perd entre les deux. Le
        # filtre de l'arbre s'applique ici, dans l'ordre du journal.
        async with self._store.subscribe(accept=in_session) as live:
            written = await self._store.read(tenant, session)
            if not any(event.run_id == run_id for event in written):
                raise UnknownRun(run_id)
            seen = 0
            for event in written:
                seen = event.seq
                if not tree.admit(event):
                    continue
                if event.seq > after_seq:
                    yield event
                if _closes(event, run_id):
                    return
            async for event in live:
                if event.seq <= seen or not tree.admit(event):
                    continue
                yield event
                if _closes(event, run_id):
                    return

    async def state(
        self,
        run_id: RunId,
        *,
        session_id: SessionId | None = None,
        tenant_id: TenantId | None = None,
    ) -> RunState:
        """État d'un run, reconstruit depuis son journal."""
        events = await self.events(run_id, session_id=session_id, tenant_id=tenant_id, subruns=False)
        if not events:
            raise UnknownRun(run_id)
        return fold(events, run_id)

    async def result(
        self,
        run_id: RunId,
        *,
        session_id: SessionId | None = None,
        tenant_id: TenantId | None = None,
        user: str | Actor | None = None,
    ) -> RunResult:
        """Ce qu'un run a produit, relu depuis son journal : réponse, coûts, verdicts.

        Avec ``user``, le résultat dit aussi quelles demandes en attente cet
        utilisateur peut trancher (``decidable``) et à quelles questions il
        peut répondre (``answerable``). Rien n'est contrôlé de plus qu'avant :
        c'est une lecture. Un utilisateur inconnu lève ``AccessDenied``.
        """
        tenant = tenant_id or DEFAULT_TENANT
        events = await self._store.read(tenant, session_id or SessionId(run_id))
        if not any(event.run_id == run_id for event in events):
            raise UnknownRun(run_id)
        result = RunResult.of(fold(events, run_id), events)
        if user is None:
            return result
        return self._for_caller(result, await self._acting(user), events, tenant)

    async def consumption(
        self,
        tenant_id: TenantId | None = None,
        *,
        period: BudgetPeriod = "day",
    ) -> TenantConsumption:
        """Ce qu'un client a dépensé sur la journée ou le mois en cours (fonction L3, jalon J5.1b).

        Relu dans le journal à chaque appel, et non pris au compteur : c'est
        une question qu'un humain pose, et elle doit valoir même pour un client
        sans budget — dont le compteur ne retient rien.
        """
        tenant = self._tenants.get(tenant_id)
        return await self._usage.consumption(tenant.id, tenant.budget, period)

    async def report(
        self,
        run_id: RunId | None = None,
        *,
        session_id: SessionId | None = None,
        tenant_id: TenantId | None = None,
    ) -> UsageReport:
        """Rapport de consommation (fonction J5) : d'un run et de ses sous-runs, ou de toute une session.

        Sans ``run_id``, ``session_id`` est requis.
        """
        if run_id is None and session_id is None:
            raise ValueError("report() demande un run_id ou un session_id")
        tenant = tenant_id or DEFAULT_TENANT
        session = session_id or SessionId(str(run_id))
        events = await self._store.read(tenant, session)
        if run_id is not None and not any(e.run_id == run_id for e in events):
            raise UnknownRun(run_id)
        return usage_report(events, session, run_id)

    async def artifact(self, uri: str) -> bytes:
        """Octets d'un fichier du stockage ; lève ``ArtifactNotFound``."""
        return await self._artifacts.get(uri)

    # --- Sessions (fonction F7) --------------------------------------------------------

    async def sessions(self, *, tenant_id: TenantId | None = None) -> list[SessionRecord]:
        """Sessions du client, de la plus récemment écrite à la plus ancienne."""
        return await self._store.sessions(tenant_id or DEFAULT_TENANT)

    async def runs(
        self,
        *,
        tenant_id: TenantId | None = None,
        agent: str | None = None,
        status: Sequence[RunStatus] = (),
        since: datetime | None = None,
        until: datetime | None = None,
        limit: int = RUNS_LIMIT,
        sessions: int = SESSIONS_READ,
    ) -> RunPage:
        """Runs du client, du plus récent au plus ancien (fonction K5, point 32).

        Lus **au journal**, session par session, de la plus récemment écrite à
        la plus ancienne, jusqu'à ce que la page soit pleine et qu'aucune
        session restante ne puisse porter un run plus récent que son dernier
        (un run n'est jamais plus récent que la dernière écriture de sa
        session) : les chiffres sont exactement ceux de la fiche d'une
        session, et il n'y a aucune projection à tenir à jour, à reconstruire
        ou à resynchroniser. Le prix est une lecture par session ouverte, et
        deux bornes le tiennent : ``limit`` runs rendus au plus, ``sessions``
        journaux ouverts au plus, chacune de 1 à 200 (``RUNS_MAX``,
        ``SESSIONS_MAX``, comme en REST ; ``ValueError`` au-delà). Quand une
        borne arrête la recherche, la page le dit (``truncated``) — il peut y
        avoir d'autres runs derrière.

        ``since`` et ``until`` se comparent à la **dernière** écriture du run.
        La lecture s'arrête à la première session écrite avant ``since`` : ni
        elle ni les suivantes ne peuvent porter un run assez récent, et la page
        n'est donc pas ``truncated`` pour autant.
        Un sous-run est listé comme les autres, en nommant son délégant.

        Un journal de session illisible n'empêche pas de lire les autres : il
        est sauté, avec un avertissement qui nomme le client et la session, et
        ses runs ne sont pas listés. Il compte parmi les journaux ouverts
        (``scanned``) et la page ne le signale pas : le journal fait foi, et
        c'est lui qu'il faut réparer.
        """
        if not 1 <= limit <= RUNS_MAX:
            raise ValueError(f"limit : de 1 à {RUNS_MAX}, reçu {limit}")
        if not 1 <= sessions <= SESSIONS_MAX:
            raise ValueError(f"sessions : de 1 à {SESSIONS_MAX}, reçu {sessions}")
        tenant = tenant_id or DEFAULT_TENANT
        known = await self._store.sessions(tenant)
        found: list[RunListed] = []
        scanned = 0
        truncated = False
        for record in known:
            if since is not None and record.updated_at < since:
                # Plus ancienne que ``since`` : ses runs aussi, et ceux de toutes
                # les sessions qui suivent. Rien n'est laissé derrière.
                break
            if scanned >= sessions or (len(found) >= limit and record.updated_at < found[-1].updated_at):
                # Un run n'est jamais plus récent que la dernière écriture de sa
                # session : plus aucune de celles qui restent n'en a de plus
                # récent que le dernier de la page.
                truncated = True
                break
            scanned += 1
            try:
                events = await self._store.read(tenant, record.session_id)
                listing = [RunListed.of(fold(own, own[0].run_id), own) for own in _by_run(events).values()]
            except _UNREADABLE as error:
                _unreadable("Runs", tenant, record.session_id, error)
                continue
            for listed in listing:
                if _keeps(listed, agent=agent, status=status, since=since, until=until):
                    found.append(listed)
            # La page en cours : au plus ``limit`` runs, les plus récents trouvés.
            found.sort(key=lambda run: run.updated_at, reverse=True)
            if len(found) > limit:
                found, truncated = found[:limit], True
        return RunPage(runs=tuple(found), scanned=scanned, truncated=truncated)

    async def query(self, query: EventQuery) -> list[Event]:
        """Événements du journal qui satisfont ces critères (point 32, fonction K5).

        C'est la lecture des traces : le journal **est** la trace, et
        ``EventQuery`` est la façon de l'interroger. L'ordre est celui des
        identifiants d'événement — donc celui du temps —, et ``after`` reprend
        la pagination où elle s'était arrêtée.
        """
        return await self._store.query(query)

    async def session(
        self,
        session_id: SessionId,
        *,
        tenant_id: TenantId | None = None,
        user: str | Actor | None = None,
    ) -> SessionInfo:
        """Fiche d'une session : ses runs, et ce qu'il faut trancher pour qu'elle avance.

        Le journal est lu une fois et replié run par run. Une session inconnue
        lève ``UnknownSession`` — un journal vide n'existe pas. Avec ``user``,
        la fiche dit aussi quelles demandes en attente il peut trancher lui-même
        (``decidable``) et à quelles questions il peut répondre
        (``answerable``) : une session rouverte n'a pas d'approbateur ni de
        répondeur en ligne pour le dire. Un utilisateur inconnu lève
        ``AccessDenied``.
        """
        tenant = tenant_id or DEFAULT_TENANT
        events = await self._store.read(tenant, session_id)
        if not events:
            raise UnknownSession(session_id)
        states = _run_states(events)
        approvals = tuple(approval for state in states for approval in state.awaiting)
        questions = tuple(question for state in states for question in state.asking)
        reader = None if user is None else await self._acting(user)
        return SessionInfo(
            session_id=session_id,
            last_seq=events[-1].seq,
            updated_at=events[-1].ts,
            runs=tuple(RunSummary.of(state) for state in states),
            pending_approvals=approvals,
            pending_questions=questions,
            decidable=() if reader is None else _decidable_by(reader, approvals, events, tenant),
            answerable=() if reader is None else _answerable_by(reader, questions, events, self._agents),
        )

    async def session_files(
        self,
        session_id: SessionId,
        *,
        tenant_id: TenantId | None = None,
        origin: Sequence[ArtifactOrigin] = (),
    ) -> tuple[SessionFile, ...]:
        """Fichiers d'une session, dans l'ordre où ils ont été rangés.

        Les fichiers d'un même lot d'appels sont rangés dans l'ordre où leurs
        outils finissent, qui peut changer d'une exécution à l'autre.

        Tirés du journal (``artifact.stored``), qui est la seule description des
        fichiers : rien n'est écrit à côté du stockage, la liste vaut pour les
        journaux déjà écrits, et le sceau comme la suppression RGPD la suivent
        sans rien à faire. ``origin`` filtre (``attachment``, ``tool_output``,
        ``offload``). Une session inconnue lève ``UnknownSession``.
        """
        events = await self._store.read(tenant_id or DEFAULT_TENANT, session_id)
        if not events:
            raise UnknownSession(session_id)
        tools = {(event.run_id, event.payload.call_id): event.payload.tool_name for event in events if isinstance(event.payload, ToolCalled)}
        found: dict[str, SessionFile] = {}
        for event in events:
            stored = event.payload
            if not isinstance(stored, ArtifactStored) or (origin and stored.origin not in origin):
                continue
            if (known := found.get(stored.uri)) is not None:
                found[stored.uri] = known.model_copy(update={"count": known.count + 1})
                continue
            found[stored.uri] = SessionFile(
                uri=stored.uri,
                file=ArtifactLocation.parse(stored.uri).name,
                name=stored.name,
                media_type=stored.media_type,
                size=stored.size,
                origin=stored.origin,
                run_id=event.run_id,
                agent=event.agent,
                call_id=stored.call_id,
                tool_name=tools.get((event.run_id, stored.call_id or "")),
                stored_at=event.ts,
            )
        return tuple(found.values())

    async def session_file(self, session_id: SessionId, file: str, *, tenant_id: TenantId | None = None) -> tuple[SessionFile, bytes]:
        """Un fichier de la session, désigné par son nom dans le stockage, et ses octets.

        Cherché parmi les fichiers que le journal de **cette** session décrit :
        un nom qui n'y est pas lève ``ArtifactNotFound``, quel que soit le
        stockage — on ne lit pas un fichier d'une autre session ou d'un autre
        client en devinant son condensé.
        """
        for described in await self.session_files(session_id, tenant_id=tenant_id):
            if described.file == file:
                return described, await self._artifacts.get(described.uri)
        raise ArtifactNotFound(f"{session_id}/{file}")

    # --- Ce que l'approbateur examine (§ 6.7 de l'analyse de l'exportateur) ---------------

    @audited
    async def approval_details(
        self,
        run_id: RunId,
        *,
        call_id: str | None = None,
        session_id: SessionId | None = None,
        tenant_id: TenantId | None = None,
        user: str | Actor,
    ) -> tuple[ApprovalDetail, ...]:
        """Les demandes en attente du run et de ses sous-runs que ``user`` peut trancher, en détail.

        Chacune avec ses arguments et son motif tels quels, sans les motifs de
        ``telemetry.redaction`` : l'approbateur voit ce qu'il approuve, et peut
        le corriger. Il faut ``read_content`` sur l'agent de chaque demande,
        comme pour lire le contenu d'un run (``query``), et pouvoir la trancher
        (les mêmes règles qu'``approve``) : ``AccessDenied`` sinon, si aucune ne
        reste. Avec aussi les fichiers que l'appel désigne, et si un aperçu
        existe. Vide si rien n'attend.
        """
        actor = await self._acting(user)
        tenant = tenant_id or actor.tenant
        details: list[ApprovalDetail] = []
        for owner, request in await self._examined(run_id, call_id, session_id=session_id, tenant=tenant, actor=actor):
            tool = self._approval_tool(owner.agent, tenant, request.tool_name)
            details.append(
                ApprovalDetail.model_validate(
                    {
                        **request.model_dump(),
                        "run_id": owner.run_id,
                        "agent": owner.agent,
                        "files": cited_files(tool, request.arguments),
                        "preview": previews(tool),
                    }
                )
            )
        return tuple(details)

    @audited
    async def approval_file(
        self,
        run_id: RunId,
        call_id: str,
        path: str,
        *,
        session_id: SessionId | None = None,
        tenant_id: TenantId | None = None,
        user: str | Actor,
        max_bytes: int | None = None,
    ) -> ApprovalFile:
        """Un fichier qu'une demande en attente désigne (cas 2), lu dans son dossier ; rien n'est écrit.

        Seul un chemin que l'outil désigne pour cet appel est servi, rapporté à
        son dossier déclaré ; un lien qui en sort est refusé. Droits comme
        ``approval_details`` ; ``UnknownApproval`` si l'appel n'attend pas ;
        ``ApprovalFileRefused`` si le fichier ne peut pas être servi.
        """
        actor = await self._acting(user)
        tenant = tenant_id or actor.tenant
        ((owner, request),) = await self._examined(run_id, call_id, session_id=session_id, tenant=tenant, actor=actor, one=True)
        tool = self._approval_tool(owner.agent, tenant, request.tool_name)
        if path not in cited_files(tool, request.arguments):
            raise ApprovalFileRefused("not_cited", f"{path} n'est pas un fichier que l'appel {call_id} désigne")
        bound = max_bytes or self._approval_max()
        try:
            data = await asyncio.to_thread(cited_bytes, tool, request.arguments, path, max_bytes=bound)
        except ToolError as error:
            code: ApprovalFileCode = "too_large" if "dépasse" in str(error) else "unreadable"
            raise ApprovalFileRefused(code, str(error).rstrip(".")) from None
        name = PurePosixPath(path).name
        return ApprovalFile(name=name, media_type=mimetypes.guess_type(name)[0] or "application/octet-stream", data=data)

    @audited
    async def approval_preview(
        self,
        run_id: RunId,
        call_id: str,
        *,
        session_id: SessionId | None = None,
        tenant_id: TenantId | None = None,
        user: str | Actor,
        max_bytes: int | None = None,
        within: float | None = None,
    ) -> ApprovalFile:
        """Le fichier qu'un appel en attente écrirait (cas 3), rendu en mémoire avec ses arguments exacts.

        Rien n'est écrit, ni sur le disque, ni au journal : l'aperçu ne vaut pas
        exécution, et l'appel approuvé est rendu de nouveau. Il lit ce que l'appel
        lirait (images, sources) : la demande que l'approbateur examine les
        couvre. Borné par ``within`` (secondes) et ``max_bytes`` (``console.files`` par
        défaut) ; au-delà du délai, le rendu en cours finit dans son fil, et son
        résultat est perdu. Droits comme ``approval_details``.
        """
        actor = await self._acting(user)
        tenant = tenant_id or actor.tenant
        ((owner, request),) = await self._examined(run_id, call_id, session_id=session_id, tenant=tenant, actor=actor, one=True)
        tool = self._approval_tool(owner.agent, tenant, request.tool_name)
        if not previews(tool):
            raise ApprovalFileRefused("no_preview", f"l'outil {request.tool_name} ne sait pas rendre d'aperçu")
        console = self.config.console
        delay = within or (console.files.preview_timeout if console is not None else PREVIEW_TIMEOUT)
        try:
            async with asyncio.timeout(delay):
                rendered = await asyncio.to_thread(previewed, tool, request.arguments)
        except TimeoutError:
            raise ApprovalFileRefused("preview_timeout", f"aperçu non rendu en {delay:g} s") from None
        except ToolError as error:
            raise ApprovalFileRefused("preview_failed", str(error).rstrip(".")) from None
        if rendered is None:
            raise ApprovalFileRefused("no_preview", f"l'appel {call_id} n'écrit pas de fichier")
        bound = max_bytes or self._approval_max()
        if len(rendered.data) > bound:
            raise ApprovalFileRefused("too_large", f"aperçu de {len(rendered.data)} octets, {bound} au plus")
        return ApprovalFile(name=rendered.name, media_type=rendered.media_type, data=rendered.data, warnings=rendered.warnings)

    async def _examined(
        self,
        run_id: RunId,
        call_id: str | None,
        *,
        session_id: SessionId | None,
        tenant: TenantId,
        actor: Actor,
        one: bool = False,
    ) -> list[tuple[RunState, PendingApproval]]:
        """Les demandes en attente que l'acteur peut trancher et lire, dans l'arbre du run.

        ``one`` : la demande ``call_id``, seule ; ``UnknownApproval`` si elle n'attend pas.
        """
        events = await self._store.read(tenant, session_id or SessionId(run_id))
        tree = RunTree(run_id).select(events)
        if not tree:
            raise UnknownRun(run_id)
        asked = [(owner, request) for owner in _awaiting_runs(tree) for request in owner.awaiting if call_id is None or request.call_id == call_id]
        if not asked:
            if one:
                raise UnknownApproval(run_id, call_id or "")
            return []
        kept = _decidable(actor, asked, tree, tenant, amend=False).kept
        for agent in dict.fromkeys(owner.agent for owner, _ in kept):
            spec = self._agents.get(agent) if agent in self._agents.names else None
            require(actor, "read_content", agent=spec, tenant=tenant)
        return kept

    def _approval_tool(self, agent: str, tenant: TenantId, tool_name: str) -> object:
        """L'outil d'une demande, tel que l'agent du client le monte ; ``None`` s'il n'y est plus (un outil MCP, ouvert par run)."""
        if agent not in self._agents.names:
            return None
        return self.context(agent, tenant).tools.get(tool_name)

    def _approval_max(self) -> int:
        console = self.config.console
        return console.files.max_size if console is not None else APPROVAL_FILE_MAX

    async def export_session(self, session_id: SessionId, *, tenant_id: TenantId | None = None) -> list[Event]:
        """Tous les événements d'une session, dans l'ordre du journal.

        Les fichiers n'y sont pas : chaque événement porte leur URI, et
        ``artifact(uri)`` en rend les octets.
        """
        events = await self._store.read(tenant_id or DEFAULT_TENANT, session_id)
        if not events:
            raise UnknownSession(session_id)
        return events

    async def session_state(self, session_id: SessionId, *, tenant_id: TenantId | None = None) -> dict[str, JsonValue]:
        """State de la session, relu dans son journal : ce qui est écrit, sans valeurs par défaut.

        Ce que l'application a posé à l'ouverture de chaque run, et ce que les
        outils des runs terminés ont écrit (décision D2 du state de session). ``UnknownSession`` si la session
        n'a aucun événement ; ``SessionUnreadable`` si l'un de ses runs ne se relit pas.
        """
        events = await self._store.read(tenant_id or DEFAULT_TENANT, session_id)
        if not events:
            raise UnknownSession(session_id)
        try:
            return session_state(events)
        except (ProjectionError, ValidationError) as error:
            raise SessionUnreadable(session_id, error) from error

    async def delete_session(self, session_id: SessionId, *, tenant_id: TenantId | None = None) -> SessionDeletion:
        """Supprime physiquement une session : ses clés, ses fichiers, son journal (RGPD).

        Le journal part en dernier : tant qu'il est là, on sait ce qu'il reste
        à retirer. Les clés d'idempotence partent avec lui — une clé métier
        peut porter une référence client (« relance:D-2026-042 »), et l'effet
        qu'elle protégeait n'a plus de trace de toute façon.

        Un identifiant de session ou de client vide est refusé (``UnusableId``)
        **avant** de toucher à quoi que ce soit : il ne doit jamais se lire comme
        « tout le client ». Un ``tenant_id`` vide n'est pas non plus pris pour le
        client par défaut — seul ``None`` l'est.
        """
        tenant = tenant_id if tenant_id is not None else DEFAULT_TENANT
        check_deletable_id("Client", tenant)
        check_deletable_id("Session", session_id)
        keys = 0
        if self._idempotency is not None:
            keys = await self._idempotency.forget(tenant, session_id)
        artifacts = await self._artifacts.delete(tenant, session_id)
        events = await self._store.delete(tenant, session_id)
        self._writers.forget(tenant, session_id)
        if self._console_exporter is not None:
            # La console efface sa copie (Q-10) ; ailleurs, l'exportateur le constate.
            await self._console_exporter.session_deleted(tenant, session_id)
        return SessionDeletion(session_id=session_id, events=events, artifacts=artifacts, keys=keys)

    async def apply_retention(
        self,
        *,
        tenant_id: TenantId | None = None,
        dry_run: bool = True,
        now: datetime | None = None,
    ) -> RetentionReport:
        """Efface les sessions dormantes au-delà de la borne (`storage.retention`, jalon J5.5c).

        Une session est choisie sur sa **dernière écriture**, et sur rien
        d'autre : aucun contenu n'est lu, si bien qu'un journal scellé dont la
        clé a disparu s'efface aussi — c'est là que la place serait perdue pour
        de bon. Conséquence assumée : une session qui portait un run en pause
        part comme les autres si elle est restée muette plus longtemps que la
        borne.

        ``dry_run`` est le défaut : le rapport dit ce qui partirait, et rien
        n'est supprimé. Les fichiers et les clés d'une session ne se comptent
        qu'en la supprimant, donc ils restent inconnus (``None``) en essai à
        blanc ; le nombre d'événements, lui, est la longueur du journal, que la
        marque de la session donne sans rien ouvrir.

        Une session que le journal liste sous un identifiant vide n'est jamais
        prise pour tout le client : elle reste en place, un avertissement la
        nomme, et le balayage des autres continue (voir ``delete_session``).

        Rien ne se déclenche tout seul : c'est `loom retention` qui appelle, et
        la plateforme qui le met à l'heure (jalon J5.4c).
        """
        moment = now or datetime.now(UTC)
        tenants = (tenant_id,) if tenant_id is not None else self._config.tenant_ids
        days = {tenant: self._config.retention_days(tenant) for tenant in tenants}
        scanned = 0
        kept = 0
        swept: list[SessionSwept] = []
        for tenant, bound in days.items():
            if bound is None:
                continue
            limit = moment - timedelta(days=bound)
            for record in await self._store.sessions(tenant):
                scanned += 1
                if record.updated_at >= limit:
                    kept += 1
                    continue
                try:
                    swept.append(await self._sweep(tenant, record, dry_run=dry_run))
                except UnusableId:
                    logger.warning(
                        "Rétention : session %r du client %r laissée en place, identifiant vide",
                        record.session_id,
                        tenant,
                    )
        return RetentionReport(
            dry_run=dry_run,
            days=days,
            scanned=scanned,
            kept=kept,
            swept=tuple(swept),
            audit=await self._sweep_audit(moment, dry_run=dry_run) if tenant_id is None else None,
        )

    async def _sweep_audit(self, moment: datetime, *, dry_run: bool) -> AuditSwept | None:
        """Les lignes du fichier d'audit plus vieilles que ``security.audit.retention_days``."""
        declared = self._config.security.audit
        if declared is None or declared.retention_days is None:
            return None
        swept = await asyncio.to_thread(audit.sweep, declared.path, declared.retention_days, now=moment, dry_run=dry_run)
        return AuditSwept(days=declared.retention_days, scanned=swept.scanned, removed=swept.removed)

    async def _sweep(self, tenant: TenantId, record: SessionRecord, *, dry_run: bool) -> SessionSwept:
        """Retire une session dormante, ou dit ce qui partirait (``dry_run``) : en essai à blanc, fichiers et clés restent inconnus."""
        found = SessionSwept(
            tenant_id=tenant,
            session_id=record.session_id,
            last_write=record.updated_at,
            events=record.last_seq,
        )
        if dry_run:
            return found
        removed = await self.delete_session(record.session_id, tenant_id=tenant)
        return found.model_copy(
            update={
                "events": removed.events,
                "artifacts": removed.artifacts,
                "keys": removed.keys,
            }
        )

    # --- Cycle de vie ---------------------------------------------------------

    async def aclose(self, *, wait: bool = True) -> None:
        """Ferme les clients de modèle, les connexions MCP, et les stockages venus de la config.

        Chaque étape est tentée, même si une précédente a levé : une connexion
        MCP qui plante à la fermeture ne laisse pas le journal ouvert derrière
        elle. L'échec est levé une fois tout fermé — le premier, ou
        l'annulation si l'appelant a été annulé —, les autres sont journalisés
        (``Closing``).

        ``wait=False`` n'attend pas les tâches de fond de l'instance (runs
        soumis, reprises mises en file, résumés) : elles sont annulées. Rien
        n'est perdu pour autant, le journal fait foi et le run reste à
        reprendre (``resume``, ``recover``, un worker) ; c'est ce que fait
        ``loom approve --no-wait``. Une tâche déjà en route garde sa concession
        jusqu'au terme du bail. Sans effet avec une file qui ne fait que
        publier : ce qu'elle a publié tourne ailleurs.
        """
        closing = Closing()
        abandon = None if wait else getattr(self._queue, "abandon", None)
        if abandon is not None:
            with closing:
                await abandon()
        # Les tâches de fond se servent des agents : on les attend d'abord.
        with closing:
            await self._queue.aclose()
        # Les runs sont finis : ce qui reste à exporter se relit au journal,
        # donc avant de le fermer.
        with closing:
            self._exporting.close()
        if self._exporter is not None:
            with closing:
                await self._exporter.aclose(self._config.execution.shutdown_timeout)
        # La console : plus de commande en cours ; plus rien de neuf à exporter ; ce qui reste part, dans le délai,
        # et ce qui n'est pas acquitté sera relu au prochain démarrage. Puis ``bye``.
        commands, self._console_commands = self._console_commands, None
        if commands is not None:
            with closing:
                await commands.aclose()
        with closing:
            self._console_listening.close()
        exporter = self._console_exporter
        if exporter is not None:
            # Détaché après son arrêt : les acquittements des derniers lots lui reviennent encore.
            with closing:
                await exporter.aclose(self._console_grace)
            self._console_exporter = None
        console, self._console = self._console, None
        if console is not None:
            with closing:
                await console.aclose()
        tasks, self._console_tasks = self._console_tasks, []
        # Le délai est passé (``exporter.aclose``) : ce qui attend encore, une
        # connexion qui ne vient pas, est arrêté.
        for task in tasks:
            if not task.done():
                task.cancel()
        if tasks:
            await asyncio.wait(tasks)
        cursor, self._console_cursor = self._console_cursor, None
        if cursor is not None:
            with closing:
                await cursor.aclose()
        for built in self._built.values():
            with closing:
                await built.aclose()
        # Les outils encore au travail : attendus au plus ``grace``, en le disant (décision D-5 du délai et des threads).
        with closing:
            await self._threads.aclose()
        if self._mcp is not None:
            with closing:
                await self._mcp.aclose()
        self._built.clear()
        self._writers.clear()
        # Les stockages créés pour un client appartiennent au routeur, quoi
        # qu'il advienne de celui de la racine.
        with closing:
            await self._router.aclose()
        if self._owns_store:
            with closing:
                await self._shared_store.aclose()
        if self._owns_artifacts:
            with closing:
                await self._shared_artifacts.aclose()
        # Le bus d'abord : sa fermeture met fin au suivi, qu'on attend ensuite.
        if self._bus is not None:
            with closing:
                await self._bus.aclose()
        following, self._following = self._following, None
        if following is not None:
            # Un suivi qui attend de se réabonner (bus en panne) ne verrait pas
            # le bus fermé : l'annulation coupe l'attente. ``wait`` ne relève
            # pas cette annulation, qui n'est pas celle de l'appelant.
            following.cancel()
            with closing:
                await asyncio.wait({following})
        closer = getattr(self._idempotency, "aclose", None)
        if closer is not None:
            with closing:
                await closer()
        if self._owns_counter:
            with closing:
                await self._counter.aclose()
        closing.raise_if_failed()

    async def __aenter__(self) -> Self:
        """Ouvre l'instance, et met une oreille sur le bus s'il y en a un.

        Le suivi du bus demande une boucle : il ne peut pas démarrer à la
        construction. Une instance utilisée sans ``async with`` écrit et lit
        normalement, mais ne verra pas ce que les autres process écrivent.
        """
        if self._bus is not None and self._following is None:
            self._following = asyncio.create_task(self._store.follow(), name="loom-bus")
        return self

    async def __aexit__(self, *exc: object) -> None:
        await self.aclose()

    async def _piloted(self, ctx: RunContext, state: RunState, writer: SessionWriter | None) -> RunState:
        """Pilote un run dans une tâche suivie, que ``cancel`` sait retrouver.

        Si l'appelant est annulé (``task.cancel()``, délai), la tâche l'est
        aussi : elle n'écrit rien de plus, le run reste reprenable, et
        l'annulation se propage (``CancelledError``). Seul ``cancel`` écrit
        ``run.cancelled``.

        Quand c'est ``cancel`` qui interrompt le pilote, l'appelant n'est pas
        annulé : il n'a pas à recevoir ``CancelledError``, qui lui ferait croire
        qu'on l'arrête, lui. Il attend la fin de l'arrêt, comme un pilote en
        attente, et reçoit le run tel que le journal le dit — ``CANCELLED``.
        Si l'arrêt n'a pas clos le run (il a échoué), le run reste reprenable et
        l'interruption se propage comme avant.

        Un run n'a qu'un pilote à la fois dans l'instance : deux tâches sur le
        même run répètent l'outil, puis le journal ne se relit plus. Un second
        pilotage attend donc la fin du premier, puis relit le journal avant de
        rien faire : un run fini est rendu tel quel, un run laissé en pause et
        réveillé entre-temps — une approbation — repart. Le second pilotage ne
        sert donc ses ``on_chunk`` que si le run reste à faire.
        """
        key = (state.context.tenant_id, state.session_id, state.run_id)
        async with self._holding(key):
            task = asyncio.create_task(
                drive(
                    ctx,
                    state.run_id,
                    session_id=state.session_id,
                    tenant_id=state.context.tenant_id,
                    writer=writer,
                )
            )
            self._driving[key] = task
            try:
                return await task
            except asyncio.CancelledError as interruption:
                if _caller_cancelled():
                    raise
                interrupted = interruption
            finally:
                if self._driving.get(key) is task:
                    del self._driving[key]
                if not task.done():
                    task.cancel()
                    # Sans avaler une annulation de l'appelant ; une erreur du pilote
                    # (hors annulation) ressort, comme avant.
                    await asyncio.wait({task})
                    if not task.cancelled():
                        task.result()
        # ``cancel`` tient le run jusqu'à la clôture : on la laisse s'écrire, puis
        # le journal dit ce qu'il en est.
        async with self._holding(key):
            final = await self.state(state.run_id, session_id=state.session_id, tenant_id=state.context.tenant_id)
        if final.finished:
            return final
        raise interrupted

    @asynccontextmanager
    async def _holding(self, key: RunKey, *, takeover: bool = False) -> AsyncGenerator[None]:
        """Tient un run le temps du bloc : un seul pilotage, ou un seul arrêt, à la fois.

        Qui arrive pendant qu'un autre tient le run attend qu'il le lâche.
        ``takeover`` (``cancel``) ne fait pas la queue : il prend la place de
        celui qu'il interrompt, pour que les pilotes en attente ne repartent
        pas avant que ``run.cancelled`` soit écrit.
        """
        if not takeover:
            while (held := self._held.get(key)) is not None:
                await held.wait()
        mine = self._held[key] = asyncio.Event()
        try:
            yield
        finally:
            if self._held.get(key) is mine:
                del self._held[key]
            mine.set()

    @audited
    async def cancel(
        self,
        run_id: RunId,
        *,
        session_id: SessionId | None = None,
        tenant_id: TenantId | None = None,
        user: str | Actor,
    ) -> bool:
        """Arrête un run et écrit ``run.cancelled`` (fonction A5) ; faux s'il est déjà fini.

        ``user`` : ``cancel`` sur l'agent du run, chez son client ; il signe
        l'arrêt (``by``, et ``via`` pour une passerelle). ``AccessDenied``
        sinon, et rien n'est interrompu.

        Le run piloté ici est d'abord interrompu, puis clos au journal. Un run
        que cette instance ne pilote pas — repris ailleurs, ou laissé en plan
        par un plantage — est clos directement. Ses sous-runs encore ouverts
        sont annulés avec lui (``reason: parent``), dans la même écriture.

        Un run annulé est **terminal** : il ne se reprend pas. Un run seulement
        interrompu, lui, ne laisse rien au journal et repart où il en était.
        Qui pilotait le run ici (``run``, ``stream``, ``resume``) n'est pas
        annulé pour autant : il reçoit le run ``CANCELLED`` (ou voit son flux
        finir), et non ``CancelledError``.
        Un run qu'un autre process finit entre la lecture et l'écriture de
        l'arrêt est déjà fini : rien n'est écrit après sa fin.
        Si l'appelant est lui-même annulé pendant l'arrêt — un délai qui tombe,
        un client REST qui se déconnecte —, l'arrêt va quand même au bout
        (``run.cancelled`` est écrit), puis l'annulation remonte :
        ``CancelledError``, ou ``TimeoutError`` sous ``asyncio.timeout``.
        L'appelant ne reçoit pas le booléen ; le journal dit ce qu'il en est.
        """
        actor = await self._acting(user)
        tenant_id = tenant_id or actor.tenant
        self._require_on_run(actor, "cancel", await self.state(run_id, session_id=session_id, tenant_id=tenant_id))
        stopping = asyncio.create_task(self._cancel(run_id, session_id=session_id, tenant_id=tenant_id, by=actor.user, via=actor.via))
        try:
            return await asyncio.shield(stopping)
        except asyncio.CancelledError:
            # L'arrêt demandé va au bout, puis l'annulation de l'appelant remonte.
            await asyncio.wait({stopping})
            if not stopping.cancelled() and (error := stopping.exception()) is not None:
                logger.warning("Run %s : l'arrêt a échoué, son appelant étant parti — %s", run_id, error)
            raise

    async def _cancel(
        self,
        run_id: RunId,
        *,
        session_id: SessionId | None,
        tenant_id: TenantId | None,
        by: str | None,
        via: str | None = None,
    ) -> bool:
        """L'arrêt lui-même : interrompre le pilote d'ici, puis écrire la clôture."""
        key = (tenant_id or DEFAULT_TENANT, session_id or SessionId(run_id), run_id)
        async with self._holding(key, takeover=True):
            task = self._driving.get(key)
            if task is not None and not task.done():
                task.cancel()
                await asyncio.wait({task})
                if not task.cancelled():
                    task.result()
            state = await self.state(run_id, session_id=session_id, tenant_id=tenant_id)
            if state.finished:
                return False
            # ``state.session_id`` vaut le run_id pour un run anonyme : l'écrivain
            # partagé de l'instance vaut donc dans les deux cas.
            writer = await self._writers.open(self._store, state.context.tenant_id, state.session_id)
            # Les sous-runs encore ouverts partent avec lui, dans la même écriture :
            # plus rien ne les reprendrait, et ils figeraient le snapshot de la session.
            tree = await self.events(run_id, session_id=session_id, tenant_id=tenant_id)
            try:
                await writer.append([*subruns_cancellation(tree, state), *cancellation(state, by=by, via=via)])
            except RunMoved:
                return False
            return True

    @audited
    async def approve(
        self,
        run_id: RunId,
        *,
        call_id: str | None = None,
        reason: str = "",
        arguments: dict[str, JsonValue] | None = None,
        session_id: SessionId | None = None,
        tenant_id: TenantId | None = None,
        user: str | Actor,
    ) -> tuple[str, ...]:
        """Autorise un appel que le run attend, et remet son pilotage en file (point 17).

        ``user`` : l'approbateur. Il ne tranche que les demandes que ses rôles
        lui permettent (§ 4.4) — approbateurs figés, ``self_approve`` s'il a
        lancé le run, ``amend`` s'il corrige les arguments — et il signe la
        décision (``by``, ``via``, ``roles``, ``self_approved``). Une demande
        désignée qu'il ne peut pas trancher, ou aucune parmi celles qui
        attendent : ``AccessDenied``, et rien n'est écrit.

        Sans ``call_id``, toutes les demandes en attente sont accordées —
        le cas courant, un seul appel à valider. ``arguments`` corrige ceux de
        l'appel, et ne vaut que pour un ``call_id`` désigné : sans lui, la demande
        est refusée (``ValueError``) plutôt que la correction perdue.

        Rend les appels accordés ; vide si le run n'attendait rien — un run fini
        n'attend plus rien, même annulé en pause. Une demande dont l'échéance
        est passée ne s'accorde plus : ``ApprovalStale`` si c'était la seule
        visée, et rien n'est écrit (la reprise du run applique
        ``approval.on_expiry``) ; sans ``call_id``, les demandes périmées sont
        laissées de côté.

        Une fois la décision écrite au journal, une file qui refuse la reprise
        ne fait pas échouer l'appel — la décision, elle, a eu lieu : la panne
        est journalisée (ERROR), le run reste en attente de reprise, et
        ``recover()`` ou ``resume()`` le reprend.
        """
        if arguments is not None and call_id is None:
            raise ValueError("arguments corrige un appel désigné : indiquer call_id.")
        return await self._decided(
            run_id,
            call_id,
            session_id=session_id,
            tenant_id=tenant_id,
            actor=await self._acting(user),
            action="approve",
            amend=arguments is not None,
            payload=lambda asked, signed: ApprovalGranted(
                call_id=asked.call_id,
                tool_name=asked.tool_name,
                by=signed.by,
                reason=reason,
                arguments=arguments,
                via=signed.via,
                roles=signed.roles,
                self_approved=signed.self_approved,
            ),
        )

    @audited
    async def reject(
        self,
        run_id: RunId,
        *,
        call_id: str | None = None,
        reason: str = "",
        session_id: SessionId | None = None,
        tenant_id: TenantId | None = None,
        user: str | Actor,
    ) -> tuple[str, ...]:
        """Refuse un appel que le run attend (point 17) : le motif revient au modèle.

        Le run n'échoue pas : l'appel rend une erreur, et l'orchestrateur fait
        ce qu'il peut de ce refus. Comme pour ``approve``, une panne de la file
        après l'écriture du refus est journalisée et ne fait pas échouer l'appel,
        et une demande périmée ne se tranche plus (``ApprovalStale``). Refuser,
        c'est aussi trancher : ``user`` demande les mêmes droits qu'un accord.
        """
        return await self._decided(
            run_id,
            call_id,
            session_id=session_id,
            tenant_id=tenant_id,
            actor=await self._acting(user),
            action="reject",
            payload=lambda asked, signed: ApprovalRejected(
                call_id=asked.call_id,
                tool_name=asked.tool_name,
                by=signed.by,
                reason=reason,
                via=signed.via,
                roles=signed.roles,
                self_approved=signed.self_approved,
            ),
        )

    async def _decided(
        self,
        run_id: RunId,
        call_id: str | None,
        *,
        session_id: SessionId | None,
        tenant_id: TenantId | None,
        payload: Callable[[PendingApproval, _Signed], ApprovalGranted | ApprovalRejected],
        actor: Actor,
        action: Literal["approve", "reject"],
        amend: bool = False,
    ) -> tuple[str, ...]:
        """Écrit une décision d'approbation, puis remet la racine en file.

        La demande est cherchée dans tout l'arbre du run : on tranche là où on
        a lu, et c'est toujours la racine qui repart — c'est elle qui rejouera
        l'appel menant au sous-run qui attend.

        Seules les demandes que l'acteur peut trancher le sont, chacune signée
        des rôles qui le lui permettent (§ 4.4) ; le contrôle passe avant
        l'échéance, pour ne rien dire d'une demande à qui ne peut pas la voir.
        """
        tenant = tenant_id or actor.tenant
        events = await self._store.read(tenant, session_id or SessionId(run_id))
        tree = RunTree(run_id).select(events)
        if not tree:
            raise UnknownRun(run_id)
        root = fold([e for e in tree if e.run_id == run_id], run_id)
        if root.finished and not _awaited(root, tree):
            return ()
        decided: list[tuple[RunState, PendingApproval]] = []
        for owner in _awaiting_runs(tree):
            decided += [(owner, a) for a in owner.awaiting if call_id is None or a.call_id == call_id]
        if call_id is not None and not decided:
            raise UnknownApproval(run_id, call_id)
        decided, signatures, skipped = _decidable(actor, decided, tree, tenant, amend=amend)
        for asked, error in skipped:
            # Une décision sur tout le run n'en prend que ce que l'acteur peut trancher :
            # celles qu'il ne peut pas sont des refus, même si l'appel réussit.
            audit.refused(error, action=action, tenant=tenant, run_id=run_id, call_id=asked.call_id)
        # Une demande périmée ne se tranche plus, même si personne n'est encore
        # venu écrire son expiration : seules les autres reçoivent la décision.
        now = datetime.now(UTC)
        expired = [asked for _, asked in decided if asked.stale(now)]
        decided = [(owner, asked) for owner, asked in decided if not asked.stale(now)]
        if expired and not decided:
            raise ApprovalStale(root.root_run_id, root.session_id, expired)
        if expired:
            logger.warning(
                "Run %s : demande(s) périmée(s) laissée(s) de côté : %s",
                root.root_run_id,
                ", ".join(asked.call_id for asked in expired),
            )
        if not decided:
            return ()
        writer = await self._writers.open(self._store, tenant, root.session_id)
        targets = {(owner.run_id, asked.call_id) for owner, asked in decided}

        def undecided(landed: Sequence[Event]) -> None:
            # Une autre décision (ou l'expiration) est passée depuis notre lecture :
            # double clic, deux accès, deux approbateurs. Écrire la nôtre ferait deux
            # décisions pour un appel, et la projection rendrait la session illisible.
            for event in landed:
                payload = event.payload
                if isinstance(payload, ApprovalGranted | ApprovalRejected | ApprovalExpired) and (event.run_id, payload.call_id) in targets:
                    raise _AlreadyDecided

        drafts: list[EventDraft] = []
        for owner, asked in decided:
            span, parent = _where(tree, owner.run_id, asked.call_id)
            drafts.append(
                run_scope(owner).draft(
                    payload(asked, signatures[owner.run_id, asked.call_id]),
                    span_id=span,
                    parent_span_id=parent,
                )
            )
        try:
            await writer.append(drafts, guard=undecided, since=events[-1].seq if events else 0)
        except RunMoved, _AlreadyDecided:
            # Clos ailleurs entre la lecture et la décision, ou tranché par un autre
            # accès entre-temps : il n'attend plus rien de nous.
            return ()
        try:
            await self._queue.submit(
                Job(
                    kind="resume",
                    tenant_id=tenant,
                    session_id=root.session_id,
                    run_id=root.root_run_id,
                ),
                key=f"run:{root.root_run_id}",
            )
        except Exception:
            # La décision est au journal : la refaire ne l'écrirait pas (le run
            # n'attend plus rien) et ne remettrait rien en file. L'appelant
            # doit donc savoir qu'elle a eu lieu ; l'opérateur, que la reprise
            # reste à faire.
            logger.error(
                "Run %s : décision écrite au journal, mais sa reprise n'a pas pu être mise en file — recover() ou resume() le reprend",
                root.root_run_id,
                exc_info=True,
            )
        return tuple(asked.call_id for _, asked in decided)

    @audited
    async def answer(
        self,
        run_id: RunId,
        *,
        answers: Sequence[Sequence[str]] | None = None,
        text: str | None = None,
        call_id: str | None = None,
        session_id: SessionId | None = None,
        tenant_id: TenantId | None = None,
        user: str | Actor,
    ) -> str:
        """Répond à une question que le run attend (wait_answer), et remet son pilotage en file.

        ``user`` : ``answer`` sur l'agent du run qui a posé la question (un
        sous-agent, s'il y en a un), chez son client ; il signe la réponse.
        ``AccessDenied`` sinon, et rien n'est écrit.

        ``answers`` : une liste de réponses par question, dans leur ordre (le
        libellé d'un choix, ou un texte libre) ; ``text`` : un message libre
        qui répond à l'ensemble. Sans ``call_id``, la seule question en attente
        de l'arbre du run ; s'il y en a plusieurs, ``call_id`` est exigé.

        Rend l'appel auquel la réponse est donnée. ``UnknownQuestion`` si rien
        n'attend, ``InvalidAnswer`` si la réponse ne convient pas,
        ``QuestionStale`` si la question a expiré : rien n'est écrit.
        Une réponse n'est pas une approbation : elle ne tranche aucune demande
        d'approbation du même run.
        """
        actor = await self._acting(user)
        tenant_id = tenant_id or actor.tenant
        reply = QuestionReply(
            answers=None if answers is None else tuple(tuple(a) for a in answers),
            text=text,
            by=actor.user,
            via=actor.via,
        )
        root = await self._write_answer(run_id, call_id, reply, session_id=session_id, tenant_id=tenant_id, actor=actor)
        answered = root[1]
        try:
            await self._queue.submit(
                Job(
                    kind="resume",
                    tenant_id=root[0].context.tenant_id,
                    session_id=root[0].session_id,
                    run_id=root[0].root_run_id,
                ),
                key=f"run:{root[0].root_run_id}",
            )
        except Exception:
            logger.error(
                "Run %s : réponse écrite au journal, mais sa reprise n'a pas pu être mise en file — recover() ou resume() le reprend",
                root[0].root_run_id,
                exc_info=True,
            )
        return answered

    async def _write_answer(
        self,
        run_id: RunId,
        call_id: str | None,
        reply: QuestionReply,
        *,
        session_id: SessionId | None,
        tenant_id: TenantId | None,
        actor: Actor | None = None,
    ) -> tuple[RunState, str]:
        """Écrit la réponse à une question de l'arbre du run ; rend la racine et l'appel.

        Sans acteur, les droits ont été vérifiés avant (``_may_answer``), ou ne
        le sont pas (``UNCHECKED``). Avec, il faut ``answer`` sur l'agent du run
        qui l'a posée,
        vérifié avant de juger la réponse : on ne dit pas à qui ne peut pas
        répondre ce que la réponse aurait dû être.
        """
        tenant = tenant_id or DEFAULT_TENANT
        events = await self._store.read(tenant, session_id or SessionId(run_id))
        tree = RunTree(run_id).select(events)
        if not tree:
            raise UnknownRun(run_id)
        root = fold([e for e in tree if e.run_id == run_id], run_id)
        open_questions = [(owner, question) for owner in _run_states(tree) for question in owner.asking if call_id is None or question.call_id == call_id]
        if root.finished or not open_questions:
            raise UnknownQuestion(run_id, call_id)
        if len(open_questions) > 1:
            calls = ", ".join(question.call_id for _, question in open_questions)
            raise InvalidAnswer(f"plusieurs questions attendent ({calls}) : indiquer call_id")
        owner, question = open_questions[0]
        if actor is not None:
            self._require_on_run(actor, "answer", owner)
        if question.stale(datetime.now(UTC)):
            raise QuestionStale(f"Run {root.root_run_id} : la question {question.call_id} a expiré ; la reprise du run la clôt")
        problem = reply_problem(question, reply)
        if problem is not None:
            raise InvalidAnswer(f"Réponse refusée : {problem}")
        writer = await self._writers.open(self._store, tenant, root.session_id)
        span, parent = _where(tree, owner.run_id, question.call_id)
        seen = events[-1].seq if events else 0
        target = (owner.run_id, question.call_id)

        def still_open(landed: Sequence[Event]) -> None:
            # Une autre réponse, une expiration ou une clôture est passée depuis notre
            # lecture : écrire la nôtre ferait deux réponses (journal illisible).
            for event in landed:
                payload = event.payload
                if (isinstance(payload, QuestionAnswered | QuestionExpired) and (event.run_id, payload.call_id) == target) or (
                    event.run_id == owner.run_id and event.category == "run" and event.type in ("run.cancelled", "run.failed", "run.completed")
                ):
                    raise UnknownQuestion(run_id, question.call_id)

        call = owner.pending(question.call_id)
        draft = run_scope(owner).draft(
            QuestionAnswered(
                call_id=question.call_id,
                tool_name=call.name if call is not None else "ask",
                answers=reply.answers,
                text=reply.text,
                by=reply.by,
                via=reply.via,
            ),
            span_id=span,
            parent_span_id=parent,
        )
        try:
            await writer.append([draft], guard=still_open, since=seen)
        except RunMoved:
            raise UnknownQuestion(run_id, call_id) from None
        return root, question.call_id

    @audited
    async def submit(
        self,
        agent: str,
        message: str | Message,
        *,
        attachments: Sequence[Attachment] = (),
        session_id: SessionId | None = None,
        context: CallerContext | None = None,
        run_id: RunId | None = None,
        judges: JudgesMode = "auto",
        tenant: TenantId | None = None,
        trigger: str | None = None,
        state: Mapping[str, JsonValue] | None = None,
        user: str | Actor,
    ) -> RunId:
        """Ouvre un run et met son pilotage en file ; rend son identifiant (fonction H5).

        Le run est **inscrit au journal avant le retour** : l'identifiant rendu
        désigne un run qui existe, qu'on peut suivre (``follow``), interroger
        (``state``) ou arrêter (``cancel``) aussitôt. Son résultat se relit
        ensuite avec ``result(run_id)``, ou s'attend avec ``drain()``.

        Une pièce jointe refusée lève ``AttachmentError`` avant l'ouverture ;
        un ``state`` refusé, ``StateRefused`` ; un utilisateur sans les droits,
        ``AccessDenied`` (voir ``run``).
        """
        actor = await self._acting(user)
        caller, who = await self._admitted(agent, context, tenant, actor)
        if trigger is None:
            # Comme ``run`` : un message dans une session où une question de cet agent
            # attend y répond, et c'est le run qui l'a posée qui repart (wait_answer).
            # Une livraison de porte n'est pas une réponse de l'utilisateur.
            routed = await self._routed(agent, who.id, session_id, message, attachments, state, run_id, actor=actor)
            if routed is not None:
                self._may_answer(actor, routed)
                return await self._answered_later(routed, message, caller)
            # Une porte cherche ses identifiants de livraison elle-même (``_elsewhere``).
            await self._unclaimed(run_id, session_id, who.id)
        ctx = self.context(agent, who.id)
        if self._compaction is not None and session_id is not None:
            # Le state se contrôle avant : un run refusé ne compacte pas la session.
            await check_state(ctx, state, tenant_id=who.id, session_id=session_id, run_id=run_id)
            # Identifiant choisi dès maintenant : le résumé de l'ouverture le porte
            # en ``triggered_by``, et c'est par lui qu'on le rattache au run.
            run_id = run_id or new_run_id()
            await self._compaction.before_run(who.id, session_id, run_id=run_id)
        opened = await begin_run(
            ctx,
            message,
            attachments=attachments,
            session_id=session_id,
            context=caller,
            run_id=run_id,
            judges=self._judged(judges),
            trigger=trigger,
            writer=await self._writer(who.id, session_id),
            state=state,
        )
        await self._queue.submit(
            Job(
                kind="run",
                tenant_id=who.id,
                session_id=opened.session_id,
                run_id=opened.run_id,
            ),
            key=f"run:{opened.run_id}",
        )
        return opened.run_id

    # --- Déclencheurs (fonction H6, jalon J5.4c) ---------------------------------------------

    @property
    def triggers(self) -> tuple[TriggerSpec, ...]:
        """Portes d'entrée déclarées par la configuration."""
        return self.config.triggers

    def trigger_spec(self, name: str) -> TriggerSpec:
        """Un déclencheur par son nom ; lève ``UnknownTrigger``."""
        for spec in self.config.triggers:
            if spec.name == name:
                return spec
        raise UnknownTrigger(name, [spec.name for spec in self.config.triggers])

    @audited
    async def trigger(
        self,
        name: str,
        payload: JsonValue = None,
        *,
        delivery_id: str | None = None,
        tenant_id: TenantId | None = None,
        user: str | Actor,
    ) -> Triggered:
        """Ouvre le run d'un déclencheur, depuis la charge reçue (fonction H6).

        ``user`` : l'utilisateur de la clé qui livre ; il faut ``run`` sur
        l'agent du déclencheur, vérifié avant de chercher une livraison déjà
        reçue. Il devient le lanceur du run.

        Le message est rendu depuis ``{{ payload.… }}``, plus ``{{ trigger }}``
        et ``{{ delivery }}``. Une variable absente donne une chaîne vide : une
        charge incomplète fait un message plus pauvre, pas une livraison
        perdue.

        ``delivery_id`` devient le ``run_id`` : une **seconde livraison de la
        même chose retrouve son run** au lieu d'en ouvrir un autre
        (``repeated``). C'est ce qui rend une porte tenable — les plateformes
        réessaient, et une relance ne doit partir qu'une fois. Un identifiant
        déjà pris dans une autre session du client (charge différente pour un
        gabarit ``session``) est refusé (``DeliveryRefused``) : un identifiant
        de livraison, un run.

        Le run est lancé en arrière-plan : celui qui livre attend un accusé,
        pas une réponse de modèle.
        """
        spec = self.trigger_spec(name)
        actor = await self._acting(user)
        tenant = tenant_id or actor.tenant
        require(actor, "run", agent=self._agents.get(spec.agent), tenant=tenant)
        values: dict[str, JsonValue] = {
            "payload": payload,
            "trigger": name,
            "delivery": delivery_id or "",
        }
        run_id = RunId(_usable("Identifiant de livraison", delivery_id)) if delivery_id else None
        session_id = None
        if spec.session is not None:
            rendered = Template.parse(spec.session).render(values)
            session_id = SessionId(_usable(f"Session du déclencheur {name!r}", rendered))
        if run_id is not None:
            if session_id is not None:
                await self._elsewhere(name, run_id, session_id, tenant)
            seen = await self._already(name, run_id, session_id, tenant)
            if seen is not None:
                return seen
        message = Template.parse(spec.message).render(values)
        try:
            opened = await self.submit(
                spec.agent,
                message,
                session_id=session_id,
                context=CallerContext(tenant_id=tenant, metadata={"trigger": name}),
                run_id=run_id,
                tenant=tenant,
                trigger=name,
                user=actor,
            )
        except RunExists:
            # Une livraison simultanée du même identifiant a ouvert le run
            # entre le test ci-dessus et l'écriture : la nôtre n'a rien écrit,
            # elle se comporte comme une livraison rejouée.
            seen = None if run_id is None else await self._already(name, run_id, session_id, tenant)
            if seen is None:
                raise
            return seen
        state = await self.state(opened, session_id=session_id, tenant_id=tenant)
        return Triggered(trigger=name, run_id=opened, session_id=state.session_id, status=state.status)

    async def _elsewhere(self, name: str, run_id: RunId, session_id: SessionId, tenant: TenantId) -> None:
        """Refuse un identifiant de livraison déjà pris dans une autre session du client.

        Quand la session se rend depuis la charge, la même livraison avec une
        autre charge (corrigée, ou un identifiant recyclé par l'émetteur)
        tomberait dans une autre session et y ouvrirait un second run du même
        nom : l'action partirait deux fois. À l'essai de la fonction H6 du 20/10, ``crm-0001``
        renvoyé avec un autre numéro de devis avait ouvert un second run
        ``crm-0001``. Le journal est cherché pour tout le client : indexé en
        SQLite et en Postgres, relu en entier en JSONL — seulement pour une
        porte qui déclare à la fois ``session`` et ``delivery_header``.
        """
        started = await self._store.query(EventQuery(tenant_id=tenant, run_id=run_id, types=("run.started",)))
        other = next((e for e in started if e.session_id != session_id), None)
        if other is None:
            return
        opened_by = other.payload.trigger if isinstance(other.payload, RunStarted) else None
        where = f"du déclencheur {opened_by!r}" if opened_by else "qui n'en vient pas"
        raise DeliveryRefused(
            f"Identifiant de livraison {run_id!r} déjà utilisé par un run {where} "
            f"(session {other.session_id}) : une même livraison doit donner la même "
            f"session, et celle-ci donnerait {session_id}"
        )

    async def _already(self, name: str, run_id: RunId, session_id: SessionId | None, tenant: TenantId) -> Triggered | None:
        """Le run de cette livraison s'il existe déjà, sinon rien."""
        events = await self.events(run_id, session_id=session_id, tenant_id=tenant, subruns=False)
        if not events:
            return None
        state = fold(events, run_id)
        started = next(
            (e.payload for e in events if e.run_id == run_id and isinstance(e.payload, RunStarted)),
            None,
        )
        opened_by = None if started is None else started.trigger
        if opened_by != name:
            # Le run d'une livraison porte son identifiant : celui-ci appartient
            # à un autre run (autre porte, ou run ordinaire), pas à cette livraison.
            raise DeliveryRefused(
                f"Identifiant de livraison {run_id!r} déjà pris par un run " + (f"du déclencheur {opened_by!r}" if opened_by else "qui n'en vient pas")
            )
        return Triggered(
            trigger=name,
            run_id=run_id,
            session_id=state.session_id,
            status=state.status,
            repeated=True,
        )

    async def recover(self, *, session_id: SessionId | None = None, tenant_id: TenantId | None = None) -> tuple[RunId, ...]:
        """Remet en file les runs racine laissés en plan, et rend leurs identifiants (fonction H3).

        À appeler soi-même : une instance ne redémarre pas les runs d'un autre
        process à l'insu de son appelant. Un run déjà piloté par cette instance
        est sauté, sans erreur et sans figurer dans le résultat. Celui qu'un
        worker vivant d'un autre process pilote sera refusé par sa concession,
        donc le remettre en file est sans risque. Un run dont l'agent n'est
        plus déclaré est ignoré, avec un avertissement.

        Sans ``session_id``, toutes les sessions du locataire sont balayées —
        c'est la reprise au démarrage d'un process. Avec, une seule l'est.

        Tout ce qui est trouvé est remis en file d'un coup : avec la file en
        mémoire, ``storage.queue.max_running`` (16 par défaut) borne ce qui
        tourne de front, les autres attendent leur tour ; avec RabbitMQ, c'est
        ``loom worker --jobs``.

        Au balayage, une session dont le journal est illisible est sautée, avec
        un avertissement qui nomme le client et la session : les runs des
        autres sont remis en file, et le résultat ne dit rien de celle-là. Le
        journal n'est pas réparé. Une session désignée par ``session_id`` qui
        ne se lit pas, elle, lève l'erreur : c'est la réponse à la question.
        """
        tenant = tenant_id or DEFAULT_TENANT
        known = set(self.names)
        found: list[RunId] = []
        sessions = [session_id] if session_id is not None else [record.session_id for record in await self.store.sessions(tenant)]
        for session in sessions:
            try:
                events = await self._store.read(tenant, session)
                unfinished = unfinished_roots(events)
            except _UNREADABLE as error:
                if session_id is not None:
                    raise
                _unreadable("Reprise", tenant, session, error)
                continue
            for state in unfinished:
                if (tenant, state.session_id, state.run_id) in self._held:
                    logger.info("Reprise : run %s déjà piloté ici, ignoré", state.run_id)
                    continue
                if state.agent not in known:
                    logger.warning(
                        "Reprise : run %s ignoré, agent %r absent de la configuration",
                        state.run_id,
                        state.agent,
                    )
                    continue
                await self._queue.submit(
                    Job(
                        kind="run",
                        tenant_id=tenant,
                        session_id=state.session_id,
                        run_id=state.run_id,
                    ),
                    key=f"run:{state.run_id}",
                )
                found.append(state.run_id)
        return tuple(found)

    async def _piloted_job(self, job: Job) -> None:
        """Pilote un run mis en file : soumission (fonction H5) ou reprise (fonction H3)."""
        assert job.run_id is not None, "un travail `run` désigne toujours un run"
        try:
            state = await self.state(job.run_id, session_id=job.session_id, tenant_id=job.tenant_id)
        except UnknownRun:
            logger.warning("Travail `run` : run %s introuvable", job.run_id)
            return
        if state.finished:
            return
        ctx = self.context(state.agent, state.context.tenant_id)
        writer = await self._writer(state.context.tenant_id, state.session_id)
        try:
            final = await self._piloted(ctx, state, writer)
        except ClaimConflict as conflict:
            # Un autre pilote le tient : c'est le but de la concession.
            logger.info("%s", conflict)
            await self._after_the_lease(job, conflict)
            return
        # Un run de fond a droit au même traitement qu'un run appelé en direct :
        # snapshot d'historique, compaction en file, réveil d'une approbation.
        await self._result(final)

    async def _after_the_lease(self, job: Job, conflict: ClaimConflict) -> None:
        """Repose le travail pour la fin du bail de l'autre pilote (fonction H6).

        Le pilote qui tient le run est toujours un autre worker : chaque
        instance a le sien, et ``_claim`` ne refuse que la concession vivante
        d'un autre — deux pilotages d'une même instance font la queue
        (``_holding``) sans se heurter. C'est vrai avec un courtier comme avec
        la file en mémoire (``docs/analyse-memory.md``).

        Le plus souvent, cet autre est mort. Un worker tué n'acquitte pas son
        travail, et le courtier le redélivre **tout de suite** ; avec la file en
        mémoire, c'est une décision prise après le redémarrage (``approve``,
        ``reject``, ``answer``), une expiration ou ``recover()`` qui le remet en
        file. Dans les deux cas, le bail du mort court encore et personne ne le
        renouvellera : le second pilote arrive trop tôt, et s'il en restait là
        le run resterait en plan. On repose le travail pour l'après-bail, et
        c'est ainsi qu'un run passe d'un worker à l'autre sans qu'on s'en
        occupe.

        Si le bail appartient à un pilote bien vivant (un autre process sur le
        même journal), la même chose se répète au rythme des renouvellements :
        c'est une surveillance, et elle s'arrête d'elle-même quand le run se
        termine (``_piloted_job`` laisse un run fini). Bornée quand même — au
        bout de ``MAX_CLAIM_WAITS`` attentes, on laisse le run au journal.

        Le travail est reposé sous sa propre clé, depuis sa propre tâche : la
        file en mémoire ne le prend pas pour un doublon de lui-même
        (``AsyncioTaskQueue.submit``).
        """
        waited = job.params.get("claim_waits")
        waits = int(waited) + 1 if isinstance(waited, int) else 1
        if waits > MAX_CLAIM_WAITS:
            logger.warning(
                "Run %s : bail tenu par %s après %d attentes, travail abandonné — le run reste au journal, une reprise le retrouvera",
                job.run_id,
                conflict.worker_id,
                MAX_CLAIM_WAITS,
            )
            return
        left = (conflict.lease_until - datetime.now(UTC)).total_seconds()
        await self._queue.submit(
            replace(job, params={**job.params, "claim_waits": waits}),
            key=f"run:{job.run_id}",
            delay=max(left, 0.0) + CLAIM_MARGIN,
        )

    async def _result(self, state: RunState, actor: Actor | None = None) -> RunResult:
        """Résultat d'un run qui vient de s'arrêter, avec son rapport et ses verdicts.

        ``actor`` : l'appelant, pour qui ``decidable`` dit ce qu'il peut
        trancher et ``answerable`` à quoi il peut répondre ; sans lui (run de
        fond, évaluation), ils restent vides.
        """
        events = await self._store.read(state.context.tenant_id, state.session_id)
        await self._snapshot(state, events)
        await self._schedule(state, events)
        await self._expiring(state, events)
        result = RunResult.of(state, events)
        await self._counted(state, result)
        if actor is not None:
            result = self._for_caller(result, actor, events, state.context.tenant_id)
        return result

    def _for_caller(self, result: RunResult, actor: Actor, events: Sequence[Event], tenant: TenantId) -> RunResult:
        """Le résultat, avec ce que l'appelant peut trancher (``decidable``) et à quoi il peut répondre (``answerable``)."""
        if not result.pending_approvals and not result.pending_questions:
            return result
        return result.model_copy(
            update={
                "decidable": _decidable_by(actor, result.pending_approvals, events, tenant),
                "answerable": _answerable_by(actor, result.pending_questions, events, self._agents),
            }
        )

    async def _counted(self, state: RunState, result: RunResult) -> None:
        """Porte au compteur du client ce que ce run a coûté, sous-runs compris.

        Seulement pour un run racine : la consommation d'un sous-agent est déjà
        dans le total de son parent. Le compteur pose une valeur par run, donc
        repasser ici pour le même run — une reprise, par exemple — ne double
        rien. Un compteur qui refuse n'a pas à faire échouer un run terminé.
        """
        if state.parent_run_id is not None:
            return
        if result.report is None:
            return
        total = result.report.total
        try:
            tenant = self._tenants.get(state.context.tenant_id)
        except UnknownTenant:
            # Un client retiré de la config depuis le lancement du run.
            return
        try:
            await self._usage.record(tenant, state.run_id, Spent(total.usage, total.cost, total.calls))
        except Exception:
            logger.warning("Consommation du run %s non enregistrée", state.run_id, exc_info=True)

    async def compact(self, session_id: SessionId, *, tenant_id: TenantId | None = None) -> SessionCompacted | None:
        """Résume maintenant les échanges anciens d'une session (point 23).

        Ne tient pas compte du seuil ``over_tokens`` : c'est la compaction à
        la demande. Rend ``None`` si la session n'a rien de neuf à résumer, ou
        si la configuration ne déclare pas de compaction.
        """
        if self._compaction is None:
            return None
        return await self._compaction.compact(tenant_id or DEFAULT_TENANT, session_id, limit=0)

    async def drain(self) -> None:
        """Attend les tâches de fond en cours : runs soumis, résumés."""
        await self._queue.drain()

    # --- Worker (jalon J5.3b) --------------------------------------------------------

    async def work(self, *, jobs: int = 1) -> None:
        """Consomme la file jusqu'à l'arrêt : ce que fait ``loom worker`` (fonction H6).

        Ne rend la main qu'une fois ``stop_work`` demandé **et** les tâches en
        cours menées au bout. Une file qui exécute chez elle n'a rien à
        consommer : la demande est alors refusée en nommant ce qu'il faut
        déclarer.
        """
        queue = self._served()
        logger.info("Worker en écoute, %d tâche(s) de front", jobs)
        await queue.serve(jobs=jobs)

    async def stop_work(self) -> None:
        """Demande au worker de s'arrêter : plus de tâche prise, celles en cours finissent."""
        await self._served().stop()

    def _served(self) -> ServedQueue:
        queue = self._queue
        if not isinstance(queue, ServedQueue):
            raise ConfigError(
                "Un worker demande une file servie par un courtier "
                f"('storage.queue.backend: rabbitmq'), pas {self._config.storage.queue.backend!r} "
                "— qui exécute déjà ses tâches dans le process qui les met en file"
            )
        return queue

    async def _compacted(self, job: Job) -> None:
        """Tâche de compaction, sortie de la file."""
        if self._compaction is not None:
            await self._compaction.compact(job.tenant_id, job.session_id, triggered_by=job.run_id)

    async def _schedule(self, state: RunState, events: Sequence[Event]) -> None:
        """Met un résumé en file si la session a dépassé son seuil (point 23).

        Avec ``blocking``, rien : le résumé se fera à l'ouverture du run suivant.
        """
        if self._compaction is None or self._compaction.plan.blocking or not state.finished:
            return
        if state.parent_run_id is not None or state.kind != "normal":
            return
        up_to_seq = self._compaction.pending(events)
        if up_to_seq is None:
            return
        try:
            await self._queue.submit(
                Job(
                    kind="compaction",
                    tenant_id=state.context.tenant_id,
                    session_id=state.session_id,
                    run_id=state.run_id,
                ),
                key=self._compaction.key(state.session_id, up_to_seq),
            )
        except Exception:
            # Le run est écrit : un résumé qui ne part pas n'a pas à le faire échouer.
            logger.error(
                "Session %s : résumé non mis en file après le run %s — il sera retenté à la fin d'un prochain run, ou par compact()",
                state.session_id,
                state.run_id,
                exc_info=True,
            )

    async def _expiring(self, state: RunState, events: Sequence[Event]) -> None:
        """Ramène un run en attente à l'échéance de sa première demande (point 17).

        Le travail ne décide rien : c'est ``expire_at``, au journal, qui fait
        expirer une demande, et ``drive`` le lit en reprenant. Le travail ne
        fait qu'y revenir au bon moment, pour que personne n'ait à repasser.
        Différé, il ne retient ni ``drain()`` ni la fermeture : s'il est
        abandonné, la demande n'en est pas moins périmée.

        Les échéances sont cherchées dans tout l'arbre : quand c'est un
        sous-agent qui attend, la racine n'a pas de demande à elle, et
        personne ne serait venu la réveiller.
        """
        tree = RunTree(state.run_id).select(events)
        deadlines = [a.expire_at for a in _awaited(state, tree) if a.expire_at is not None]
        deadlines += [q.expire_at for q in _asked(state, tree) if q.expire_at is not None]
        if not deadlines:
            return
        try:
            await self._queue.submit(
                Job(
                    kind="expire_approval",
                    tenant_id=state.context.tenant_id,
                    session_id=state.session_id,
                    run_id=state.run_id,
                ),
                key=f"expire:{state.run_id}",
                delay=max((min(deadlines) - datetime.now(UTC)).total_seconds(), 0.0),
            )
        except Exception:
            # Le run est écrit, ``expire_at`` aussi : seul le réveil manque.
            logger.error(
                "Run %s : réveil d'échéance non mis en file — la demande expirera à la prochaine reprise (recover(), resume())",
                state.run_id,
                exc_info=True,
            )

    async def _snapshot(self, state: RunState, events: Sequence[Event]) -> None:
        """Matérialise l'historique de la session, si le gain le justifie (conception §11.2).

        Le snapshot n'est qu'une vue : s'il ne peut pas être écrit, le run
        reste juste et la session se relit entièrement.
        """
        if state.parent_run_id is not None or not state.finished:
            return
        if state.session_id == SessionId(state.run_id):
            # Run sans session nommée : personne ne relira ce journal.
            return
        try:
            writer = await self._writers.open(self._store, state.context.tenant_id, state.session_id)
            await write_snapshot(writer, events, state, every=self._config.sessions.snapshot_every)
        except Exception:
            logger.warning("Session %s : snapshot d'historique non écrit", state.session_id, exc_info=True)

    async def _writer(self, tenant_id: TenantId, session_id: SessionId | None) -> SessionWriter | None:
        """Écrivain partagé d'une session nommée ; None pour un run anonyme."""
        if session_id is None:
            return None
        return await self._writers.open(self._store, tenant_id, session_id)

    async def _unclaimed(self, run_id: RunId | None, session_id: SessionId | None, tenant: TenantId) -> None:
        """Refuse un ``run_id`` choisi par l'appelant et déjà pris dans une autre session.

        ``begin_run`` ne regarde que la session du run. À l'essai de la fonction N2 du 23/10, un
        même ``run_id`` imposé en REST dans deux sessions a ouvert deux runs :
        leurs spans tombaient dans une même trace OTel (son identifiant vient
        du ``run_id`` et du client) et ``GET /v1/events?run_id=…`` les mêlait.
        Un identifiant choisi désigne donc un seul run du client ; la même
        session reste l'affaire de ``begin_run`` (une demande rejouée garde sa
        réponse). La recherche est indexée en SQLite et en Postgres, et relit
        les journaux du client en JSONL — seulement quand l'appelant choisit
        l'identifiant. Deux demandes simultanées peuvent encore passer toutes
        les deux : le journal n'a pas d'index unique par client.
        """
        if run_id is None:
            return
        session = session_id or SessionId(run_id)
        started = await self._store.query(EventQuery(tenant_id=tenant, run_id=run_id, types=("run.started",)))
        other = next((e for e in started if e.session_id != session), None)
        if other is not None:
            raise RunExists(run_id, session_id=other.session_id)

    async def _start(
        self,
        ctx: RunContext,
        message: str | Message,
        attachments: Sequence[Attachment],
        session_id: SessionId | None,
        context: CallerContext | None,
        run_id: RunId | None,
        judges: JudgesMode = "auto",
        state: Mapping[str, JsonValue] | None = None,
    ) -> RunState:
        """Ouvre un run : state contrôlé, session résumée d'abord si elle dépasse son seuil (compaction), puis la demande et le ``run.started`` écrits."""
        tenant = (context or CallerContext()).tenant_id
        if self._compaction is not None and session_id is not None:
            # Le state se contrôle avant : un run refusé ne compacte pas la session.
            await check_state(ctx, state, tenant_id=tenant, session_id=session_id, run_id=run_id)
            # Résumé bloquant s'il est demandé, puis filet de sécurité : une
            # session trop longue est résumée avant que le run ne commence (point 23).
            # L'identifiant est choisi dès maintenant : le résumé le porte en
            # ``triggered_by`` (sans lui, rien ne le rattachait au run).
            run_id = run_id or new_run_id()
            await self._compaction.before_run(tenant, session_id, run_id=run_id)
        writer = await self._writer(tenant, session_id)
        opened = await begin_run(
            ctx,
            message,
            attachments=attachments,
            session_id=session_id,
            context=context,
            run_id=run_id,
            judges=self._judged(judges),
            writer=writer,
            state=state,
        )
        return await self._piloted(ctx, opened, writer)


async def with_shared_security(config: LoomConfig, environ: Mapping[str, str] | None = None, *, grace: float = 5.0) -> LoomConfig:
    """La config avec la sécurité au nom de laquelle agir : en sécurité partagée, la part de la console si elle répond dans ``grace``, sinon le cache.

    Pour un client qui choisit son utilisateur avant d'ouvrir l'instance (CLI,
    ``loom-chat``). Sans cache valide, l'instance est ouverte le temps de se
    connecter à la console et d'attendre sa première part, comme ``loom
    serve`` (décision RU-4 du référentiel) ; la part reçue est gardée dans le
    cache pour les suivants. Avec un cache valide, la console est interrogée
    au plus ``grace`` secondes (décision D-E) : sa part du jour l'emporte, et le
    cache sert si elle ne répond pas. En sécurité locale, la config telle quelle.

    Args:
        config: La config chargée.
        environ: Environnement où lire la clé d'instance ; à défaut, celui du process.
        grace: Délai laissé à la fermeture du canal, en secondes.

    Returns:
        La config, sa sécurité complétée ; sans utilisateur si rien n'est arrivé, en profil ``dev``.

    Raises:
        ConfigError: Ni cache ni part dans le délai, en profil ``prod``.
    """
    if config.security.source != "console":
        return config
    shared = shared_security(config, environ)
    async with Loom(shared.config, environ=environ) as loom:
        try:
            started = await loom.start_console(grace=grace)
        except ConfigError as error:
            if shared.part is None:
                raise
            logger.warning("Sécurité partagée : console non interrogée, le cache reste en place — %s", error)
            return loom.config
        if started and shared.part is not None:
            await loom.wait_for_console_part(grace)
        return loom.config


def _caller_cancelled() -> bool:
    """Vrai si asyncio a demandé l'arrêt de la tâche en cours (``task.cancel()``, délai)."""
    task = asyncio.current_task()
    return task is not None and task.cancelling() > 0


def _closes(event: Event, run_id: RunId) -> bool:
    """Vrai sur la clôture du run suivi (celle d'un sous-run ne compte pas)."""
    return event.run_id == run_id and is_final(event)
