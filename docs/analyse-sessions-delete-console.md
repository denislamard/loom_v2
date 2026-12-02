# Analyse — Commande console `sessions.delete` et planification de la rétention

> Demande (02/12, Heddlo) : pouvoir supprimer une session depuis la console (décision L-1 A de Heddlo), et dire comment planifier la rétention de loom chez Clever Cloud (L-2 A : loom ne tient toujours aucun cron). L-3 A : la rétention de loom ne change pas (une session en attente part comme les autres).
>
> Décisions du 02/12 : S-1 A (session inconnue refusée, `UnknownSession`), S-2 A (supprimée même avec un run en pause).
>
> Ce document couvre loom_v2. Le bouton « Supprimer la session » de Heddlo fera l'objet de sa propre analyse, côté Heddlo, une fois cette commande livrée.

## 1. Fonctionnel

### 1.1 Besoin

La console (Heddlo) montre les sessions d'une instance, mais ne peut pas en supprimer une : la suppression existe chez loom (`Loom.delete_session` : `loom sessions delete`, `DELETE /v1/sessions/{id}`, rétention), pas dans les commandes du canal. Une demande RGPD reçue par l'exploitant de la console doit pouvoir se traiter sans accès au serveur de loom.

### 1.2 Périmètre

| Dans le périmètre | Hors périmètre |
|---|---|
| Commande `sessions.delete` du contrat 1 (console → loom) | Bouton et confirmation dans Heddlo (analyse Heddlo à suivre) |
| Mêmes droits et même effet que `DELETE /v1/sessions/{id}` | Suppression de plusieurs sessions en une commande |
| Schémas `schemas/v1/` régénérés ; `loom console listen` sait l'envoyer | Changement de `Loom.delete_session` ou de la rétention (L-3 A) |
| Documentation : cron Clever Cloud pour `loom retention` (L-2 A) | Cron intégré à `loom serve` (L-2 B écartée) |

### 1.3 Règles métier

| # | Règle | Exemple |
|---|---|---|
| SD-1 | `sessions.delete` prend `session_id` (obligatoire, non vide) et rien d'autre. | `{"name": "sessions.delete", "as_user": "denis", "args": {"session_id": "demo"}}` ; `{"session_id": ""}` ou un champ en plus → `refused`, `invalid_args : …` |
| SD-2 | Droits : `admin` pour l'utilisateur endossé, comme `DELETE /v1/sessions/{id}` (toute la session, tous ses agents). | `--as paul` (rôle `lecteur`) → `refused`, `AccessDenied : …`, ligne au journal d'audit. |
| SD-3 | Effet : `Loom.delete_session(session_id, tenant_id=<client de la console>)` : clés d'idempotence, fichiers, puis journal. | La session `demo` disparaît de `sessions.list` et de `GET /v1/sessions`. |
| SD-4 | Résultat `accepted` : ce qui est parti, `{"session_id": "demo", "events": 42, "artifacts": 3, "keys": 1}` (`SessionDeletion`). | — |
| SD-5 | Comme toute suppression, la console reçoit ensuite `session.deleted` (§ 6.8 de `analyse-exortateur-loom.md`) et efface sa copie : rien de neuf côté canal. | Heddlo efface `demo` à la réception de `session.deleted`. |
| SD-6 | Ce n'est **pas** une lecture : rejouée sous le même `command_id`, la commande rend le résultat de la première fois et ne supprime rien de plus (`_seen`). | Une console qui renvoie la commande après une coupure reçoit le même `{"events": 42, …}`. |
| SD-7 | Session inconnue, ou déjà supprimée par une autre commande : `refused`, `UnknownSession : …`, comme le 404 du REST (S-1 A). La console le lit comme « déjà partie ». | Deux commandes `sessions.delete demo` d'identifiants différents : la seconde reçoit `UnknownSession`. |
| SD-8 | Une session dont un run n'est pas fini (en cours, en pause) est supprimée quand même, comme par la CLI et le REST (S-2 A) ; la console avertit avant d'envoyer. | Session `attend`, run en pause sur une approbation : supprimée. |

### 1.4 Cas limites

- **loom plus ancien que 2.0.28** : le nom de commande lui est inconnu, il répond `error` / `invalid_message` sans `command.result` ; la console n'a pas de réponse avant l'échéance. Heddlo ne doit proposer la suppression qu'aux instances dont le `hello` annonce `loom_version` 2.0.28 ou plus (analyse Heddlo à suivre).
- **Clé bornée à certains agents** : `admin` se vérifie sans agent, comme en REST ; la passerelle de la console endosse un utilisateur, sans clé, ce cas ne s'y présente pas.
- **Client** : la session est cherchée dans le client de la console (`console.tenant`), jamais dans un autre.
- **Process qui n'a pas le canal** : sans objet, la commande arrive par le canal.

### 1.5 Critères d'acceptation

