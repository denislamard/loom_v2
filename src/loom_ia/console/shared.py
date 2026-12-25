# SPDX-License-Identifier: Apache-2.0
"""La sécurité partagée : la part reçue de la console, ses contrôles, son application et son cache.

Avec ``security.source: console`` (analyse_referentiel_utilisateurs.md de
Heddlo), les rôles, les utilisateurs et les clés d'API ne sont plus déclarés
dans ``loom.yaml`` : la console les tient dans son référentiel et envoie à
chaque instance sa part (``security.sync``), par le canal, avec la clé
d'instance qui existe déjà.

- **Contrôles** : une part passe les contrôles d'une section ``security`` de
  ``loom.yaml`` (``LoomConfig.check``), sauf la borne d'un rôle à un agent que
  l'instance n'a pas. ``check_part`` les rejoue sans config de loom : la
  console l'appelle avant d'enregistrer une modification, avec les blocs
  ``access`` que chaque instance lui a envoyés.
- **Empreinte** : celle du JSON canonique de la part, sans ``version`` ; les
  deux côtés la calculent avec ``part_fingerprint``.
- **Cache** : la dernière part appliquée, scellée en AES-256-GCM avec une clé
  tirée de la clé d'instance (HKDF-SHA256), sans seconde clé. L'en-tête
  (contrat, instance, version) est authentifié sans être chiffré. Un cache
  illisible, d'une autre clé, d'un autre contrat ou d'une autre instance est
  traité comme absent, avec un avertissement.
"""

import base64
import json
import logging
import os
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Literal, cast

from pydantic import ValidationError

from loom_ia.agents.spec import AgentAccess
from loom_ia.config.models import (
    ApiKey,
    AuditConfig,
    LoomConfig,
    SecurityConfig,
    UserSpec,
    check_gateway,
    check_security_references,
)
from loom_ia.console.contract import (
    CONTRACT,
    SecurityAgent,
    SecurityPayload,
    SecurityRole,
    SecuritySyncKey,
    SecuritySyncPayload,
    SecurityUser,
)
from loom_ia.console.security import fingerprint
from loom_ia.core.model import TenantId, new_id

if TYPE_CHECKING:
    from loom_ia.adapters.crypto.aesgcm import AesGcmCipher

logger = logging.getLogger(__name__)

CACHE_FILE: Final = Path(".loom") / "security.json"
"""Le cache de la sécurité partagée, sous ``workpath``."""

FIRST_PART_TIMEOUT: Final = 10.0
"""Attente de la première part sans cache valide, en secondes (décision Q-4 du référentiel)."""

FRESH_PART_TIMEOUT: Final = 5.0
"""Attente de la part du jour, en secondes, quand le canal vient d'être lancé ou de se connecter.

La console envoie sa part à chaque connexion. Tant qu'elle n'est pas arrivée, un appel au nom d'un
utilisateur que la part appliquée ne connaît pas l'attend, au plus jusqu'à ce délai compté depuis le
lancement du canal ou la connexion ; ensuite, comme sans canal, il est refusé tout de suite.
"""

_HKDF_INFO: Final = b"loom security cache"
"""Contexte de la dérivation de la clé du cache, pour qu'elle ne serve à rien d'autre."""

type Received = Literal["same", "new", "older", "rewritten"]
"""Une part comparée à la précédente : identique, plus récente, de version plus basse, ou de même version au contenu différent."""


class PartRefused(ValueError):
    """Une part que loom n'applique pas : empreinte fausse, autre client, ou contrôle de la sécurité manqué."""


