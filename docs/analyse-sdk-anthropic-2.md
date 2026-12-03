# Analyse — Passage au SDK Python `anthropic` 2.x

> Demande (03/12, depuis `app-chat`) : un modèle Hetzner (`zai-org/GLM-5.3-Flash`, `base_url: https://inference.hetzner.com`, `sdk: anthropic`) échoue en `401 unauthorized` (`model.auth`), alors que le même appel fait avec le SDK `anthropic` 2.16.0 passe. Cause : loom borne l'extra à `anthropic<2` ; le SDK 1.x envoie la clé en `x-api-key`, Hetzner ne lit que `Authorization: Bearer`. Le SDK 2.x l'envoie en `Authorization: Bearer`.
>
> Ce document analyse le passage de loom au SDK 2.x : sources de loom touchées, changements du SDK et de l'API, effets de bord, essais déjà faits, lots. Les décisions ouvertes sont au § 4.

## 0. Constats

### 0.1 Ce qui part aujourd'hui

Échange brut gardé par `app-chat` (`telemetry.capture.raw_exchanges: true`, journal `glm3.jsonl`, 03/12 08:58 UTC) :

| | Valeur |
|---|---|
| Adresse | `POST https://inference.hetzner.com/v1/messages` |
| Client | `AsyncAnthropic/Python 1.17.0` |
| Authentification | `x-api-key: [retiré]`, aucun `authorization` |
| Version d'API | `anthropic-version: 2023-06-01` |
| Réponse | `401`, corps `unauthorized` (12 octets), avant le modèle |

Script de contrôle (SDK 2.16.0, même clé, même adresse) : `simple`, `stream=True` et `tools` passent tous trois ; l'en-tête envoyé est `authorization`. La clé lue par loom est la même que celle du script (contrôle d'empreinte et trace de débogage temporaire, 03/12).

### 0.2 Où loom fixe la version

| Fichier | Contenu |
|---|---|
| `pyproject.toml`, l. 65 | `anthropic = ["anthropic>=1.6.0,<2", "httpx2>=2.0.0,<3"]` |
| `uv.lock` | `anthropic` 1.6.0 (la borne basse) |
| `loom-chat/pyproject.toml`, l. 26 | `loom-ia[anthropic,console]==2.0.28` : suit loom-ia |
| Heddlo | `loom-ia[console]` : pas l'extra `anthropic`, non concerné |

## 1. Fonctionnel

### 1.1 Besoin

Utiliser avec `sdk: anthropic` les fournisseurs compatibles qui n'acceptent que `Authorization: Bearer` (Hetzner, et MiniMax qui le privilégie), et suivre le SDK d'Anthropic, dont la version 1.x n'évoluera plus.

### 1.2 Périmètre

| Dans le périmètre | Hors périmètre |
|---|---|
| Extra `anthropic` : `anthropic>=2.16,<3` (D-4) ; `uv.lock` | Les adaptateurs OpenAI (`openai_chat`, `openai_responses`) |
| `adapters/models/anthropic.py` : en-têtes, types, télémétrie du SDK | Bedrock, Vertex, Foundry, AWS : loom ne s'en sert pas |
| Essais de l'adaptateur et des échanges bruts | Un champ `auth` dans `ModelSpec` (D-2, option B) |
| `docs/configuration.md`, `docs/conception.md`, `CHANGELOG.md` | Les montants, la tarification, le cache de prompt |
| `loom-chat` : dépendance `loom-ia==2.0.29` à la publication | |

### 1.3 Règles