1. `loom console listen` envoie `{"name": "sessions.delete", "as_user": "dev", "args": {"session_id": "demo"}}` : `accepted` avec les comptes, puis `session.deleted` pour `demo`.
2. Un utilisateur sans `admin` reçoit `refused` / `AccessDenied`, écrit au journal d'audit ; la session reste.
3. La même commande rejouée rend le même résultat.
4. Les schémas `schemas/v1/` sont à jour (l'essai qui les compare passe).
5. `docs/howto/03-production.md` dit comment planifier `loom retention --yes` chez Clever Cloud.
6. La CI est au vert (lint, format, pyright, `lint-imports`, tests du noyau et complets).

## 2. Technique

### 2.1 Éléments réutilisés

| Élément | Fichier | Usage |
|---|---|---|
| `Loom.delete_session`, `SessionDeletion`, `UnknownSession` | `src/loom_ia/access/api.py` | L'effet, le résultat, le refus d'une session inconnue |
| `DELETE /v1/sessions/{session_id}` (`forget`) | `src/loom_ia/access/http/app.py` | Modèle des droits (`admin`) et du refus |
| `CommandName`, `CommandPayload`, `contract_schemas`, `write_schemas` | `src/loom_ia/console/contract.py` | Nouveau nom de commande ; schémas régénérés |
| `CommandExecutor._dispatch`, `_Args`, `_require`, `_REFUSALS`, `_seen` | `src/loom_ia/console/commands.py` | Arguments, droits, refus, rejeu |
| `ConsoleExporter.session_deleted` | `src/loom_ia/console/exporter.py` | Déjà appelé par `delete_session` : `session.deleted` part seul |
| `console_cli.command_of` | `src/loom_ia/access/cli/` (`loom console listen`) | Une commande tapée en JSON, sans changement |

### 2.2 Code

- `contract.py` : `"sessions.delete"` ajouté à `CommandName` (contrat 1, comme `sessions.list` en 2.0.24) ; `schemas/v1/` régénéré.
- `commands.py` :

```python
class SessionsDeleteArgs(_Args):
    """``sessions.delete`` : supprime une session (``Loom.delete_session``, RGPD)."""

    session_id: SessionId = Field(min_length=1)

# _dispatch
case "sessions.delete":
    return await self._delete(SessionsDeleteArgs.model_validate(command.args), actor)

async def _delete(self, args: SessionsDeleteArgs, actor: Actor) -> JsonValue:
    _require(Caller(actor=actor), "admin")
    removed = await self._loom.delete_session(args.session_id, tenant_id=actor.tenant)
    if not removed.events and not removed.artifacts and not removed.keys:
        raise UnknownSession(args.session_id)  # S-1 A, comme le REST
    return removed.model_dump(mode="json")
```

- Pas dans `_READS` (SD-6).

### 2.3 Documentation

- `docs/analyse-exortateur-loom.md` : couche de service (§ 3.4), commandes descendantes (§ 5.4, où `sessions.list` manquait aussi), motifs de refus (§ 6.6), effacement (§ 6.8) ; renvoi vers ce document.
- `docs/howto/03-production.md` : rétention planifiée chez Clever Cloud (`clevercloud/cron.json`, script `#!/bin/bash -l`, `INSTANCE_NUMBER`, heure UTC) ; `docs/configuration.md` (`storage.retention`) y renvoie.
- `CHANGELOG.md`, section 2.0.28.

### 2.4 Tests

- `tests/unit/test_console_commands.py` : suppression acceptée avec ses comptes, l'autre session intacte, l'exportateur prévenu (`session.deleted`) ; `invalid_args` (absent, vide, champ en plus) ; sans `admin` → `AccessDenied` audité (`permission: admin`), session intacte ; rejouée → même résultat ; une seconde commande et une session jamais vue → `UnknownSession` ; session avec un run en pause supprimée ; `command_of` accepte la commande tapée.
- Essai des schémas existant (`schemas/v1/` à jour).

## 3. Découpage en lots

| Lot | Contenu | Test utilisateur |
|---|---|---|
| 1 | `sessions.delete` (contrat, exécuteur, schémas), tests, `analyse-exortateur-loom.md`, CHANGELOG. Livré le 02/12. | `loom console listen` (ou Heddlo de dev) : envoyer la commande, voir `accepted` puis `session.deleted` ; refus sans `admin` |
| 2 | Documentation de la rétention planifiée : crontab et Clever Cloud (`03-production.md`, chapitre 24, « Mettre la rétention à l'heure » ; renvoi depuis `configuration.md`) ; CHANGELOG. Livré le 02/12. | Relecture ; poser le cron sur une app de test |

## 4. Décisions prises (02/12)

- **L-1** : A, commande console `sessions.delete`.
- **L-2** : A, pas de cron dans loom ; cron de plateforme documenté.
- **L-3** : A, la rétention de loom ne change pas.
- **S-1 : session inconnue ou déjà supprimée** — A. `refused`, `UnknownSession`, comme le REST. **Retenu.** B. `accepted` avec des comptes à zéro.
- **S-2 : session dont un run n'est pas fini** — A. Supprimée quand même, comme la CLI, le REST et la rétention. **Retenu.** B. Refusée (`session_busy`) tant qu'un run n'est pas terminé.