def age_said(seconds: float) -> str:
    """Une durée pour les logs : « moins d'une minute », « 12 min », « 3 h 05 », « 2 j 4 h ».

    Args:
        seconds: La durée, en secondes ; négative (horloge reculée), elle compte pour zéro.
    """
    minutes = int(max(seconds, 0.0) // 60)
    if minutes < 1:
        return "moins d'une minute"
    if minutes < 60:
        return f"{minutes} min"
    hours, minutes = divmod(minutes, 60)
    if hours < 24:
        return f"{hours} h {minutes:02d}"
    days, hours = divmod(hours, 24)
    return f"{days} j {hours} h"


def part_fingerprint(part: SecuritySyncPayload) -> str:
    """L'empreinte d'une part : celle de son JSON canonique, sans ``version`` ni ``fingerprint``.

    Args:
        part: La part.

    Returns:
        ``sha256:`` et le condensé.
    """
    return fingerprint(part.model_dump(mode="json", exclude={"version", "fingerprint"}))


def make_part(
    *,
    version: int,
    tenant: str,
    roles: Iterable[SecurityRole] = (),
    users: Iterable[SecurityUser] = (),
    api_keys: Iterable[SecuritySyncKey] = (),
) -> SecuritySyncPayload:
    """Une part, avec son empreinte : ce que la console envoie à une instance.

    Args:
        version: Version du référentiel.
        tenant: Client de l'instance.
        roles: Les rôles d'accès.
        users: Les utilisateurs rattachés à l'instance.
        api_keys: Leurs clés, avec leur empreinte.

    Returns:
        La part.
    """
    draft = SecuritySyncPayload(
        version=version, tenant=tenant, roles=tuple(roles), users=tuple(users), api_keys=tuple(api_keys), fingerprint="sha256:" + "0" * 64
    )
    return draft.model_copy(update={"fingerprint": part_fingerprint(draft)})


def security_config_of(document: SecurityPayload | SecuritySyncPayload) -> SecurityConfig:
    """La section ``security`` qu'un message déclare : ce que la console lit d'une instance, ou ce qu'une part pose.

    Les rôles, les utilisateurs (du client du message) et, pour une part, les
    clés avec leur empreinte, champ pour champ ; chacun passe les contrôles de
    son modèle. Le message ``security`` ne porte pas l'empreinte des clés : il
    n'en donne aucune. La section, sans ``audit`` ni ``source``, est posée sans
    repasser par les contrôles d'ensemble (``check_security_references``).

    Args:
        document: Le message ``security`` d'une instance, ou une part (``security.sync``).

    Returns:
        La section ``security``.

    Raises:
        PartRefused: Un rôle, un utilisateur ou une clé invalide.
    """
    try:
        roles = tuple(role.access_role() for role in document.roles)
        users = tuple(UserSpec.model_validate({**user.model_dump(), "tenant": TenantId(document.tenant)}) for user in document.users)
        keys = tuple(ApiKey.model_validate(key.model_dump()) for key in document.api_keys) if isinstance(document, SecuritySyncPayload) else ()
    except ValidationError as error:
        said = "part refusée" if isinstance(document, SecuritySyncPayload) else "sécurité refusée"
        raise PartRefused(f"{said} : {error.errors()[0]['msg']}") from None
    return SecurityConfig(roles=roles, users=users, api_keys=keys)


def security_of(part: SecuritySyncPayload, audit: AuditConfig | None) -> SecurityConfig:
    """La section ``security`` que la part déclare, avec le fichier des refus de l'instance.

    Chaque rôle, utilisateur et clé passe les contrôles de son modèle
    (``security_config_of``) ; la section, elle, est posée sans repasser par le
    sien, qui refuse ce qu'une sécurité partagée déclare dans ``loom.yaml``.

    Args:
        part: La part reçue.
        audit: Le fichier des refus de l'instance (``security.audit``).

    Returns:
        La sécurité, ``source: console``.

    Raises:
        PartRefused: Un rôle, un utilisateur ou une clé invalide.
    """
    return security_config_of(part).model_copy(update={"audit": audit, "source": "console"})


def access_of(agents: Sequence[SecurityAgent]) -> dict[str, AgentAccess]:
    """Les blocs ``access`` des agents, tels qu'une instance les envoie dans ``security``.

    Args:
        agents: Les agents reçus.

    Returns:
        Le bloc ``access`` de chaque agent, par nom.
    """
    return {agent.name: agent.access() for agent in agents}


def check_part(
    part: SecuritySyncPayload,
    *,
    tenant: str,
    agents: Mapping[str, AgentAccess],
    gateway_user: str | None = None,
    keys_required: bool = False,
) -> SecurityConfig:
    """Contrôle une part comme loom le fera à sa réception, sans sa config : ce que la console appelle avant d'enregistrer.

    Args:
        part: La part.
        tenant: Le client de l'instance.
        agents: Le bloc ``access`` de chaque agent de l'instance (``access_of``).
        gateway_user: La passerelle de l'instance, que la part doit déclarer.
        keys_required: Vrai si l'instance publie ses agents en MCP HTTP
            (``server.mcp.http``) : une part qui déclare quelqu'un doit
            déclarer une clé au moins.

    Returns:
        La sécurité que l'instance appliquerait.

    Raises:
        PartRefused: Empreinte fausse, autre client, ou contrôle manqué ; le
            message dit lequel.
    """
    _check_envelope(part, tenant)
    security = security_of(part, None)
    try:
        check_security_references(security, agents, shared=True)
        if security.received and gateway_user is not None:
            check_gateway(security, gateway_user, tenant)
    except ValueError as error:
        raise PartRefused(str(error)) from None
    if keys_required and security.received and not security.api_keys:
        raise PartRefused("'server.mcp.http' expose les agents comme outils : la part doit déclarer au moins une clé d'API")
    return security


def applied(config: LoomConfig, part: SecuritySyncPayload) -> LoomConfig:
    """La config de l'instance avec la sécurité de la part, contrôlée comme au chargement de ``loom.yaml``.

    Args:
        config: La config, en sécurité partagée.
        part: La part reçue.

    Returns:
        Une copie de la config, la part posée.

    Raises:
        PartRefused: Config en sécurité locale, empreinte fausse, autre client,
            ou contrôle de ``LoomConfig.check`` manqué.
    """
    console = config.console
    if config.security.source != "console" or console is None:
        raise PartRefused("part refusée : la sécurité de cette instance est locale (security.source absent)")
    _check_envelope(part, console.tenant)
    candidate = config.model_copy(update={"security": security_of(part, config.security.audit)})
    try:
        candidate.check()
    except ValueError as error:
        raise PartRefused(f"part refusée : {error}") from None
    return candidate


def compared(previous: SecuritySyncPayload | None, received: SecuritySyncPayload) -> Received:
    """Ce qu'est une part reçue au regard de la précédente (décision Q-13 du référentiel).

    Args:
        previous: La part appliquée, ou celle du cache ; ``None`` s'il n'y en a pas.
        received: La part reçue.

    Returns:
        ``same`` (même version, même contenu), ``new`` (rien avant, ou version
        plus haute), ``older`` (version plus basse : base de la console
        restaurée ?) ou ``rewritten`` (même version, autre contenu).
    """
    if previous is None or received.version > previous.version:
        return "new"
    if received.version < previous.version:
        return "older"
    return "same" if received.fingerprint == previous.fingerprint else "rewritten"


def _check_envelope(part: SecuritySyncPayload, tenant: str) -> None:
    """Empreinte juste et bon client ; ``PartRefused`` sinon."""
    if part.fingerprint != part_fingerprint(part):
        raise PartRefused("part refusée : son empreinte ne correspond pas à son contenu")
    if part.tenant != tenant:
        raise PartRefused(f"part refusée : elle est pour le client {part.tenant!r}, l'instance sert {tenant!r}")


# --- Cache -------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class SecurityCache:
    """La dernière part appliquée, scellée sous ``workpath`` (``.loom/security.json``).

    Attributes:
        path: Le fichier.
        instance: Identifiant de l'instance, authentifié par le sceau.
        cipher: La clé tirée de la clé d'instance.
    """

    path: Path
    instance: str
    cipher: AesGcmCipher

    @classmethod
    def of(cls, workpath: Path, instance: str, instance_key: str) -> SecurityCache:
        """Le cache d'une instance.

        Args:
            workpath: Dossier de travail de l'instance.
            instance: Son identifiant (``console_instance_id``).
            instance_key: La clé d'instance, dont la clé du cache est tirée.

        Returns:
            Le cache.
        """
        from cryptography.hazmat.primitives.hashes import SHA256
        from cryptography.hazmat.primitives.kdf.hkdf import HKDF

        from loom_ia.adapters.crypto.aesgcm import AesGcmCipher

        key = HKDF(algorithm=SHA256(), length=32, salt=None, info=_HKDF_INFO).derive(instance_key.encode("utf-8"))
        return cls(path=workpath / CACHE_FILE, instance=instance, cipher=AesGcmCipher(key))

    def read(self) -> SecuritySyncPayload | None:
        """La part du cache, ou ``None`` : absente, ou refusée (avertissement dans les logs).

        Returns:
            La dernière part appliquée par l'instance.
        """
        try:
            text = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return None
        except OSError as error:
            return self._refused(f"illisible ({error})")
        try:
            header = cast("dict[str, Any]", json.loads(text))
            contract, instance, version, key_id, sealed = (header["contract"], header["instance"], header["version"], header["key_id"], header["sealed"])
        except (ValueError, TypeError, KeyError) as error:
            return self._refused(f"illisible ({error})")
        if contract != CONTRACT:
            return self._refused(f"contrat {contract!r}, loom sert le contrat {CONTRACT}")
        if instance != self.instance:
            return self._refused(f"il est de l'instance {instance!r}, celle-ci est {self.instance!r}")
        if key_id != self.cipher.key_id:
            return self._refused("scellé par une autre clé d'instance")
        from loom_ia.core.ports import SealBroken

        try:
            clear = self.cipher.unseal(base64.b64decode(sealed, validate=True), _aad(instance, version))
            part = SecuritySyncPayload.model_validate_json(clear)
        except (SealBroken, ValueError) as error:
            return self._refused(f"sceau ou contenu refusé ({error})")
        if part.version != version:
            return self._refused(f"version {part.version} scellée, {version} annoncée")
        return part

    def written_at(self) -> datetime | None:
        """Quand le cache a été écrit pour la dernière fois ; ``None`` sans fichier lisible.

        Le cache n'est écrit qu'à l'application d'une part : c'est l'heure où l'instance a appliqué
        celle qu'il garde.
        """
        try:
            return datetime.fromtimestamp(self.path.stat().st_mtime, UTC)
        except OSError:
            return None

    def write(self, part: SecuritySyncPayload) -> None:
        """Remplace le cache par cette part : fichier temporaire puis renommage, droits ``0600``.

        Une écriture manquée est dite dans les logs : le cache sert au
        prochain démarrage, il n'arrête rien.

        Args:
            part: La part appliquée.
        """
        sealed = self.cipher.seal(part.model_dump_json().encode("utf-8"), _aad(self.instance, part.version))
        header = {
            "contract": CONTRACT,
            "instance": self.instance,
            "version": part.version,
            "key_id": self.cipher.key_id,
            "sealed": base64.b64encode(sealed).decode("ascii"),
        }
        temporary = self.path.with_name(f".{self.path.name}.{new_id()}")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(descriptor, "w", encoding="utf-8") as file:
                json.dump(header, file)
            temporary.replace(self.path)
        except OSError as error:
            logger.warning("Sécurité partagée : cache %s non écrit (%s) ; la part reste appliquée", self.path, error)

    def _refused(self, why: str) -> None:
        """Dit pourquoi le cache est écarté ; il est traité comme absent."""
        logger.warning("Sécurité partagée : cache %s refusé, traité comme absent — %s", self.path, why)


def _aad(instance: str, version: int) -> bytes:
    """Ce que le sceau authentifie sans le chiffrer : contrat, instance, version."""
    return f"{CONTRACT}|{instance}|{version}".encode()