| # | Règle | Exemple |
|---|---|---|
| A-1 | La clé d'un modèle `sdk: anthropic` part en `Authorization: Bearer <clé>`, vers l'API officielle comme vers un fournisseur compatible (comportement du SDK 2.x, décision D-2). | Hetzner : `200` au lieu de `401`. |
| A-2 | Aucun en-tête de l'environnement du process ne remplace ni ne retire la clé du client : `ANTHROPIC_CUSTOM_HEADERS` reste neutralisé, `Authorization` est reposé à la clé du client, `X-Api-Key` est retiré (plus reposé). | `ANTHROPIC_CUSTOM_HEADERS="Authorization: Bearer autre"` → la requête porte `Authorization: Bearer <clé du client>`, et aucun `x-api-key`. |
| A-3 | Le SDK n'émet ni span OpenTelemetry ni en-tête `traceparent` vers le fournisseur : seuls les spans de loom (`telemetry.spans`) existent (décision D-1). | Une application hôte qui pose un `TracerProvider` global ne voit pas de span `anthropic.messages.create`, et le fournisseur ne reçoit pas son identifiant de trace. |
| A-4 | Les variables `ANTHROPIC_OPEN_TELEMETRY*`, `ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`, `ANTHROPIC_PROFILE`, `ANTHROPIC_CONFIG_DIR`, les variables de fédération et les profils sur disque restent sans effet sur un modèle de loom : la config décide seule (comme `ANTHROPIC_BASE_URL` aujourd'hui). | `ANTHROPIC_AUTH_TOKEN` posé dans le shell : la requête porte la clé de `api_key_env`. |
| A-5 | La version d'API envoyée devient `2026-10-21` (décision D-3). Ses changements : `temperature`, `top_p`, `top_k` refusés (400) même à leur valeur par défaut ; bloc `document` refusé dans un message `assistant` ; `citations` non vides refusées dans un bloc `text` d'un message `user`. | `params: {temperature: 0.2}` sur un modèle Claude → `model.invalid_request`, non réessayé, comme aujourd'hui sur les Claude 5.5. |
| A-6 | Un modèle sans `api_key_env` envoie toujours `NO_API_KEY` (`not-needed`), désormais en `Authorization: Bearer not-needed` ; le message de `keyless` ne change pas. | vLLM local : inchangé, aucun serveur local ne lit la valeur. |
| A-7 | Les échanges bruts (`model.exchanged`) gardent l'en-tête `authorization` sous la forme `[retiré]`, comme `x-api-key` aujourd'hui (`engine/exchange.py`, `_SECRET_NAME` couvre déjà `authorization`). | `request_headers: {"authorization": "[retiré]", …}` |

### 1.4 Cas limites

| Cas | Comportement |
|---|---|
| Fournisseur compatible qui ne lit que `x-api-key` | `401`. Aucun connu à ce jour : Hetzner et MiniMax lisent le Bearer (MiniMax : « If Authorization and x-api-key are both present, Authorization takes precedence »). Recours : `sdk: openai` s'il en a une, sinon D-2 B. |
| Fournisseur compatible qui refuse `anthropic-version: 2026-10-21` | `400` ou `401` selon lui. Hetzner l'accepte (script de contrôle en 2.16.0). MiniMax : à vérifier (§ 3.4). |
| `params` avec `temperature` vers un fournisseur compatible | Transmis tel quel (`extra_body`) : c'est le fournisseur qui juge, la version d'API n'engage que l'API d'Anthropic. |
| `ANTHROPIC_CUSTOM_HEADERS` nomme `Authorization` | A-2 : la clé du client est reposée. **Sans correctif, le SDK 2.x enverrait la requête sans aucune clé** (essai du § 3.2). |
| `ANTHROPIC_CUSTOM_HEADERS` nomme `X-Api-Key` | A-2 : retiré. Sans correctif, le SDK 2.x enverrait `authorization` et `x-api-key` ensemble (même clé). |
| Application hôte instrumentée (`opentelemetry-instrument`, `TracerProvider` global) | A-3 : rien du SDK. Sans `open_telemetry=False`, le SDK 2.x crée un span par appel et pose `traceparent` sur la requête au fournisseur (essai du § 3.2). |
| Journal rejoué (`loom replay`) avec des échanges en `x-api-key` | Inchangé : les échanges gardés sont des données ; rien ne les relit pour authentifier. |
| Installation qui garde `anthropic` 1.x (contrainte d'un projet hôte) | Refusée par le résolveur (`>=2.16`). Rester sur loom-ia 2.0.28 dans ce cas. |

### 1.5 Critères d'acceptation

1. `app-chat` (modèle `GLM`, Hetzner) : `loom run assistant "Salut"` → `run.completed` ; l'échange brut montre `authorization: [retiré]`, aucun `x-api-key`, `anthropic-version: 2026-10-21`.
2. `app-chat` (modèle `HAIKU`, API officielle) : `run.completed`, cache de prompt écrit puis lu au 2ᵉ appel (`cache_write_tokens`, `cache_read_tokens` non nuls), coût identique à la grille.
3. Un run avec approbation (`loom.fetch_page`, `approval: always`) et un run en streaming avec outils passent sur les deux modèles.
4. `ANTHROPIC_CUSTOM_HEADERS="Authorization: Bearer autre"` dans l'environnement : la requête porte la clé du client (essai unitaire et vérification manuelle).
5. `TracerProvider` global posé : aucun span `anthropic.*`, aucun `traceparent` (essai unitaire).
6. CI de loom_v2 au vert : `ruff check`, `ruff format --check`, `pyright` (strict), `lint-imports`, `pytest` (tous les extras), `uv build --no-sources`, job `loom-chat`.

## 2. Technique

### 2.1 Changements du SDK 2.x qui touchent loom

Sources : guide de migration d'Anthropic (« Migrate to API version 2026-10-21 », section « SDK and CLI changes »), et lecture du SDK 2.16.0 installé (`anthropic/_client.py`, `anthropic/_tracing.py`).

| Changement | Dans le SDK 2.16.0 | Effet sur loom |
|---|---|---|
| Clé en `Authorization: Bearer` | `_api_key_auth` → `{"Authorization": f"Bearer {api_key}"}` | Voulu (A-1). `_own_headers` doit reposer `Authorization` et plus `X-Api-Key` (A-2). |
| `anthropic-version: 2026-10-21` | Envoyé par défaut ; pas de moyen documenté de le changer | A-5 ; décision D-3. |
| `MessageParam` devient une union `UserMessageParam \| AssistantMessageParam \| SystemMessageParam` | `types/message_param.py` | `to_anthropic_messages` (l. 312) : un rôle variable ne correspond à aucun membre de l'union ; **seule erreur pyright** (§ 3.3). |
| `temperature`, `top_p`, `top_k` retirés des types | Paramètres absents de `messages.create` | Aucun : loom ne les passe pas en argument, ils ne partent que par `extra_body` (`params`). |
| Un seul identifiant par client ; avec `api_key=`, rien n'est cherché dans l'environnement ni sur disque | `has_explicit_credential`, `static_credential_from_env` | loom passe toujours `api_key=` (y compris `NO_API_KEY`) : A-4 tenu sans code. |
| Profils, fédération d'identité, `ANTHROPIC_CONFIG_DIR` | `default_credentials` : seulement sans identifiant explicite | Idem : jamais atteint. |
| Télémétrie OpenTelemetry intégrée | `open_telemetry` : traces actives par défaut, `traceparent` propagé, réglables par `ANTHROPIC_OPEN_TELEMETRY*` | Contraire au principe « la config décide seule » : `open_telemetry=False` (D-1). |
| Nouvelle dépendance `opentelemetry-api<2,>=1.1.0` | `Requires-Dist` du paquet | Déjà dans `uv.lock` (1.44.0, par l'extra `otel`) ; devient obligatoire avec l'extra `anthropic`. Paquet léger, sans exportateur. |
| `extra_headers={"X-Api-Key": omit}` ne retire plus la clé | Guide de migration | loom n'en fait pas usage. |
| Licence Apache 2.0 (MIT avant) | Métadonnées du paquet | loom est en Apache-2.0 : compatible. |

Inchangé pour loom d'après les essais : `anthropic.APIError`, `APIStatusError`, `Omit`/`omit`, `transform_schema`, `types.Raw*Event`, `TextBlock`, `ThinkingBlock`, `RedactedThinkingBlock`, `ToolUseBlock`, `InputJSONDelta`, `SignatureDelta`, `Usage`, `MessageDeltaUsage`, `OutputConfigParam`, `CacheControlEphemeralParam`, `httpx2` (2.13.0).

### 2.2 Sources de loom concernées

Recherche de toutes les références au SDK et à ses en-têtes (`grep` sur `src/`, `loom-chat/src/`, `tests/`, `docs/`) :

| Fichier | Élément | Changement |
|---|---|---|
| `src/loom_ia/adapters/models/anthropic.py` | `_own_headers(api_key)` (l. 122) | `Authorization: Bearer <clé>` reposé si `ANTHROPIC_CUSTOM_HEADERS` nomme `authorization` ; `X-Api-Key` toujours omis ; docstring. |
| idem | `AnthropicModel.__init__` (l. 165) | `anthropic.AsyncAnthropic(…, open_telemetry=False)` (D-1). |
| idem | `to_anthropic_messages` (l. 312) | Un dict par rôle littéral (`{"role": "user", …}` / `{"role": "assistant", …}`), comme le recommande le guide. |
| idem | Docstring du module | Mention du Bearer, de la version d'API, de la télémétrie du SDK neutralisée. |
| `src/loom_ia/adapters/models/_common.py` | `custom_header_names`, `keyless` | Docstrings seulement (`x-api-key` → `Authorization`). `KEY_VARIABLES` inchangé. |
| `src/loom_ia/adapters/models/factory.py` | `_api_key`, `create_model_client` | Aucun. |
| `src/loom_ia/engine/exchange.py` | `_SECRET_NAME` | Aucun : `authorization` y est déjà (A-7). |
| `src/loom_ia/runtime/wiring.py` | Avertissement `tool_result_media` (l. 1740) | Aucun. |
| `src/loom_ia/adapters/telemetry/otel.py` | Export des spans de loom | Aucun : loom n'installe pas de `TracerProvider` global, ses spans sont convertis sans traceur. |
| `pyproject.toml` | Extra `anthropic` | `anthropic>=2.16,<3` (D-4). |
| `uv.lock` | | `uv lock --upgrade-package anthropic`. |
| `loom-chat/pyproject.toml` | `loom-ia[anthropic,console]==2.0.28` | `==2.0.29` à la publication (procédure de version habituelle). |
| `loom-chat/uv.lock` | loom-ia pris dans les sources du dépôt (`tool.uv.sources`) | `uv lock --upgrade-package anthropic` : sans lui, `uv sync --locked` du job `loom-chat` échoue (verrou périmé). |

### 2.3 Essais

| Fichier | Changement |
|---|---|
| `tests/unit/test_adapter_anthropic.py` | `test_stream_is_read_in_order` (l. 155) : `sent.headers["authorization"] == "Bearer sk-test"` au lieu de `x-api-key`. `test_environment_headers_do_not_reach_the_provider` (l. 656) : avec `Authorization` et `X-API-KEY` dans `ANTHROPIC_CUSTOM_HEADERS`, la requête porte `authorization: Bearer sk-test` une seule fois et aucun `x-api-key` (aujourd'hui l'essai passe en 2.x pour une mauvaise raison : il trouve le `x-api-key` reposé, envoyé **en plus** du Bearer). Nouveau : aucun span ni `traceparent` avec un `TracerProvider` global (`InMemorySpanExporter`) ; `ANTHROPIC_AUTH_TOKEN` et `ANTHROPIC_OPEN_TELEMETRY_TRACES_CONTENT_MODE=content` dans l'environnement restent sans effet. `test_a_refusal_without_key_says_no_key_was_sent` : inchangé (le texte de l'erreur vient du serveur simulé). |
| `tests/unit/test_echanges.py` | `test_an_anthropic_model_with_the_capture_keeps_its_exchanges` (l. 316) : `request_headers["authorization"] == REMOVED`. Les données d'exemple (l. 78-89 : `X-Api-Key`, `anthropic-version: 2023-06-01`) restent : elles éprouvent le masquage d'un nom d'en-tête, pas le SDK. |
| `tests/unit/test_models_factory.py` | Aucun (passe en 2.16.0). |

### 2.4 Documentation

| Fichier | Changement |
|---|---|
| `docs/configuration.md` | `base_url` (l. 176) : un fournisseur compatible Anthropic reçoit la clé en `Authorization: Bearer` et `anthropic-version: 2026-10-21`. `params` (l. 179) : `temperature`, `top_p`, `top_k` refusés par l'API d'Anthropic (400), pas par loom. |
| `docs/conception.md` | l. 823 : `Authorization` épinglé à la clé du client ; télémétrie du SDK désactivée. |
| `CHANGELOG.md` | Section 2.0.29, ⚠ : SDK 2.x requis, clé en Bearer, version d'API 2026-10-21. |
| `docs/howto/01-demarrer.md` | l. 2021-2026 : exemple d'erreur « invalid x-api-key » ; le message de l'API change peut-être en 2.x : à mettre à jour avec le texte réel vu au critère 2. |

### 2.5 Dépendances

`anthropic` 2.16.0 : `httpx2<3,>=2.0.0` (inchangé), `opentelemetry-api<2,>=1.1.0` (nouveau pour l'extra), `jiter`, `pydantic`, `anyio`, `sniffio`, `docstring-parser`, `typing-extensions` (inchangés). Aucune nouvelle dépendance pour loom hors extra.

### 2.6 Stratégie de tests

- Unitaires : § 2.3, serveur simulé (`httpx2.MockTransport`) comme aujourd'hui.
- CI complète de loom_v2 en local (§ 1.5, point 6).
- Vérification réelle (critères 1 à 4) dans `app-chat`, `telemetry.capture.raw_exchanges: true` pour lire les en-têtes partis.

## 3. Essais déjà faits (03/12, environnement à part dans `/tmp`, loom_v2 non modifié)

Environnement : dépendances exactes de `uv.lock` (`uv export --frozen`, tous les extras sauf memory), `anthropic` remplacé par 2.16.0 (`--override`), loom_v2 installé en éditable. Témoin : même environnement avec `anthropic` 1.6.0 du verrou.

### 3.1 Essais unitaires

Les 21 fichiers d'essais qui touchent l'adaptateur, la fabrique ou les échanges bruts (962 essais) :

| | 1.6.0 (verrou) | 2.16.0 |
|---|---|---|
| Échecs | 1 | 3 |

- `test_rechargement.py::test_an_error_without_user_lines_keeps_its_whole_stack` échoue **dans les deux** : chemin du dossier monté dans mon environnement, sans lien avec le SDK.
- `test_adapter_anthropic.py::test_stream_is_read_in_order` : `KeyError: 'x-api-key'` → attendu (A-1).
- `test_echanges.py::test_an_anthropic_model_with_the_capture_keeps_its_exchanges` : `KeyError: 'x-api-key'` → attendu (A-1, A-7).

La suite complète n'a pas pu être menée au bout dans mon environnement (arrêt brutal du process dans `core/tool_threads.py`, sans lien avec le SDK, à 30 %) : à lancer avec le CI local du lot 1.

### 3.2 En-têtes et télémétrie (serveur simulé, `_own_headers` actuel)

| `ANTHROPIC_CUSTOM_HEADERS` | 1.6.0 | 2.16.0, code actuel |
|---|---|---|
| — | `x-api-key: KEY` | `authorization: Bearer KEY` |
| `X-Foo: 1` | `x-api-key: KEY` | `authorization: Bearer KEY` |
| `Authorization: Bearer EVIL` | `x-api-key: KEY` | **aucune clé** |
| `X-Api-Key: EVIL` | `x-api-key: KEY` | `authorization: Bearer KEY` **et** `x-api-key: KEY` |

`anthropic-version` : `2023-06-01` en 1.6.0, `2026-10-21` en 2.16.0.

Avec un `TracerProvider` global : sans option, un span `anthropic.messages.create` et un en-tête `traceparent` vers le fournisseur ; avec `open_telemetry=False`, ni l'un ni l'autre.

### 3.3 Pyright

Sur `src/loom_ia/adapters/models/` et les deux fichiers d'essais, en 2.16.0 : **1 erreur**, `anthropic.py:312` — `list[dict[str, str | list[ContentBlockParam]]]` n'est pas un `list[MessageParam]` (union par rôle). Pyright sur tout le dépôt : à faire au lot 1.

### 3.4 Restent à vérifier en réel (lot 2)

- API officielle avec la clé en Bearer et `2026-10-21` : réponse, cache de prompt, `usage`, raisonnement (`thinking`, signature), `output_config`, refus (`refusal`), arrêt sur `max_tokens`.
- MiniMax avec `2026-10-21`, s'il est utilisé.
- Hetzner : déjà vu en 2.16.0 hors de loom (simple, flux, outils).

## 4. Points de décision

> **D-1 : télémétrie OpenTelemetry du SDK 2.x**
> - A. `open_telemetry=False` à la construction du client : ni span du SDK ni `traceparent` vers le fournisseur, et les variables `ANTHROPIC_OPEN_TELEMETRY*` sont ignorées (essai du § 3.2).
> - B. Laisser le défaut : une application hôte instrumentée voit un span `anthropic.messages.create` sous le span courant, et le fournisseur reçoit son `traceparent` ; `ANTHROPIC_OPEN_TELEMETRY_TRACES_CONTENT_MODE=content` y mettrait le contenu des messages.
> - C. Un réglage dans `telemetry` (par exemple `telemetry.sdk_spans: true`), désactivé par défaut.
>
> Recommandation : A. loom a ses propres spans, conformes à la convention GenAI, et la config décide seule de ce qui part.

> **D-2 : en-tête d'authentification de `sdk: anthropic`**
> - A. Bearer pour tous, comportement du SDK 2.x : rien à déclarer ; Hetzner et MiniMax le lisent.
> - B. Champ `auth: bearer | x-api-key` dans `ModelSpec` (défaut `bearer`) ; `x-api-key` par un crochet d'authentification `httpx2`, comme le propose le guide de migration (« To restore `X-Api-Key` for a proxy, use an httpx auth hook »).
>
> Recommandation : A. Aucun fournisseur connu n'exige `x-api-key` ; B s'ajoutera le jour où l'un d'eux l'exigera.

> **D-3 : version d'API envoyée**
> - A. `2026-10-21`, celle du SDK 2.x.
> - B. Forcer `anthropic-version: 2023-06-01` par `default_headers` : non documenté par Anthropic, et les types du SDK 2.x suivent déjà `2026-10-21` (paramètres retirés, union de messages).
>
> Recommandation : A. Les seuls changements qui touchent loom (`temperature`, `top_p`, `top_k`) sont déjà refusés par les Claude 5.5.

> **D-4 : bornes de la dépendance**
> - A. `anthropic>=2.16,<3` : la version éprouvée (essais du § 3) au minimum.
> - B. `anthropic>=2.0,<3` : plus large, mais 2.0 à 2.15 ne sont pas éprouvées par loom.
>
> Recommandation : A.

> **D-5 : `temperature`, `top_p`, `top_k` dans `params` d'un modèle Claude**
> - A. Transmis tels quels, comme aujourd'hui : l'API répond 400 (`model.invalid_request`) ; documenté.
> - B. `loom validate` et le démarrage avertissent pour `sdk: anthropic` sans `base_url` qui déclare l'un d'eux.
>
> Recommandation : A pour ce changement ; B à part si le cas se présente (aucune config connue n'en déclare, hors `examples.OLD/`).

## 5. Lots

| Lot | Contenu | Test utilisateur |
|---|---|---|
| **1 — SDK 2.x** | `pyproject.toml` (D-4), `uv.lock` ; `anthropic.py` : `_own_headers` (A-2), `open_telemetry=False` (D-1), `to_anthropic_messages` (union par rôle), docstrings ; `_common.py` (docstrings) ; essais du § 2.3 ; CI locale complète (§ 1.5, point 6) | Dans `app-chat` : `uv sync`, puis `loom run assistant "Salut" --user denis --session glm5` avec le modèle `GLM` : `run.completed`, échange brut en `authorization: [retiré]`. |
| **2 — Vérification réelle et documentation** | Critères 1 à 5 en réel (`GLM`, `HAIKU`, approbation, flux avec outils, `ANTHROPIC_CUSTOM_HEADERS`) ; `docs/configuration.md`, `docs/conception.md`, `docs/howto/01-demarrer.md` (message d'erreur réel) ; `CHANGELOG.md` (2.0.29, ⚠) ; `loom-chat` → `loom-ia==2.0.29` à la publication | Relire `CHANGELOG.md` ; `loom validate` dans `app-chat` ; `loom-chat` démarré avec `HAIKU`. |

## 6. Livraison

### Lot 1 (03/12/2026)

Décisions prises le 03/12 : D-1 A, D-2 A, D-3 A, D-4 A, D-5 A.

| Fichier | Changement |
|---|---|
| `pyproject.toml` | `anthropic = ["anthropic>=2.16,<3", "httpx2>=2.0.0,<3"]` |
| `uv.lock` | `anthropic` 1.6.0 → 2.16.0 (`uv lock --upgrade-package anthropic`, rien d'autre ne bouge ; `opentelemetry-api` déjà au verrou) |
| `loom-chat/uv.lock` | `anthropic` 1.17.0 → 2.16.0 (même commande, dans `loom-chat/`) |
| `src/loom_ia/adapters/models/anthropic.py` | `_own_headers` : `Authorization` de `ANTHROPIC_CUSTOM_HEADERS` reposé en `Bearer <clé du client>` sous le nom même de la variable, tout autre en-tête omis (dont `X-Api-Key`) ; `AsyncAnthropic(…, open_telemetry=False)` ; `_message(role, content)`, un dict par rôle littéral ; docstrings du module et de `__init__` |
| `tests/unit/test_adapter_anthropic.py` | `test_stream_is_read_in_order` : `authorization: Bearer sk-test` une fois, pas de `x-api-key`, `anthropic-version: 2026-10-21` ; `test_environment_headers_do_not_reach_the_provider`, paramétré sur trois graphies d'`Authorization` ; nouveaux `test_environment_credentials_do_not_replace_the_key` (`ANTHROPIC_API_KEY`, `ANTHROPIC_AUTH_TOKEN`) et `test_the_sdk_neither_traces_nor_propagates` (témoin : le client du SDK tel quel trace et propage ; celui de loom ni l'un ni l'autre) |
| `tests/unit/test_echanges.py` | `authorization` retiré (`[retiré]`), aucun `x-api-key` |

Écart avec le § 2.2 : les docstrings de `_common.py` ne changent pas. Elles parlent des deux en-têtes (`x-api-key`, `Authorization`) pour les deux SDK et restent justes.

Contre-épreuve : avec `_own_headers` et `open_telemetry` remis comme avant, les 4 essais d'en-têtes et de télémétrie échouent ; avec le correctif, ils passent.

CI locale (uv 0.13.9, environnement `uv sync --locked` avec tous les extras sauf memory et le groupe `types`) :

| Étape | Résultat |
|---|---|
| `ruff check .` | OK |
| `ruff format --check .` | OK (511 fichiers) |
| `pyright` (strict, tout le dépôt) | 0 erreur |
| `lint-imports` | 6 contrats tenus |
| `pytest` (sans les services) | 5 013 réussis, 207 sautés, 7 en échec, tous propres à mon environnement : 6 essais LibreOffice (`soffice` ne peut pas écrire son fichier, erreur d'E/S `0x20d` / `0xc10`) et `test_rechargement.py::test_an_error_without_user_lines_keeps_its_whole_stack` (chemin du dossier monté ; échoue aussi avec `anthropic` 1.6.0) |
| `uv build --no-sources` | OK |
| Job `loom-chat` : `uv sync --locked`, ruff, format, pyright, pytest | OK (44 essais) |

Non lancés ici : les essais avec les services (`--require-services` : Postgres, RabbitMQ, Redis), la couverture (`--cov-fail-under=94`), le job des bornes basses. Le CI de GitHub les fera.

### Lot 2 (03/12/2026)

**Documentation**

| Fichier | Changement |
|---|---|
| `docs/configuration.md` | `base_url` : compatible Anthropic avec `sdk: anthropic` (MiniMax, Hetzner), clé en `Authorization: Bearer`, version d'API `2026-10-21` ; exemple Hetzner. `params` : `temperature`, `top_p`, `top_k` refusés par l'API d'Anthropic, transmis par loom |
| `docs/conception.md` | `Authorization` épinglé à la clé du client ; plus de `x-api-key` ; télémétrie du SDK coupée |
| `docs/howto/01-demarrer.md` | La sortie « invalid x-api-key » est datée (10/10/2026, SDK 1.x) ; le texte du 401 en SDK 2.x n'est pas relevé. Fournisseurs compatibles : Bearer |
| `CHANGELOG.md` | Section 2.0.29 « SDK `anthropic` 2.x », lignes ⚠ pour l'extra, le Bearer et la version d'API |

Non fait : `docs/docs_for_rag/generated_docs*` (régénérés à part, par `build_rag_docs.py`) ; `loom-chat/pyproject.toml` (`loom-ia==2.0.29`) avec le numéro de version, à la publication.

**Vérification réelle : non faite dans mon environnement.** Son proxy de sortie intercepte `api.anthropic.com` (réponse `401`, `text/plain`, corps `Unauthorized`, sans `request-id`, avec `x-api-key` comme avec le Bearer) et ne joint pas `inference.hetzner.com`. Les critères 1 à 4 se vérifient sur le poste de Denis, avec `app-chat` :

| # | Commande (dans `app-chat`, après `uv lock --upgrade-package anthropic && uv sync`) | Attendu |
|---|---|---|
| 1 | `loom run assistant "Salut" --user denis --session sdk2-glm` (agent sur `GLM`) | `completed` ; dans `data/journal/default/sdk2-glm.jsonl`, `model.exchanged` : `authorization: [retiré]`, aucun `x-api-key`, `anthropic-version: 2026-10-21`, statut 200 |
| 2 | Agent sur `HAIKU` : deux runs dans la même session `sdk2-haiku` | `completed` ; au 2ᵉ, `cache_read_tokens` non nul (`loom inspect`) ; coût conforme à la grille |
| 3 | `loom run assistant "Lis https://example.com" --user denis --session sdk2-appro`, puis `loom approve` | Le run s'arrête sur l'approbation de `fetch_page`, reprend après `approve`, `completed` |
| 3 bis | `loom run assistant "Quelle heure est-il à Paris ?" …` sur `GLM` et sur `HAIKU` | Flux avec appel d'outil (`current_datetime`), `completed` |
| 4 | `ANTHROPIC_CUSTOM_HEADERS="Authorization: Bearer faux" loom run …` | `completed` : la clé du client part, pas celle de la variable |

Le critère 5 (télémétrie) est couvert par `test_the_sdk_neither_traces_nor_propagates`.

CI : le lot 2 ne touche que de la documentation ; le code et les essais sont ceux du lot 1. `pytest tests/unit/test_adapter_anthropic.py tests/unit/test_echanges.py tests/unit/test_models_factory.py` repassé : 97 réussis.
