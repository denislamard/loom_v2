# loom-ia V2 — Conception fonctionnelle et technique

> Synthèse de la conception validée. Les renvois pointent vers `fonctions.md` : une lettre et un chiffre (A1, K6…) désignent une fonction, `#n` un point tranché.
>
> **Statut :** conception validée ; l'ordre de réalisation (#47) est celui de `jalons.md`. Le schéma de config (§17) est validé ; les autres exemples de code sont indicatifs.

## Sommaire

**Partie I — Vue fonctionnelle**

1. Présentation
2. Concepts
3. Parcours fonctionnels
4. Capacités
5. Points d'accès
6. Multi-clients

**Partie II — Vue technique**

7. Architecture
8. Modèle de domaine
9. Moteur d'exécution
10. Modèles de langage
11. Journal, sessions et persistance
12. Exécution durable
13. Bus d'événements et streaming
14. Observabilité et rejeu
15. Coûts et budgets
16. Sécurité
17. Configuration
18. Accès : API Python, HTTP, MCP, CLI
19. Projet
20. Questions ouvertes

---

# Partie I — Vue fonctionnelle

## 1. Présentation

### 1.1 Objet

loom-ia est un **moteur d'agents IA** en Python asynchrone. Il sert de socle aux produits métier d'App-Novative pour les artisans et les PME : relance de devis, agent vocal, états des lieux, reporting.

Un agent reçoit une demande. Un LLM orchestrateur appelle des outils (code Python, serveurs MCP, LLM spécialisés, sous-agents) jusqu'à produire une réponse. loom-ia rend cette exécution **fiable, économe en tokens, reprenable après un plantage et entièrement observable**.

loom-ia s'utilise de trois façons, qui partagent le même moteur : comme **librairie Python**, comme **API HTTP REST**, et comme **serveur MCP** (#40).

### 1.2 Pourquoi une V2

| Constat sur V1 | Réponse de V2 |
|---|---|
| La classe `Agent` fait tout (config, logs, providers, outils, boucle, persistance, budget, métriques) | Des composants séparés, organisés en couches (§7) |
| La boucle manipule des messages au format de chaque fournisseur ; l'historique est aplati en texte au stockage | Un modèle de message neutre (§8.1) ; l'historique garde sa structure |
| Des dépendances cachées par ContextVars | Des événements explicites (§8.3) |
| Le contrat d'outil fuit : le contexte d'outil est l'`Agent` lui-même, `vision` et `terminal` sont lus par `getattr` | Des capacités déclarées par l'outil (§9.5) |
| Tout se construit depuis `settings.json`, le rôle `main` est codé en dur | Construction en Python ou en YAML, registre d'agents nommés (§17, §18) |
| Budget, timeout, métriques et troncature sont codés dans la boucle | Des politiques branchées sur des points d'accroche (§9.4) |
| Pas d'état de run explicite, pas de streaming, pas de sous-agents | Machine à états, journal, streaming, sous-agents (§9, §11, §13) |
| Trois stockages (mémoire, usage, métriques) qui peuvent diverger | Un journal d'événements unique qui fait foi (§11) |

**Acquis de V1 conservés :** retry avec backoff et jitter, détection du format d'image par signature binaire, sortie unique en cas d'épuisement (itérations ou budget), outil terminal, budgets, rôles LLM délégués, contrats de sortie et juge, fusion des `params` par bloc entier.

**Pas de compatibilité ni de migration depuis V1** (#36) : loom-ia V2 repart de zéro, dans un nouveau dépôt (#42).

### 1.3 Périmètre

**Dans le périmètre :** orchestration d'agents, rôles LLM délégués, outils, sous-agents, fiabilité des sorties, sessions, exécution durable, validation humaine, streaming, coûts et budgets, observabilité et rejeu, multi-clients, trois points d'accès.

**Hors périmètre :**

- pas d'interface utilisateur (loom-ia fournit en revanche le contrat de données d'une interface de suivi, §14) ;
- pas de logique métier ;
- pas de framework multi-agents générique : la seule délégation est hiérarchique (orchestrateur → rôles et sous-agents).

### 1.4 Principes directeurs

1. **Le noyau ne fait aucune entrée-sortie.** Il ne connaît que des interfaces (ports) ; les implémentations (adaptateurs) sont en périphérie.
2. **Tout passe par des événements, et le journal fait foi.** Historique, état des runs, traces, coûts et rejeu en sont déduits.
3. **Un run est un état.** La boucle fait avancer un `RunState` pas à pas ; reprise, pause et rejeu en découlent.
4. **Le code décide, le LLM propose.** Les politiques, le déclenchement du juge et l'échantillonnage sont déterministes.
5. **Python ne ment pas, le LLM ne calcule pas.** Des contrôles déterministes encadrent les sorties des modèles (normalisation, fidélité des résumés).
6. **Économie de tokens.** Rôles délégués à des modèles moins chers, contexte déclaré, références au lieu de recopies, déport des gros résultats, cache de prompt.

## 2. Concepts

| Concept | Définition |
|---|---|
| **Instance** (`Loom`) | Objet qui héberge les agents, les modèles, les outils et les stockages |
| **Agent** (`AgentSpec`) | Définition nommée : orchestrateur, rôles, outils, politiques, réglages. Une instance en héberge plusieurs (A9) |
| **Orchestrateur** (`main`) | Le rôle qui pilote la boucle et choisit les outils (C6) |
| **Rôle** | Un LLM spécialisé, appelé par l'orchestrateur comme un outil, avec son propre modèle et son prompt (C1–C4) |
| **Sous-agent** | Un rôle qui a ses propres outils et sa propre boucle (C5) |
| **Outil** | Une capacité appelable : fonction Python, outil MCP, rôle, sous-agent, sandbox |
| **Run** | Une exécution d'un agent pour une demande |
| **RunState** | L'état d'un run à un instant donné, déduit du journal |
| **Étape** | Un passage de la boucle, qui exécute un seul effet (appel modèle, lot d'outils…) |
| **Session** | Une conversation : un journal qui contient plusieurs runs (#24) |
| **Journal** | La suite ordonnée et immuable des événements d'une session |
| **Événement** | Un fait typé écrit dans le journal (ou publié seulement, s'il est éphémère) |
| **Projection** | Une vue déduite du journal : historique LLM, état d'un run, traces, coûts |
| **Politique (hook)** | Du code branché sur un point d'accroche, qui peut influencer le run |
| **Guard** | Une politique qui contrôle une sortie : contrat, normalisation, réparation |
| **Juge** | Un LLM qui évalue une sortie selon des critères |
| **Artefact** | Un fichier (image, PDF, gros résultat) stocké hors du journal et désigné par une référence |
| **Client** (`tenant`) | Un espace isolé : config, secrets, sessions, budgets, traces |
| **Approbation** | Une validation humaine demandée avant un outil sensible |
| **Utilisateur** | Une personne ou un service qui agit sur loom : il lance, répond, arrête, approuve, et signe chaque action au journal. Il a des rôles d'accès et un client (2.0.17) |
| **Rôle d'accès** | Un ensemble nommé de permissions (`run`, `approve`, `self_approve`…), éventuellement borné à des agents. À ne pas confondre avec le rôle LLM d'un agent (2.0.17) |
| **Lanceur** | L'utilisateur qui a ouvert le run racine : c'est par rapport à lui qu'une approbation est une auto-approbation (2.0.17) |

## 3. Parcours fonctionnels

### 3.1 Un run

1. L'appelant envoie une demande (texte et pièces jointes) à un agent, avec éventuellement une session et un client.
2. loom-ia écrit `run.started`, puis le message utilisateur, dans le journal.
3. L'orchestrateur répond : soit une réponse finale, soit des appels d'outils.
4. Les outils s'exécutent en parallèle, sauf qu'un appel à effet attend ceux qui le précèdent dans la réponse et que ceux qui le suivent l'attendent ; chaque résultat est écrit dès qu'il arrive.
5. L'orchestrateur reçoit les résultats et recommence, jusqu'à la réponse finale ou une limite (itérations, budget).
6. La réponse finale passe les contrôles de sortie, puis le run se termine (`run.completed`).
7. Pendant tout le run, l'appelant peut suivre le flux d'événements (texte généré au fil de l'eau, outils, validations).

### 3.2 Exemple : relance de devis

*Exemple illustratif, pour montrer les mécanismes ensemble.*

L'artisan écrit : « Relance M. Dupont pour le devis 2026-042. »

1. L'orchestrateur appelle l'outil Python `chercher_devis`. Le devis revient en JSON ; s'il est volumineux, il est déporté dans le stockage d'artefacts et l'orchestrateur n'en voit qu'un aperçu (#16).
2. L'orchestrateur appelle le rôle `rediger_relance` (modèle moins cher) en lui passant une **référence** au devis plutôt qu'une recopie (#12). Le rôle reçoit aussi la demande originale de l'artisan, mot pour mot.
3. La sortie du rôle passe son contrat (JSON `objet` + `corps`), puis le juge vérifie qu'aucun montant ni délai n'a été inventé. En cas de refus, le rôle corrige dans sa propre conversation (#20).
4. L'orchestrateur appelle `envoyer_email`, un outil à effet de bord qui exige une approbation. Le run passe en pause (#17).
5. L'artisan valide depuis son application. Le run reprend, éventuellement sur un autre worker (#27), et l'e-mail part avec une clé d'idempotence (#18).
6. L'orchestrateur confirme l'envoi. Le journal contient toute la chronologie : appels, coûts, validations, qui a approuvé et quand.

### 3.3 Conversation

- Avec un identifiant de session, chaque run relit l'historique de la session et y ajoute ses échanges.
- L'historique garde sa structure (appels d'outils compris), indépendamment du fournisseur du modèle.
- Quand il devient long, il est résumé en tâche de fond après le run, sans latence pour l'utilisateur (#23). Les identifiants, montants et dates sont conservés tels quels et vérifiés.
- Une session peut être listée, exportée ou supprimée (RGPD, F7).

### 3.4 Validation humaine

- Un outil déclare s'il a des effets de bord et s'il exige une approbation ; une politique peut en exiger une selon le client, l'agent ou les arguments (#17).
- Le run se met en pause, le process peut s'arrêter. L'approbateur valide (éventuellement en modifiant les arguments), refuse (le motif est renvoyé au modèle), ou laisse expirer la demande.
- En Python, l'approbation est asynchrone par défaut ; un « approbateur en ligne » (callback) sert aux scripts et aux tests (#28).
- Une décision s'écrit dans le span de la demande qu'elle tranche, quel que soit le canal : une décision venue de l'extérieur n'a pas d'étape à elle, et les deux chemins se lisent de la même façon (4.5).
- Une approbation ne passe jamais par un outil MCP : un LLM client ne peut pas valider lui-même une action sensible (#39).
- Depuis 2.0.17, seul un utilisateur habilité tranche : un rôle à lui qui a `approve` sur l'agent et figure parmi les approbateurs de la demande (`access.approve`) ; pour son propre run, il lui faut aussi `self_approve`, et l'agent peut l'interdire à tous (`access.self_approval: false`). Exemple : Marie (assistante) lance une relance, Paul (gérant) l'approuve ; Lucie (lecture seule) est refusée (§16.4).

### 3.5 Arrière-plan et reprise

- Un run peut être soumis en arrière-plan, suivi, puis récupéré (H5). Il peut aussi être déclenché par un webhook, une planification ou une file de messages (H6).
- Après un plantage, le run reprend là où il s'était arrêté : l'état est relu depuis le journal (#3). Un outil déjà terminé n'est pas relancé ; un outil interrompu n'est relancé que s'il est sans risque (#18, #26).

### 3.6 Suivi et rejeu

- Chaque run se lit comme un arbre : run → étapes → appels modèle, outils, validations, sous-agents, avec durées, statuts et coûts (K1).
- L'interface de suivi peut lister et filtrer les runs, afficher la chronologie des états et le temps passé dans chacun (#3, #32).
- Un run peut être rejoué à l'identique (sans appel LLM) pour diagnostiquer, ou en variante (autre modèle, autre prompt) pour comparer (#31).

## 4. Capacités

| Domaine | Ce que loom-ia permet | Fonctions |
|---|---|---|
| Exécution | Lancer, streamer, annuler un run ; timeout global ; réponse structurée ; contexte de l'appelant ; plusieurs agents par instance | A1–A9 |
| Modèles | Anthropic, OpenAI et compatibles (Together, vLLM, Ollama, MiniMax) ; retry, secours, cache, streaming, capacités déclarées | B1–B9 |
| Rôles | LLM délégués, rôle terminal, rôle vision, sous-agents | C1–C6 |
| Outils | Python, MCP, sandbox ; validation, timeout, déport, approbation, idempotence | D1–D11 |
| Fiabilité | Contrats de sortie, réparation, juge, politiques d'échec | E1–E6 |
| Sessions | Historique structuré, compaction, backends, RGPD, mémoire long terme en outil | F1–F7 |
| Artefacts | Pièces jointes validées, stockage par référence, fichiers produits | G1–G3 |
| Exécution durable | Sauvegarde continue, reprise, validation humaine, arrière-plan, déclencheurs | H1–H6 |
| Streaming | Événements typés en direct, en Python et en SSE, compatible voix | I1–I3 |
| Coûts | Tokens, coûts, ventilation, plafonds, rapport | J1–J5 |
| Observabilité | Traces hiérarchiques, schéma versionné, masquage, exports, API de lecture, rejeu | K1–K7 |
| Multi-clients | Isolation, secrets, quotas | L1–L3 |
| Configuration | YAML validé, construction en Python, profils, contrôles de cohérence | M1–M5 |
| Accès | Python, HTTP REST, MCP, CLI, clés API ; utilisateurs, rôles d'accès et matrice des droits | N1–N7 |
| Qualité | Évals, faux modèles et outils, non-régression par traces | O1–O3 |

## 5. Points d'accès

Les trois points d'accès passent par le même registre d'agents et le même moteur (#40).

| Point d'accès | Pour qui | Particularités |
|---|---|---|
| **API Python** | Un projet Python qui intègre loom-ia | Outils Python disponibles, streaming par itérateur, approbateur en ligne possible |
| **HTTP REST** | Une application, un front, un autre service | Runs synchrones ou en arrière-plan, streaming SSE, approbation et annulation, lecture des sessions et des traces |
| **MCP** | Claude Desktop, Claude Code, un autre agent | Chaque agent est un outil MCP ; runs courts ; progression plutôt que flux complet |

L'API HTTP peut tourner seule ou être montée dans un projet FastAPI existant, qui garde alors ses propres outils Python (§18).

## 6. Multi-clients

- Un client est toujours présent ; en mode librairie, c'est `default`, implicite (#33).
- Chaque client a son espace : sessions, traces, budgets, secrets, identifiants MCP, artefacts (#34).
- Un client peut surcharger une liste fermée de réglages : agents et outils autorisés, correspondance des modèles, budgets et quotas, politiques d'approbation, secrets. Les prompts ne sont pas surchargeables ; seules des variables injectées le sont.
- Les clients sont définis dans la config en V2 ; une API d'administration viendra plus tard.

**Réalisation (phase 5.1a)** (détails : `fonctions.md`, points 33 et 34) : section `tenants` ; **sans elle, seul `default` existe, avec elle la liste est fermée** et un client inconnu est refusé. Surcharges réalisées : `agents`, `tools_deny`, `models`, `approvals`, `secrets`, `variables`, `storage`. La correspondance des modèles porte sur la **définition** du modèle, donc elle vaut partout à la fois, et la config d'un client repasse les contrôles de cohérence. Un agent est monté par client. `TenantRouter` choisit le journal et les artefacts d'un client qui déclare son propre `storage`. Budgets et quotas par client : 5.1b.

**Réalisation (phase 5.1b)** (détails : `fonctions.md`, point 34) : `budgets.tenant` (`max_cost_per_day`, `max_tokens_per_day`, et leurs équivalents par mois) et `quotas.runs_per_minute` dans la fiche d'un client, plus `rate_limit` sur une clé d'API. Le budget d'un client est lu **une fois, au lancement du run** — une enveloppe épuisée dit « reviens demain », pas « réponds vite » — et un run refusé n'écrit rien. Le quota et le débit d'une clé sont des fenêtres **glissantes** d'une minute ; les budgets, des fenêtres **calendaires** en UTC.

---

# Partie II — Vue technique

## 7. Architecture

### 7.1 Couches

```
Accès          API Python · HTTP REST · MCP · CLI
Application    Agents · Runner · Sessions · Tenancy · Replay/Evals
Moteur         AgentLoop · ToolExecutor · Roles · Guards · Hooks
Noyau          Modèle de domaine · Ports · Événements
Adaptateurs    Providers · MCP · Stores · Sinks · Queue · Sandbox
Transverse     Config/Builder · Kit de test
```

- Une couche ne dépend que des couches du dessous.
- Les adaptateurs implémentent les ports du noyau ; le noyau et le moteur n'importent jamais un adaptateur ni un SDK.
- Ces règles sont vérifiées en CI par `import-linter` (#41).

### 7.2 Composants

| # | Composant | Responsabilité | Fonctions |
|---|---|---|---|
| 1 | `core.model` | Messages et blocs de contenu, pièces jointes, `RunState`, `Usage`, événements typés | B2, H1, K2, I1 |
| 2 | `core.ports` | Interfaces vers l'extérieur (§7.3) | — |
| 3 | `models` | Adaptateurs par SDK, erreurs, retry, secours, disjoncteur, cache, réglages, fenêtre de contexte, streaming, capacités | B1, B3–B9, I3 |
| 4 | `tools` | Contrat d'outil, `ToolOutput`, outils Python et MCP, `artifact_read`, sandbox, sélection des outils | D1–D3, D7–D9, F6 |
| 5 | `engine.executor` | Exécution des outils : parallélisme, `$ref`, validation, timeout, déport, approbation, idempotence, reprise | A3, D4–D6, D10, D11 |
| 6 | `engine.roles` | Rôles délégués, sous-agents, terminal, vision, `main` ; contexte déclaré, `input_template` | C1–C6 |
| 7 | `engine.loop` | `apply` / `step` / `drive`, arrêts, réponse forcée, réponse structurée | A2, A4, A7 |
| 8 | `engine.hooks` | Points d'accroche, décisions typées, composition, garde-fous | E5, J4, H4, D10 |
| 9 | `guards` | Contrats, normalisation, réparation, juge, politique d'échec, juge corrélé | E1–E6 |
| 10 | `usage` | Ledger (projection du journal), tarifs, ventilation, plafonds, rapport | J1–J5 |
| 11 | `sessions` | Projection de l'historique, snapshots, compaction, nettoyage, RGPD | F1–F5, F7 |
| 12 | `artifacts` | Validation des entrées, stockage par URI, fichiers produits | G1–G3 |
| 13 | `agents` | `AgentSpec`, `AgentRegistry` | A9 |
| 14 | `runtime` | Cycle de vie des runs : lancement, streaming, annulation, timeout, pause et reprise, approbations, arrière-plan, déclencheurs, planification de la compaction | A1, A5, A6, A8, H2–H6 |
| 15 | `telemetry` | Bus, traces, `run_summaries`, niveaux de capture, masquage, exports, `EventQuery`, logs | I1, K1, K3–K5, K7 |
| 16 | `replay` | Rejeu identique ou en variante, détection de divergence, évals, non-régression | K6, O1, O3 |
| 17 | `tenancy` | Contexte client, surcharges, secrets, quotas, `TenantRouter` | L1–L3 |
| 18 | `config` | Schéma Pydantic, chargement YAML, JSON Schema, profils, contrôles de cohérence, Builder | M1–M5 |
| 19 | `access` | API Python, HTTP REST (FastAPI, SSE), MCP (stdio, HTTP), authentification, CLI | N1–N5, I2 |
| 20 | `testing` | Faux modèles et faux outils | O2 |

### 7.3 Ports et adaptateurs

| Port | Rôle | Adaptateurs prévus |
|---|---|---|
| `ModelClient` | Appeler un modèle en streaming | `anthropic` ; `openai` (`chat`, `responses`) |
| `ToolSource` | Fournir des outils | Fonctions Python, client MCP, paquets installés par points d'entrée `loom_ia.tools` (6.4b), dont la sandbox Firecracker que loom-ia déclare lui-même (`forge`, 6.4c) |
| `EventStore` | Écrire et interroger le journal | Mémoire, JSONL, SQLite, Postgres (Firestore : non réalisé) |
| `ArtifactStore` | Stocker les fichiers hors journal | Fichier local (GCS : non réalisé) |
| `EventSink` | Exporter les événements | OpenTelemetry, logs |
| `EventBus` | Notifier entre workers (nouvelles d'écriture, pas d'événements) | Mémoire (défaut), Postgres `LISTEN/NOTIFY`, Redis |
| `IdempotencyStore` | Mémoriser les résultats par clé d'idempotence | Journal (défaut), mémoire, SQLite, Postgres, Redis (§9.5) ; Firestore : non réalisé |
| `SecretProvider` | Lire les secrets | Variables d'environnement, gestionnaire de secrets |
| `TaskQueue` | Exécuter des jobs en arrière-plan | asyncio (défaut), RabbitMQ |

Les adaptateurs sont chargés à la demande. Si l'extra correspondant n'est pas installé, la validation de la config échoue au démarrage avec l'extra à installer (#41).

## 8. Modèle de domaine

Tous les types du domaine sont des modèles **Pydantic** (#6) : ils se sérialisent dans le journal et en HTTP, et produisent le JSON Schema.

### 8.1 Messages et blocs de contenu

Un message a un rôle et une liste de blocs typés :

| Bloc | Contenu |
|---|---|
| Texte | Texte brut |
| Image, fichier | **Référence** vers le stockage d'artefacts, jamais les octets |
| Appel d'outil | `call_id`, nom, arguments |
| Résultat d'outil | `ToolOutput` (§9.5) |
| `Reasoning` | Raisonnement du modèle, neutre vis-à-vis du fournisseur (#7) |

**`provider_meta`** (#8) : sur chaque bloc, un dictionnaire `provider → Meta`, où chaque `Meta` est un modèle Pydantic typé (par exemple `AnthropicMeta(signature, redacted_data)`, `OpenAIMeta(item_id, encrypted_content)`). L'adaptateur remplit sa propre entrée à la lecture d'une réponse et la relit pour construire la requête suivante ; il ignore celles des autres fournisseurs.

**Notions communes à tous les fournisseurs :** elles restent neutres dans le noyau, par exemple `cache_breakpoint`, que chaque adaptateur traduit.

### 8.2 RunState

```
RunState
  run_id, root_run_id, parent_run_id, parent_call_id, depth
  agent, status, step, messages, pending_calls, usage, budget, context, models
```

- `status` suit la machine à états (§9.1).
- `pending_calls` : appels d'outils en cours, avec leur éventuel run enfant.
- Les compteurs de tentatives (`Retry`) vivent dans l'état (#2).
- `models` : modèle courant de chaque emplacement qui a basculé vers un secours (adhérence, §10.3).
- Le `RunState` ne contient que des données sérialisables ; modèles, outils, stores et hooks sont passés à part, dans le `RunContext` (#3).
- Il n'est jamais stocké comme tel : c'est la projection des événements de son `run_id` (#24).

### 8.3 Événements

**Enveloppe commune** (#22) :

```
Event
  event_id (UUIDv7, triable)   seq   ts   schema_version
  tenant_id  session_id  run_id  root_run_id  span_id  parent_span_id
  type       ex. "tool.completed"
  category   run | message | model | tool | guard | policy | approval | artifact | session | circuit
  status     ok | warning | error
  agent  role                (si applicable)
  facets     champs de recherche remontés par le payload
  payload    typé selon `type`
```

- Nommage : `<catégorie>.<action au passé>`.
- `event_id` utilise `uuid.uuid7()` de la stdlib Python 3.14 (#43).

**Catalogue des événements durables :**

| Type | Champs principaux |
|---|---|
| `run.started` | agent, kind (`normal`, `compaction`), triggered_by, entrée (réf.), contexte, `judges` (`auto`, `force`, `skip`), `budget` (part reçue du parent), `state` (state de session posé par l'application, omis s'il est vide ; 2.0.6) |
| `message.user` | blocs de contenu ; `kind` (`request`, `repair`), politique et `tools` d'une réparation |
| `model.responded` | model_id, fournisseur, blocs, usage, coût, stop_reason, latence, tentatives, request_hash, `request_parts` (empreintes par partie, 6.2a), call_id (rôle délégué), `judge` (appel d'un juge) |
| `model.retried` | tentative, type d'erreur, délai, call_id (rôle délégué) |
| `model.exchanged` | en opt-in (6.1b) : tentative, méthode, adresse, statut HTTP, durée, en-têtes et corps de la requête et de la réponse (secrets et octets de fichier retirés, corps bornés), tailles et empreintes, `synthetic` (modèle simulé), call_id, judge |
| `model.fell_back` | emplacement (`main`, rôle, `judge:<nom>`), ancien modèle, nouveau modèle, motif (type d'erreur ou `circuit_open`), erreur, call_id, judge |
| `circuit.opened` | cible (`model`, `mcp`), modèle ou serveur, échecs de suite, pause, dernière erreur |
| `idempotency.recorded` | clé, call_id, résultat |
| `idempotency.reused` | clé, call_id, outil |
| `tool.called` | tool_name, tool_kind, call_id, arguments, refs, child_run_id (sous-agent) |
| `tool.completed` | tool_name, call_id, is_error, sortie (blocs, références de fichiers, aperçu et référence si déportée ; `state` et `state_refused`, écritures du state de session posées et refusées, omis s'ils sont vides, 2.0.6), latence, taille, consommation d'un sous-agent (usage, coût) ; facette `offloaded` |
| `tool.source_unavailable` | source (serveur MCP), erreur, required |
| `guard.checked` | guard, cible (`output`, `role:<nom>`, `tool:<nom>`), outcome (`passed`, `failed`, `skipped`), motif, tentative, normalized, resolution, politique, call_id |
| `judge.evaluated` | juge, cible, modèle juge, notes par critère (note, seuil, bloquant, motif), `passed`, `blocked`, tentative, politique, call_id |
| `budget.exceeded` | portée (`run`, `session`), limite (`max_cost`, `max_tokens`, `max_calls`), plafond, consommation, action (`warn`, `stop`), politique |
| `policy.decided` | politique, point, décision, motif, call_id, tentative et `tools` (`Retry`), arguments ou réponse remplacés, `error` |
| `approval.requested` / `.granted` / `.rejected` / `.expired` | tool_name, call_id, arguments, auteur, motif, expire_at ; depuis 2.0.17, la demande fige `approvers` (rôles d'accès qui peuvent trancher, écrit si l'agent en liste) et `self_approval` (écrit s'il vaut `false`), et la décision porte `by` (utilisateur), `via` (passerelle), `roles` (rôles qui l'ont permise) et `self_approved` — chacun absent quand il ne dit rien ; `scope` n'est plus écrit, il se lit dans les anciens journaux |
| `artifact.stored` | uri, type MIME, taille, nom, origine (`attachment`, `tool_output`, `offload`), call_id |
| `session.snapshot` | historique matérialisé, up_to_seq, messages, tokens estimés |
| `session.compacted` | résumé, up_to_seq, tours gardés, tokens avant/après, coût, fidélité |
| `session.trimmed` | up_to_seq, messages retirés, motif |
| `step.started` / `.completed` | step_no, état, effet, durée, statut |
| `run.transitioned` | from, to, step_no, cause |
| `run.cancelled` | motif, auteur (et `via` depuis 2.0.17), itérations, usage, coût |
| `run.transitioned` avec `to_state=paused`, puis `running` | pause et reprise : il n'y a pas de type `run.paused` ni `run.resumed` |
| `run.claimed` | worker_id, lease_until |
| `run.completed` / `.failed` / `.cancelled` | itérations, usage total, coût total, erreur ; `data` et `unverified` (réponse finale) |

**Événements éphémères** (publiés sur le bus, jamais écrits) : `model.delta` (texte, raisonnement, arguments partiels) et `model.delta.reset` (effacer le texte partiel après une relance).

**Facettes :** chaque classe d'événement déclare ses champs filtrables (`tool_name`, `model_id`, `is_error`, `cost`, `latency_ms`, `tokens`…). Ils sont copiés dans `facets`, et les adaptateurs les indexent sans connaître les payloads : ajouter un type d'événement ne demande aucun changement de stockage.

**Évolution du schéma :** ajouter un champ optionnel ne change pas la version : un code plus ancien ignore à la lecture les champs qu'il ne connaît pas (l'écriture reste stricte). Une modification incompatible crée une nouvelle `schema_version` (aujourd'hui refusée à la lecture) ; le convertisseur n'est écrit qu'avec la première. Un **type** d'événement nouveau, lui, n'est pas toléré : un code plus ancien ne lit pas un journal qui en contient (`JournalCorrupted`), même si le reste lui est connu. C'est le cas des `question.*` de `loom.ask` (2.0.15) : seules les sessions où une question a été posée sont concernées. Le JSON Schema généré depuis Pydantic donne les types TypeScript de l'interface (K2) ; il est publié **ouvert** (sans `additionalProperties: false`), pour qu'un validateur suive la même règle.

## 9. Moteur d'exécution

### 9.1 Machine à états

```
            ┌──────────────── tool results ────────────────┐
            ▼                                              │
  ┌─▶ READY_FOR_MODEL ── model.responded ──▶ AWAITING_TOOLS ┤
  │         │ (pas d'outil)                    │  │          │
  │         ▼                                  │  └─ sous-agent ─▶ WAITING_CHILD
  │     COMPLETED ◀── outil terminal ──────────┘
  │         ▲                                  │
  │         │                          approbation requise
  │     FINALIZING  ◀── budget / max_iter      ▼
  │   (réponse forcée,                       PAUSED ── approval.granted ──┐
  │    sans outils)                                                        │
  └────────────────────────────────────────────────────────────────────────┘
                     (+ FAILED, CANCELLED depuis tout état)
```

| État | Effet exécuté par `step` |
|---|---|
| `READY_FOR_MODEL` | Appel du modèle orchestrateur |
| `AWAITING_TOOLS` | Exécution du lot d'appels d'outils en attente |
| `WAITING_CHILD` | Attente d'un sous-agent en pause |
| `PAUSED` | Aucun : le run attend une décision externe |
| `FINALIZING` | Réponse forcée sans outils (`tool_choice: none`) |
| `COMPLETED`, `FAILED`, `CANCELLED` | États terminaux |

### 9.2 `apply`, `step`, `drive`

```
apply(state, event) -> RunState               # pure, aucune I/O
step(state, deps)   -> AsyncIterator[Event]   # exécute UN effet, émet des événements
drive(run_id, deps):                          # le pilote
    state = fold(apply, store.read(run_id))
    while state.status est actionnable:
        async for ev in step(state, deps):
            await store.append(ev)            # écrit au fil de l'eau
            state = apply(state, ev)
```

**Règles :**

1. `RunState` ne contient que des données ; les dépendances passent par `deps` (`RunContext`).
2. `apply` ne décide rien : il enregistre des faits. Les décisions sont prises dans `step` et exprimées par des événements.
3. Les hooks s'exécutent dans `step`, autour de l'effet ; leurs décisions deviennent des événements.

**Conséquences :**

- Reprise : l'état est reconstruit depuis le journal ; seuls les appels sans `tool.completed` sont examinés (§9.5).
- Pause : `PAUSED` n'exécute rien ; un `approval.granted` relance `drive`.
- Annulation et timeout : le délai est contrôlé avant chaque étape et borne celle qui commence ; l'annulation vient de `Loom.cancel`, seule à écrire `run.cancelled` — un run seulement interrompu ne laisse rien et reste reprenable (4.2a). Un arrêt écrit par un autre process que celui qui pilote se voit à la prochaine écriture du pilote : l'écrivain de session, refusé, y lit la clôture et lève `RunMoved` au lieu de réécrire, et le pilote s'arrête sur l'état du journal ; un arrêt arrivé après la fin rend « déjà fini » (6.4, défaut trouvé en 6.3c : le run arrêté ailleurs allait au bout). Contrat de l'appelant : `run()`, `stream()` et `resume()` rendent le run `CANCELLED` quand c'est `Loom.cancel` qui l'a arrêté, et non `CancelledError` ; celui-ci reste réservé à l'annulation de la tâche appelante (`task.cancel()`, délai), qui laisse le run reprenable. Si l'arrêt n'a pas pu clore le run, l'interruption se propage. Un `TimeoutError` étranger à l'échéance du run remonte à l'appelant au lieu de clore le run en `failed/timeout`.
- Arrière-plan : n'importe quel worker peut reprendre `drive(run_id)`.
- Tests : `apply` se teste sans rien simuler, `step` avec un faux modèle.

### 9.3 Suivi des transitions

`drive` écrit `step.started`, `step.completed` et `run.transitioned` (#3) :

- **Plantage :** un `step.started` sans `step.completed` désigne l'effet interrompu ; le dernier `run.transitioned` donne le dernier état sûr.
- **Rejeu :** l'état recalculé est comparé aux transitions enregistrées ; tout écart est signalé comme une divergence.
- **Observabilité :** chronologie des états, temps passé par état, recherche par état (par exemple, les runs en `PAUSED` depuis plus de 24 h).
- **Logs :** chaque transition produit aussi une ligne de log corrélée par `run_id` et `span_id`.

### 9.4 Politiques (hooks)

**Politiques et abonnés** (#1) : une politique décide, dans le flux de `step` ; un abonné observe les événements sur le bus et ne peut pas influencer le run. Budget, contrats, juge, approbation et sélection d'outils sont des politiques ; ledger en direct, SSE, exports et logs sont des abonnés.

**Points d'accroche :**

| Point | Exemples |
|---|---|
| `before_model` | Budget, contexte injecté, filtrage des outils |
| `after_model` | Contrat sur la réponse finale |
| `before_tool` | Approbation, droits du client, validation des arguments |
| `after_tool` | Contrat ou juge d'un rôle, déport des gros résultats |
| `on_output` | Juge sur la réponse finale |

**Décisions** (#2) :

```
Decision = Continue
         | Replace(value)        # valeur du même type que l'entrée
         | Retry(feedback)       # rejouer avec un diagnostic (réparation)
         | Deny(reason)          # outil refusé → résultat d'erreur pour le modèle
         | Pause(reason)         # → PAUSED (approbation)
         | Stop(reason)          # → FINALIZING (budget)
         | Fail(error)           # → FAILED
```

| Point | Continue | Replace | Retry | Deny | Pause | Stop | Fail |
|---|---|---|---|---|---|---|---|
| `before_model` | ✓ | requête | | | | ✓ | ✓ |
| `after_model` | ✓ | | ✓ | | | ✓ | ✓ |
| `before_tool` | ✓ | arguments | | ✓ | ✓ | | ✓ |
| `after_tool` | ✓ | résultat | ✓ | | | | ✓ |
| `on_output` | ✓ | réponse | ✓ | | | | ✓ |

- Une décision non autorisée à un point est une erreur de config détectée au démarrage.
- Les hooks s'exécutent dans l'ordre déclaré ; `Replace` transmet la valeur au suivant ; toute autre décision que `Continue` ou `Replace` arrête la chaîne.
- Toute décision autre que `Continue` écrit `policy.decided`. Au rejeu, les hooks sont réévalués dans les deux modes (réalisé ainsi en 6.2a, et non « décisions réutilisées » en mode identique comme prévu d'abord) : à l'identique, leurs entrées étant celles du journal, ils redonnent les mêmes décisions, et une politique qui a changé se voit.
- `Retry` est borné (`max_attempts`) ; chaque hook a un timeout ; en cas d'exception, le comportement est configurable par hook (bloquer par défaut pour le budget et l'approbation) ; les hooks sont asynchrones et déterministes pour un état donné.

**Réalisation (phase 3.1)** (détails : `fonctions.md`, point 2) :

- Une politique est une fonction décorée par `@policy(points, decisions)` (`loom_ia.policies`) ; elle reçoit le sujet du point (`BeforeModel`, `AfterModel`, `BeforeTool`, `AfterTool`, `OnOutput`) et son `PolicyContext` (nom, `params`, réparations déjà demandées). Port `Policy` dans le noyau ; exécution de la chaîne dans `engine/hooks.py`.
- `before_model` s'exécute dans l'étape d'appel du modèle ; `after_model` et `on_output` au moment de décider la suite d'une réponse (réévalués à la reprise tant que leur décision n'est pas appliquée) ; `before_tool` et `after_tool` dans l'exécuteur.
- `Retry` à `after_model` et `on_output` : réparation par l'orchestrateur (diagnostic en `message.user` de `kind: repair`, exclu de l'historique de session avec la réponse refusée) ; à `after_tool`, un rôle est réparé par son propre modèle (depuis 3.2, §9.7) et le résultat d'un outil revient à l'orchestrateur en erreur avec le diagnostic. `Pause` est refusée au démarrage jusqu'en J4.3.
- Défauts : délai 5 s, `on_error: block`, `max_attempts: 1` (par run à `after_model` et `on_output`, par appel à `after_tool`). Politiques fournies : `loom.require_tool` (`tool_choice: required` tant qu'aucun outil n'a été appelé, jamais en `FINALIZING`) ; `loom.contract` (contrats de sortie, 3.2, §9.7) ; `loom.judge.<nom>` (juges, 3.3, §9.7) ; `loom.budget` (budgets, 3.4, §15).

### 9.5 Outils

**Déclaration d'un outil :** nom, description, schéma d'entrée, et capacités :

| Déclaration | Valeurs |
|---|---|
| `side_effects` | `none`, `reversible`, `irreversible` |
| `approval` | `never` (défaut), `always`, `policy` |
| `idempotent` | `true`, `false` |
| Capacités | Par exemple le besoin de pièces jointes (remplace le `getattr(vision)` de V1) |

**Résultat** (#15) :

```
ToolOutput
  blocks      Text | Json | ArtifactRef           # ce que voit le modèle
  data        JSON structuré optionnel            # pour $ref, A7, l'interface
  is_error    bool
  artifacts   références produites (G3)
  offloaded   référence du contenu complet, s'il a été déporté (#16)
  state       écritures du state de la session : clé → valeur, null efface (F8, 2.0.6)
  state_refused   écritures refusées, une ligne par clé ; lues par le modèle à la suite du résultat
```

`state` et `state_refused` sont omis quand ils sont vides : un résultat sans state se sérialise comme avant, et les empreintes des requêtes ne changent pas.

- Outils Python : une `str` donne `Text` ; `dict`, `list` ou modèle Pydantic donnent `Json` ; une `Image` est stockée et renvoyée en `ArtifactRef` ; un `ToolOutput` explicite donne le contrôle total.
- Une exception donne `is_error` ; une `ToolError(message)` porte un message exploitable par le modèle.
- MCP : `text` et `structuredContent` se traduisent directement ; `image`, `audio` et les ressources binaires sont stockés comme artefacts ; un lien de ressource reste une mention.
- Un outil rend ses fichiers en octets (bloc `InlineData`, jamais journalisé) : le moteur les range dans le stockage d'artefacts (`artifact.stored`, avant le `tool.completed`) et les remplace par leur référence. Sans stockage, le modèle reçoit une mention.
- Capacité du modèle `tool_result_media` : si le modèle n'accepte pas d'image dans un résultat d'outil, l'image part dans un message utilisateur placé après les résultats du tour, et le résultat la mentionne.

**Chaîne d'exécution d'un appel :**

1. Résolution des références `{"$ref": "result:<n>"}` dans les arguments (#12) ; pour un rôle, contrôle de son contexte déclaré.
2. Validation des arguments par le schéma ; en cas d'erreur, résultat d'erreur actionnable pour le modèle (D4).
3. Politiques `before_tool` : droits, approbation (`Pause`), refus (`Deny`).
4. Exécution avec timeout, et la clé d'idempotence `hash(run_id, call_id)` dans le `ToolContext` (#18).
5. Fichiers rangés, puis déport si le résultat dépasse le seuil de l'outil (#16, `offload_over`, en caractères de ce que verrait le modèle, 50 000 par défaut) : contenu complet dans le stockage d'artefacts (`data` en JSON s'il existe, sinon le texte), aperçu pour le modèle (début du texte, ou structure du JSON), facette `offloaded`. Un outil intégré `artifact_read(ref, offset, limit)` est exposé seulement si un déport a eu lieu dans le run ; `$ref` et `tool_results` transmettent le contenu complet. Ni un outil terminal ni `artifact_read` ne sont déportés. La troncature simple ne sert que sans stockage d'artefacts.
6. Politiques `after_tool`.

**Lot parallèle, ordonné par les effets (2.0.20) :** les appels d'un tour partent par segments, dans l'ordre de la réponse. Les appels sans effet qui se suivent partent ensemble ; un appel à effet (évaluation de l'appel, sinon `side_effects`) part seul, quand tout ce qui le précède est soldé. Le `tool.called` d'un segment s'écrit juste avant son lancement : un appel pas encore parti n'en a pas, et la reprise le lance comme un appel neuf. Chaque résultat est écrit dès qu'il arrive. Dans la requête suivante, les résultats du tour suivent l'ordre des appels, pas leur ordre d'arrivée : la requête ne dépend pas des durées des outils. Un appel qui attend une approbation retient ceux qui le suivent (tous s'il a un effet, les appels à effet sinon) ; ceux qui exigent eux-mêmes une approbation la demandent dans la même pause ; les appels d'avant s'exécutent, puis le run passe en `PAUSED`. La chaîne s'arrête aussi sur un sous-agent en pause, un effet inconnu qu'un humain tranchera, et une politique `after_tool` qui fait échouer le run. `execution.tools.order: free` (racine ou agent) rend le lot entièrement parallèle. Analyse : `docs/moteur-ordre-des-appels-analyse.md`.

**State de la session** (F8, 2.0.6 ; détails : `fonctions.md`, point 51) : un outil lit le state tel qu'au **début de son lot** (`ToolContext.state`, en lecture seule, une copie par appel : les clés que l'agent déclare, valeurs par défaut comprises ; vide dans un sous-run). Sur un résultat **réussi**, après les politiques `after_tool` et avant ses fichiers et son déport, le moteur pose les écritures de l'appel : celles des sources `from` des clés qui désignent l'outil (`path` dans les données du résultat, ou `value` fixe), puis celles que l'outil a écrites lui-même (`ToolOutput.state`), qui l'emportent sur une même clé. Chaque écriture est contrôlée — clé déclarée, schéma, taille de la valeur et du state de la session, la limite totale se comptant sur le lot dans l'ordre des appels, sur ce que la session gardera (2.0.9) ; une écriture refusée n'est pas posée, le résultat reste un succès et le refus va dans `state_refused`. Un résultat en erreur ne pose rien. Les écritures sont retirées du résultat que lit le modèle et rangées par la projection dans l'**ordre des appels** : deux outils d'un lot qui écrivent la même clé sont départagés par la réponse du modèle, pas par leurs durées. Au rejeu, un résultat lu au journal garde le state que le journal a retenu ; une doublure le reçoit comme l'outil (§14.3).

**Approbation** (#17) : une politique peut exiger une approbation sur n'importe quel outil, mais ne peut la lever que si l'outil n'est pas en `always` (seule la config admin le peut). Déroulé :

```
Pause → approval.requested (outil, arguments, motif, approbateurs figés, expire_at)
      → approval.granted  (arguments éventuellement modifiés → Replace)
      | approval.rejected (→ Deny : motif renvoyé au modèle)
      | approval.expired  (→ Deny ou Fail, configurable)
```

Réalisation (phase 4.3a) : la demande est écrite **après** le reste du lot —
une décision qui arriverait pendant qu'il tourne se ferait refuser sa reprise
par la concession —, et `drive`, en laissant le run en pause, rend cette
concession (une dernière `run.claimed` expirée à l'écriture) pour que la
reprise soit immédiate. `expire_at` fait foi : une demande dont la date est
passée est expirée à la reprise, qu'un travail différé ait tourné ou non ;
`expire_approval` ne fait que ramener le run à l'échéance, et comme il dort,
il ne retient ni `drain()` ni la fermeture. Un appel refusé n'est **jamais**
appelé : pas de `tool.called`, seulement un `tool.completed` en erreur.

L'identité de l'approbateur est enregistrée. Canaux : API REST (scope `approve`), elicitation MCP, API Python ; jamais un outil MCP. Depuis 2.0.17, l'exécuteur fige dans la demande les approbateurs de l'agent pour cet outil (`access.approve`) et son interdiction d'auto-approbation, et demande à un approbateur en ligne s'il prend l'appel (`takes`) avant de le lui soumettre : sinon l'appel attend en pause, dans le même lot que ceux qu'il a tranchés (§16.4).

**Reprise d'un appel interrompu** (#18, #26) :

| Cas | Traitement |
|---|---|
| `side_effects: none` ou `idempotent: true` | Réexécution |
| Effet de bord, non idempotent | Pas de réexécution à l'aveugle : erreur « état inconnu après interruption » renvoyée au modèle (défaut), ou pause pour vérification humaine |

Pour les API externes qui acceptent un en-tête `Idempotency-Key`, l'outil leur transmet la clé. Pour MCP, la clé passe dans le champ `_meta` de l'appel (convention loom-ia).

**`IdempotencyStore` et décorateur `@idempotent`** (#49) :

**Port :**

```
IdempotencyStore
  get(key)                 -> Record | None     # status, result, expires_at
  reserve(key, ttl)        -> bool              # False si la clé est déjà prise
  complete(key, result)
  release(key)                                  # échec avant tout effet de bord
```

**Décorateur `@idempotent` :** `get`, puis `reserve`, puis l'effet de bord, puis `complete`.

| État trouvé | Traitement |
|---|---|
| `completed` | Le résultat stocké est renvoyé, sans exécution |
| `in_progress` récent | Erreur « exécution en cours » |
| `in_progress` expiré (plantage entre l'effet et `complete`) | Règle du #18 : erreur « état inconnu » ou pause ; exception : `retry_unknown=True` si l'API externe dédoublonne elle-même avec `Idempotency-Key` |

**Deux portées de clé :**

- **Clé technique** `hash(run_id, call_id)` : protège la reprise d'un même appel.
- **Clé métier**, fournie par l'outil, par exemple `@idempotent(key=lambda a: f"relance:{a['devis']}")` : empêche d'envoyer deux fois la même relance, même depuis deux runs différents.

**Implémentations :**

| Implémentation | Portée | Fonctionnement |
|---|---|---|
| `journal` (défaut) | Clés techniques | Événement `idempotency.recorded` dans le journal du run ; pas de stockage supplémentaire, durable dès que le journal l'est |
| `sqlite` / `postgres` | Techniques et métier | Table `(key, tenant_id, status, result, expires_at)`, réservation par `INSERT … ON CONFLICT DO NOTHING` |
| `firestore` (non réalisé) | Techniques et métier | Un document par clé, créé dans une transaction s'il n'existe pas |
| `redis` | Métier, courte durée | `SET NX PX` |
| `memory` | Tests | Non durable |

**Règles :**

- Une clé métier exige un backend partagé (ni `journal` ni `memory`) : vérifié au démarrage.
- Chaque clé a une durée de vie (TTL) par outil et est préfixée par le client.
- Les clés sont supprimées avec le client ou la session (RGPD).

**Réalisation (phase 4.4a) :** le port, les magasins `journal` (défaut) et `memory`, le décorateur
`@idempotent` et la règle de reprise complétée. Les clés sont **techniques** — `sha256(run_id:call_id)`,
portée par `ToolContext` ; la clé métier et le magasin partagé viennent en 4.4b, et un magasin déclaré
autrement que `journal` ou `memory` est refusé au chargement.

- `@idempotent` se pose au-dessus de `@tool` : décorer, c'est déclarer (`idempotent: true`), et c'est
  le décorateur qui tient la promesse. La réservation est rendue si l'outil lève — un outil qui échoue
  est réputé n'avoir rien produit.
- Le magasin `journal` n'a pas de stockage propre : `reserve` rend toujours vrai, le `tool.called` de
  l'appel tenant lieu de réservation et la concession (#27) garantissant un seul pilote ;
  `complete` écrit `idempotency.recorded` par l'écrivain de session, **hors de la file du lot**, pour
  couvrir l'accident entre l'effet et le `tool.completed`. Cet événement a sa propre catégorie :
  rangé dans `tool`, il deviendrait la cause d'une transition alors qu'il n'est l'effet de rien.
- Un appel repris dont la reprise n'est pas sûre n'est pas relancé : l'outil déclare `on_unknown` —
  `error` (défaut) rend l'erreur au modèle, `pause` écrit une demande d'approbation et laisse un
  humain trancher, l'accord relançant l'appel.
- Fenêtre résiduelle assumée : l'effet est mémorisé après coup, donc une interruption entre l'effet
  et son enregistrement laisse l'appel rejoué le refaire. Le magasin `journal` réduit la fenêtre à
  une écriture ; il ne la supprime pas.

**Réalisation (phase 4.4b) :** la clé **métier** et le magasin partagé.

- `@idempotent(key=…)` tire la clé des arguments et la compose `client:outil:clé` (renommer un outil change ses clés, et deux outils ne partagent plus une clé ; un repli provisoire reconnaît encore l'ancienne forme, sans l'outil) : deux appels, deux runs,
  deux sessions, deux process demandent la même chose et n'en font qu'un seul effet.
- Magasin `sqlite`, sa propre base, `path` obligatoire. `reserve` tient en une seule instruction
  (`INSERT … ON CONFLICT DO UPDATE … WHERE expires_at < maintenant`) : c'est SQLite qui arbitre, et
  non un `get` suivi d'un `INSERT`, que deux workers traverseraient. C'est la date qui protège, pas
  le statut ; `get` ne rend pas un résultat hors de sa durée de vie, mais rend une réservation
  périmée, qui est la trace d'un effet d'état inconnu.
- Contrôle au chargement : un outil à clé métier exige un magasin partagé **et** durable —
  `journal` ne voit que son run, `memory` que son process.
- `on_unknown` vaut désormais pour les deux chemins : l'appel repris que le moteur refuse de
  relancer, et la réservation périmée que le magasin rend à l'outil. Une approbation accordée fait
  reprendre la réservation, donc l'appel repart une fois et une seule.

**Réalisation (2.0.20, B-2) :** un délai dépassé sur un appel à effet est, lui aussi, un état
inconnu. Python n'arrête pas un thread, un outil asynchrone est coupé à son `await`, un serveur MCP
finit ce qu'il a commencé : l'effet a pu avoir lieu, ou aura lieu. `on_unknown` s'applique comme à
la reprise, avec un texte qui dit ce qui s'est passé : le travail continue en thread, l'outil a été
arrêté en cours de route, ou le serveur MCP a été prévenu (`notifications/cancelled`). Un appel
sans effet garde « Délai dépassé ».

- Les outils synchrones tournent dans le pool de l'instance (`execution.tools.threads`, threads
  `loom-outil`, démons), et non dans celui d'asyncio, qui sert le journal JSONL et les fichiers :
  des outils bloqués n'arrêtent plus le journal ni les autres runs. `in_thread` remplace
  `asyncio.to_thread` dans les outils ; il suit le travail de l'appel.
- Tant que le travail d'un appel à effet tourne après son délai, la chaîne d'appels du tour
  l'attend, au plus `execution.tools.grace` secondes ; au-delà, les appels suivants reviennent au
  modèle sans être lancés (« Non exécuté »). Une fin tardive se dit dans les logs.
- `ToolContext.cancelled` (un `threading.Event`) se lève au délai et à l'annulation : un outil
  qui travaille par étapes le regarde, et s'arrête.
- À sa fermeture, `Loom` attend les outils encore au travail au plus `grace` secondes, en disant
  lesquels ; au-delà, le process s'arrête sans eux.
- Un outil `on_unknown: pause` avec un délai exige un journal durable, comme une approbation.

**Réalisation (phase 5.3a) :** magasin `postgres`, même instruction unique, même arbitrage par la
base. Ce qui change est la portée : deux workers sur deux machines partagent leurs clés, là où
`sqlite` demande un fichier commun. Pas de politique de lignes sur cette table — `get(key)` ne
nomme pas de client, et une politique la rendrait invisible ; le cadrage vient du préfixe de la clé
et des colonnes `tenant_id`/`session_id` (backlog #021).
- RGPD : les clés portent la session qui les a créées et partent avec elle
  (`Loom.delete_session`, `SessionDeletion.keys`). Une clé oubliée rend son effet reproductible,
  mais la trace de cet effet a disparu de toute façon.
- Un appel qui rend un effet déjà mémorisé écrit `idempotency.reused` (clé, call_id, outil), sous
  le span de l'appel : le run dit pourquoi il n'a rien fait. L'outil le signale par
  `ToolContext.on_reuse`, le moteur l'écrit — lui seul sait écrire, l'outil seul connaît sa clé.

**Serveurs MCP** (#19) :

| `scope` | Connexion | Usage |
|---|---|---|
| `shared` (défaut) | Une par process, partagée | Serveurs sans état |
| `tenant` | Une par client, avec ses identifiants | Serveurs qui détiennent des données client |
| `run` | Ouverte et fermée avec le run | Serveurs à état, sandbox |

Connexion à la première utilisation, contrôle de santé, reconnexion avec backoff et disjoncteur (3.5), fermeture après inactivité, liste d'outils en cache rafraîchie sur `tools/list_changed`. Les outils sont préfixés par leur serveur (`crm__rechercher`). La sélection des outils par run (D7) tient compte des outils propres à chaque client.

Les outils d'un serveur sont obtenus au début de chaque run (port `ToolSource`) et restent fixes jusqu'à sa fin. Un serveur injoignable est journalisé (`tool.source_unavailable`) et ses outils sont retirés du run ; avec `required: true`, le run échoue. Une connexion perdue pendant un appel n'est rejouée que pour un outil sans risque (#18). Détails de réalisation : `fonctions.md`, point 19.

**Plusieurs serveurs par agent :**

```yaml
tools:
  - python: myapp.tools:chercher_devis
  - mcp: crm
    include: [rechercher, fiche_client, envoyer_email]
  - mcp: agenda
    exclude: [supprimer_creneau]
  - mcp: documents
    alias: docs                       # préfixe plus court : docs__lire
    required: true
    tools:
      archiver: {approval: always}    # surcharge propre à cet agent
```

- Les serveurs sont déclarés une fois dans `mcp_servers` et référencés par un ou plusieurs agents.
- Préfixe systématique (`crm__rechercher`, `agenda__creneaux`) ; `alias` raccourcit le préfixe.
- `include` ou `exclude`, pas les deux ; sans filtre, tous les outils du serveur sont exposés.
- Déclarations des outils (`side_effects`, `approval`, `idempotent`), du plus faible au plus fort : annotations MCP du serveur (`readOnlyHint`, `destructiveHint`, `idempotentHint`), config globale du serveur (`mcp_servers[].tools`), référence dans l'agent. Une politique ne peut jamais lever un `approval: always`.
- Un même agent peut mélanger les portées (`shared`, `tenant`, `run`) ; chaque connexion suit la sienne.
- Démarrage indépendant : un serveur indisponible voit ses outils retirés pour le run (avec un avertissement), les autres restent utilisables ; `required: true` rend son absence bloquante.
- Contrôles au démarrage : serveur référencé mais non déclaré ; outil de `include` ou `exclude` inconnu une fois le serveur connecté (avertissement) ; deux références qui produisent le même préfixe.

### 9.6 Rôles et sous-agents

**Ce que reçoit un rôle** (#12) : ses arguments, plus le contexte qu'il déclare :

| Contexte | Contenu |
|---|---|
| `user_input` | Message original de l'utilisateur, mot pour mot |
| `attachments` | Pièces jointes du run (références) |
| `tool_results: [noms]` | Tous les résultats réussis de ces outils dans le run ; sans aucun, le rôle est refusé. `scope: session` prend, à défaut, le dernier résultat connu de la session |
| `session_summary` | Dernier résumé de compaction |
| `last_turns: N` | N derniers tours de la session (un tour = un run) |
| `caller_context` | Métadonnées de l'appelant (A8) |
| `session_state` ou `{session_state: [clés]}` | State de la session (F8, 2.0.6), entier ou certaines clés, tel qu'au début du lot : clés déclarées, valeurs par défaut comprises, JSON compact aux clés triées ; `{}` dans un sous-run. Refusé dans le contexte d'un juge |

Le message du rôle est construit par un `input_template` explicite (`{{ args.x }}`, `{{ context.y }}`, #50) ; sans template, le rôle reçoit les blocs de contexte balisés, suivis des arguments en JSON. Un template cite le state entier (`{{ context.session_state }}`) ou une clé (`{{ context.session_state.<clé> }}`, une chaîne vide si elle n'a pas de valeur) ; sans template, la section `<session_state>` s'explique par une consigne ajoutée au prompt système du rôle, avec ce que désigne chaque clé.

**Appel d'un rôle :** un seul appel de modèle, sans historique ni outils, journalisé dans le run de l'orchestrateur entre `tool.called` et `tool.completed` (`model.responded` avec le `call_id` de l'appel, enveloppe au nom du rôle). Une erreur du modèle ou une sortie vide deviennent un résultat d'erreur. Le délai par défaut des outils ne s'applique pas ; ceux du modèle et son retry bornent l'appel.

**Arguments d'un rôle :** sauf `additionalProperties` déclaré, les arguments non prévus par `input_schema` sont refusés, comme pour un outil Python. La description que voit l'orchestrateur liste le contexte que le rôle reçoit déjà, pour qu'il ne le transmette pas en arguments.

**Références `$ref`** (#12) : `{"$ref": "result:<n>"}` désigne le n-ième appel d'outil du run ; la même référence sérialisée en chaîne est acceptée. Un refus de schéma sur une valeur transmise par référence nomme la référence, ce qu'elle a transmis et ce que le champ attend (6.2c). Quand un rôle est proposé dans le run (un rôle vision masqué ne compte pas), chaque résultat montré à l'orchestrateur commence par sa référence (`[result:3]`), et son prompt système explique `$ref`.

**Rôle vision :** il déclare le contexte `attachments` et reste masqué quand le run n'a pas de pièce jointe (C4). Les images suivent le texte de son message, en références résolues à l'appel ; son modèle doit avoir la capacité `vision` (contrôlé au chargement). Un `input_template` peut citer `{{ context.attachments }}` (liste des fichiers : nom, type, taille), sans obligation.

**Outil terminal** (#13) : il n'est terminal que s'il est seul dans le tour et n'a pas échoué. Sa sortie passe par les hooks `on_output` et le réglage `stream_output`, et doit respecter le schéma de sortie de l'agent s'il en a un. En cas d'échec, le résultat revient à l'orchestrateur. Sa description reçoit automatiquement la mention « à appeler seul » ; un appel en parallèle ne déclenche pas la règle et est signalé dans les logs et par un `policy.decided` (règle du moteur `loom.terminal`, décision `continue`, statut `warning`). Dans le journal, `run.completed` référence le `tool.completed` terminal, sans duplication.

**Sous-agent** (#4) : l'outil `AgentTool` crée un `RunState` enfant, sauvegardé séparément.

- L'enfant hérite du contexte (client, utilisateur) et reçoit une part du budget du parent.
- Son historique n'entre jamais dans celui du parent : seule sa sortie finale revient, comme résultat d'outil.
- Sa consommation est ajoutée à celle du parent ; `root_run_id` permet de lire tout l'arbre.
- `depth` est limité par `max_depth`.
- Après un plantage, on reprend l'enfant au lieu de le relancer.
- Si l'enfant attend une validation, le parent passe en `WAITING_CHILD`.
- L'annulation se propage du parent vers ses enfants.
- Un enfant est éphémère par défaut, sans session propre.

Réalisation (phase 2.4) : l'orchestrateur passe un seul argument, `message` ; l'enfant écrit son run dans le journal du parent, par un écrivain de session partagé (plusieurs enfants peuvent tourner en parallèle) ; `tool.called` porte `child_run_id`, `tool.completed` la consommation de l'enfant ; `max_depth` est propre à chaque agent (défaut 1) : un sous-agent n'est proposé que si la profondeur du run appelant est inférieure au `max_depth` de son agent. `run.cancelled` arrive avec le cycle de vie des runs (J4.2). **Réalisation (phase 4.3b) :** un enfant qui se met en pause laisse son appel en suspens — pas de `tool.completed` — et son parent passe en `WAITING_CHILD`, concession rendue. Les demandes de tout l'arbre remontent dans `RunResult.pending_approvals` de la racine, et c'est sur elle qu'on approuve ; elle rejoue alors l'appel délégant, qui reprend l'enfant là où il en était.

### 9.7 Fiabilité des sorties

**Contrats** (E1) : schéma JSON, regex, longueur, sortie non vide. Applicables à n'importe quel rôle, outil, ou à la réponse finale (E5).

**Réparation** (#20) : la réparation est faite par le modèle qui a produit la sortie, dans sa propre conversation.

1. **Normalisation déterministe** d'abord : retrait des blocs de code, extraction du JSON, nettoyage des espaces (`normalized: true` dans `guard.checked`).
2. **Tour de réparation :** pour la réponse finale, l'orchestrateur repasse en `READY_FOR_MODEL` avec un message de diagnostic marqué `kind: repair`.

| Aspect | Règle |
|---|---|
| Outils pendant la réparation | `repair_tools` : `none` par défaut pour un échec de format, `allowed` pour un échec de fond |
| Sortie structurée | Schéma JSON natif si le modèle l'accepte |
| Limites | `max_attempts` ; chaque tentative compte dans les itérations et le budget |
| Épuisement | `on_failure` : `fail`, réponse marquée `unverified`, ou message de repli |
| Streaming | Rien à faire avec `after_guards` ; avec `live`, `model.delta.reset` puis la nouvelle réponse |

Les tentatives refusées restent dans le journal mais sont exclues de l'historique de session. Un appel de réparation dédié à un autre modèle n'est pas prévu en V2 ; la stratégie de réparation reste interchangeable.

**Réalisation (phase 3.2)** (détails : `fonctions.md`, point 20) :

- Le contrat (`OutputContract`) se déclare par `output` sur l'agent, un rôle, un outil Python ou un outil MCP (config du serveur ou référence dans l'agent) ; `schema_file` est lu au chargement. Un `schema_file` dont un `$ref` ne se résout pas (rien n'est jamais téléchargé) est refusé au chargement ; un `$schema` n'est accepté qu'à la racine d'un schéma. Les motifs de la config s'exécutent avec `regex`, bornés à une seconde (`REGEX_TIMEOUT`) — la boucle est bloquée jusque-là — ; le diagnostic d'un motif interdit donne sa position et sa longueur, non le texte trouvé.
- Il est appliqué par la politique fournie `loom.contract` (`loom_ia.guards`), branchée d'office en tête des politiques de l'agent : `on_output` pour la réponse finale, `after_tool` pour un rôle ou un outil. Chaque contrôle écrit un `guard.checked`, réussi ou non.
- Normalisation d'abord (sortie remplacée si elle devient conforme) ; puis réparation : l'orchestrateur pour la réponse finale (sans outils, sauf `repair.tools: allowed`), le modèle du rôle pour un rôle, à la suite de sa conversation ; un outil n'est jamais réparé. Les tentatives d'un rôle se comptent par appel.
- `on_failure` : pour la réponse finale, `fail` fait échouer le run (`guard.contract`), `unverified` la garde en marquant `run.completed`, `fallback` la remplace ; pour un rôle ou un outil, `fail` rend un résultat d'erreur à l'orchestrateur (le run continue), `unverified` garde la sortie marquée, `fallback` la remplace. Quand `fail` refuse la sortie d'un rôle ou d'un outil (contrat ou juge), le résultat d'erreur ne porte que le diagnostic : la sortie refusée n'est recopiée ni au journal ni sous les yeux du modèle.
- Avec un schéma, l'objet JSON est dans `run.completed.data` (réponse finale) ou dans le `data` du `tool.completed` terminal ; `RunResult.data` et `RunResult.unverified` côté Python. Schéma natif du fournisseur : 3.5.

**Juge** (#21) :

- Critères avec seuils, bloquants ou non.
- Un juge qui utilise le même modèle que l'évalué (chaînes de secours comprises) déclenche un avertissement, et une erreur en profil prod.
- **Déclenchement : décidé par le code, jamais par le LLM** (#21).

  ```yaml
  judge:
    model: SONNET
    when:
      sample: 0.2                               # proportion des sorties jugées
      condition: myapp.judges:montant_eleve     # prédicat Python (optionnel)
      tenants: [dupont-plomberie]               # filtres déclaratifs (optionnels)
      profiles: [prod]
  ```

  - Le juge s'exécute si toutes les clauses présentes sont vraies ; `when` absent équivaut à `always`.
  - Échantillonnage déterministe : `hash(run_id + nom du juge) < rate`. Deux juges n'échantillonnent pas les mêmes runs, et le rejeu reproduit la même décision.
  - Prédicat : `(JudgeInput) -> bool`, qui reçoit la sortie, la demande, l'agent, le rôle et le contexte de l'appelant.
  - Juge bloquant avec `sample < 1` : avertissement au démarrage, erreur en prod.
  - Forçage par l'appelant : `run(..., judges="force")` juge tout (audit, évals) ; `skip` n'est autorisé qu'en profil dev et dans les évals.
  - Un juge non déclenché écrit `guard.checked` avec `outcome: skipped` et le motif (`sampled_out`, `condition_false`, `filtered`).
  - Coût attribué au rôle `judge:<nom>`.

**Réalisation (phase 3.3)** (détails : `fonctions.md`, point 21) :

- Un juge se déclare par `judge:` sur l'agent (réponse finale) ou sur un rôle ; il devient la politique fournie `loom.judge.<nom>` (`JudgeGuard`), branchée d'office après `loom.contract` : `on_output` ou `after_tool`. Pas de juge sur un outil Python ou MCP.
- Déclenchement : choix de l'appelant (`judges` : `auto`, `force`, `skip`, écrit dans `run.started` et hérité par les sous-runs), puis `tenants`, `sample` (tirage `sha256(run_id:nom)`), `condition` (`module:attr`, reçoit un `JudgeInput`). Motifs d'un juge non déclenché : `caller_skip`, `filtered`, `sampled_out`, `condition_false`.
- Le juge voit ses critères, le contexte qu'il déclare (liste fixe des rôles), les arguments du rôle jugé et la sortie ; il rend son verdict par un outil imposé, `verdict` (`tool_choice: required`), contrôlé par un schéma. Une note par critère, entre 0 et 1 ; un critère bloquant sous son seuil fait refuser la sortie (réparation par l'auteur, puis `on_failure`), un critère non bloquant est seulement signalé.
- Journal : `model.responded` du juge (champ `judge`, rôle `judge:<nom>`, span propre), `judge.evaluated`, `guard.checked`, `policy.decided`. Son coût entre dans `run.completed` et `run.failed`, pas ses itérations. Une erreur du juge (modèle, verdict, délai) suit son `on_error`.
- Juge corrélé et juge bloquant échantillonné : avertissements au montage ; les erreurs en profil prod arrivent avec les profils (J5).

## 10. Modèles de langage

### 10.1 Définition d'un LLM

| Champ | Rôle |
|---|---|
| `id` | Identifiant utilisé par les rôles |
| `sdk` | `anthropic` ou `openai` : choisit l'adaptateur (#9) |
| `api` | Pour `sdk: openai` : `chat` (défaut) ou `responses` ; refusé avec `sdk: anthropic` |
| `base_url`, `model` | Point d'accès et modèle du fournisseur ; sans `base_url`, l'adresse officielle du fournisseur du SDK, jamais une variable d'environnement (`ANTHROPIC_BASE_URL`, `OPENAI_BASE_URL`) |
| `api_key_env` | Nom de la variable qui contient la clé |
| Réglages | `max_tokens`, `params` (fusion par bloc entier, B6) |
| Capacités | Vision, outils (`tools`, vrai par défaut), thinking, JSON natif, `image_input` (`base64`, `url`, `file_id`), taille et formats d'image, `tool_result_media`, `streaming`, fenêtre de contexte |
| Tarifs | Prix d'entrée, de sortie, de cache |
| Disjoncteur | `circuit_breaker: {failures, cooldown}` (5 échecs, 60 s par défaut ; `null` le retire), §10.3 |
| Cache | `cache: {system, tools, messages, ttl}` : points de cache, pour `sdk: anthropic` seulement (B5) |

```yaml
# Exemple indicatif
models:
  - id: M3_MAIN
    sdk: anthropic
    base_url: https://api.minimax.io/anthropic
    model: MiniMax-M3
    api_key_env: M3_API_KEY
  - id: GPT-OSS-120B
    sdk: openai
    api: chat
    base_url: https://api.together.ai/v1
    model: openai/gpt-oss-120b
    api_key_env: TOGETHER_API_KEY
```

- `api: responses` permet de renvoyer le raisonnement chiffré ; `chat` couvre les fournisseurs compatibles (Together, vLLM, Ollama).
- Les SDK sont des extras (`loom-ia[anthropic]`, `loom-ia[openai]`), importés à la demande, et n'apparaissent que dans leur adaptateur. Les variables d'environnement des SDK ne s'imposent pas au client : les en-têtes qu'elles portent (`ANTHROPIC_CUSTOM_HEADERS`, `OPENAI_ORG_ID`…) sont neutralisés à la construction, et `Authorization` est épinglé à la clé du client (en multi-clients, la clé et la facturation du process ne s'imposent jamais). Le SDK `anthropic` 2.x (loom 2.0.29) porte sa clé en `Authorization: Bearer`, comme celui d'OpenAI ; `x-api-key` n'est plus envoyé. Sa télémétrie OpenTelemetry est coupée (`open_telemetry=False`) : ni span du SDK ni `traceparent` vers le fournisseur, seuls les spans de loom existent (docs/analyse-sdk-anthropic-2.md).
- Leurs retries internes sont désactivés (`max_retries=0`) : une seule politique de retry, celle de loom-ia.
- Chaque adaptateur a des tests de contrat avec des réponses HTTP enregistrées (`httpx2.MockTransport`, passé au SDK par `http_client`).

**Réalisation (3.5b) :**

- `api: responses` : adaptateur `openai_responses.py`, sans état chez le fournisseur (`store: false`, raisonnement chiffré renvoyé sans identifiant), testé sur réponses enregistrées.
- Cache de prompt (B5) : `cache` sur un modèle `sdk: anthropic` → `cache_control` sur le prompt système, le dernier outil et le dernier bloc de la conversation, puis sur les blocs `cache_breakpoint` (au plus quatre, jamais sur un raisonnement) ; refusé avec `sdk: openai`, dont les fournisseurs cachent seuls.
- Schéma JSON natif (B9) : `ModelRequest.output_schema` pour un appel sans outils possibles (rôle ; orchestrateur en réponse forcée, en réparation sans outils ou sans outils) ; transmis si `capabilities.native_json` : `response_format` (Chat), `text.format` (Responses), `output_config.format` (Anthropic, schéma adapté par le SDK).

### 10.2 Streaming

**Port minimal** (#11) : `ModelClient.stream(request) -> AsyncIterator[ModelChunk]`. `complete()` est un utilitaire qui rassemble le flux.

**Morceaux neutres :** `TextDelta`, `ReasoningDelta`, `ToolCallStarted`, `ToolArgsDelta`, `ToolCallEnded`, `UsageDelta`, `Stopped(reason)`. Le `provider_meta` peut arriver en cours de flux. Un flux sans `Stopped` (coupé, vide) est une erreur `transient`, jamais une réponse ; un flux arrêté par `max_tokens` échoue en `model.truncated`. Non streamée, une réponse Responses `failed` ou `cancelled` lève de même (`transient` : retry, secours, disjoncteur) au lieu de finir en run réussi à réponse vide.

**Accumulation :** les deltas partent sur le bus (`model.delta`) ; la réponse complète est écrite (`model.responded`). Les arguments d'outils partiels ne sont jamais transmis aux hooks.

| Cas | Traitement |
|---|---|
| Échec après le début du flux | Appel relancé en entier ; `model.delta.reset` |
| Fournisseur sans streaming | Flux simulé d'un seul morceau (`streaming: false`) |
| Usage donné en fin de flux | Géré par l'adaptateur (par exemple `include_usage` chez OpenAI) |
| Délais | Trois timeouts : premier token, silence entre deux morceaux, total |
| Guard sur la réponse finale | `stream_output: live \| after_guards` par agent : `live` par défaut sans guard de sortie, sinon réponse en tampon envoyée après validation |

**Voix :** la voix exige `live` ; les guards d'un agent vocal doivent être légers et compatibles avec le flux, ou ne s'appliquer qu'aux outils.

**Réalisation (phase 3.2) :** sans réglage, `stream_output` vaut `after_guards` quand la réponse finale est contrôlée (contrat, juge, politique `on_output`, rôle terminal sous contrat ou jugé), `live` sinon. En `after_guards`, le texte d'une réponse qui appelle des outils part à la fin de cette réponse, et la réponse finale une fois le run clos ; en `live`, une réparation envoie d'abord un `StreamReset`. Un rôle terminal seul dans son lot diffuse ses morceaux en `live` (backlog #009).

### 10.3 Erreurs, retry et secours

| Type d'erreur | Retry sur le même modèle | Bascule vers le secours |
|---|---|---|
| `transient` (429, 5xx, timeout, réseau) | Oui, backoff et `Retry-After` | Oui, retries épuisés |
| `overloaded` | Oui | Oui, retries épuisés |
| `quota_exhausted` | Non | Oui, immédiatement |
| `context_overflow` | Non | Optionnel, vers un modèle à plus grande fenêtre |
| `auth` (401, 403) | Non | Non : erreur de config |
| `invalid_request` (400) | Non | Non : bug |
| `content_filtered` | Non | Non, par défaut |
| `truncated` (sortie coupée par `max_tokens`) | Non | Non : le run échoue |

- Chaîne de secours déclarée par rôle : `model: M3_MAIN, fallbacks: [SONNET]`, avec vérification des capacités au démarrage.
- Adhérence : un run qui a basculé reste sur le secours jusqu'à la fin.
- Disjoncteur par modèle : après N échecs, le modèle est écarté pendant T secondes pour tous les runs.
- À la bascule, le cache de prompt est perdu et le budget utilise le tarif du secours.
- Événements : `model.retried`, `model.fell_back`.

**Réalisation (3.5a) :**

- `fallbacks` sur `main`, les rôles et les juges. `ModelChain` (`engine/fallback.py`) appelle le modèle courant de l'emplacement avec ses tentatives (`ModelCall`), puis le suivant selon l'erreur ; `context_overflow` va au premier secours dont la fenêtre déclarée est plus grande. Requête du secours : identifiant, `max_tokens` et `params` du secours (ceux de l'emplacement par-dessus), sans le raisonnement d'un autre modèle ; `StreamReset` si des morceaux étaient partis.
- Adhérence : `RunState.models`, projeté des `model.fell_back` (emplacement : `main`, nom du rôle, `judge:<nom>`). La réparation d'un rôle va au modèle qui a répondu.
- Disjoncteurs (`engine/circuit.py`) : un par modèle (`model:<id>`) et par serveur MCP (`mcp:<nom>`), partagés par les runs d'une instance `Loom`. Comptent les appels ratés après leurs tentatives (`transient`, `overloaded`, `quota_exhausted`) et les connexions MCP ratées (pas un refus pendant le backoff du serveur) ; une réussite remet à zéro. Au seuil : `circuit.opened`, cible écartée pendant `cooldown`, puis un essai qui la referme ou la rouvre. Toute la fin de la chaîne écartée : erreur `unavailable`.
- Contrôles au démarrage : chaînes déclarées et sans doublon, `tools` pour un orchestrateur qui a des outils et pour un juge, `vision` pour un rôle ou un juge qui reçoit les pièces jointes, juge Anthropic avec `params.thinking` refusé. Avertissements : secours à fenêtre plus petite, juge corrélé chaînes comprises, secours sans tarif sous budget en dollars.

### 10.4 Raisonnement et images

**Raisonnement** (#7) : le `RunState` garde un bloc `Reasoning` neutre. L'adaptateur décide quoi renvoyer selon les capacités du modèle : Anthropic exige les blocs signés pendant une boucle d'outils ; l'API Responses d'OpenAI accepte le raisonnement chiffré ; d'autres API compatibles l'ignorent ou le refusent. Après une bascule de modèle, le raisonnement d'un autre fournisseur est écarté : chaque bloc porte le modèle qui l'a produit (`model_id`, posé par le moteur), et la chaîne de secours retire celui d'un autre modèle (3.5a). Réalisé en 3.5b : l'API Chat renvoie le raisonnement de la boucle d'outils en cours à un modèle déclaré `thinking: true`, dans le champ où il est arrivé (gpt-oss, backlog #015) ; l'API Responses renvoie toujours le raisonnement chiffré. Il est retiré au stockage de la session.

**Images** (#14) : le `RunState` ne garde qu'une référence. Juste avant l'appel, le moteur la résout selon les capacités du modèle : un modèle avec `vision` reçoit les octets, lus dans le stockage d'artefacts et envoyés en base64 par l'adaptateur ; un modèle sans `vision`, ou un fichier qui n'est pas une image, donne une mention textuelle (nom, type, taille). URL signée à courte durée de vie seulement si le modèle l'accepte et que la config l'autorise (RGPD), plus tard : `image_input` doit aujourd'hui contenir `base64`. Si le format (`image_formats`) ou la taille (`max_image_bytes`) ne conviennent pas : erreur explicite avant l'appel (`model.invalid_request`) pour une pièce jointe, mention qui dit pourquoi pour une image rendue par un outil (2.0.15), ou conversion par un hook (3.1). `request_hash` est calculé sur la requête avant résolution, et la fenêtre de contexte compte 1 600 tokens par image envoyée.

## 11. Journal, sessions et persistance

### 11.1 `EventStore`

Le journal fait foi (#22). Le port `EventStore` offre trois opérations :

| Opération | Rôle |
|---|---|
| `append(events, expected_seq)` | Écriture au fil de l'eau, refusée si la séquence a bougé (verrou optimiste entre deux runs d'une même session) |
| `read(…, after_seq)` | Relecture d'une session ou d'un run à partir d'une position |
| `query(EventQuery)` | Recherche par enveloppe et facettes |

```
EventQuery(tenant, session, run, types, categories, status,
           agent, role, tool_name, model_id, since, until, limit, cursor)
```

- Le client est obligatoire dans chaque requête ; une requête multi-clients exige le scope `admin` (#34).
- Exception au verrou optimiste : `session.compacted` ne couvre que des événements anciens et s'écrit sans `expected_seq` (#23).
- Les payloads ne contiennent que des références pour les images et les gros résultats.

| Backend | Usage | Indexation |
|---|---|---|
| Mémoire | Tests, runs sans pause | — |
| JSONL | Mode librairie, dev | Un fichier par session, requêtes via DuckDB |
| SQLite / Postgres | Mode service | Colonnes pour l'enveloppe et les facettes, payload en JSONB, index composés dont `(session_id, seq)` ; RLS en Postgres |
| Firestore (non réalisé) | Mode service | Sous-collection `events` par session, quelques facettes indexées |

**Réalisation (phase 4.1a)** (détails : `fonctions.md`, point 22) : le port gagne `sessions(tenant)` (un `SessionRecord` par journal : session, dernier `seq`, dernière écriture) et `delete(tenant, session)` (suppression physique, F7 et §11.5) ; `ArtifactStore` gagne `delete(tenant, session)`. Backends réalisés : mémoire, JSONL et SQLite (extra `sqlite`, `aiosqlite` : une table `events`, clé primaire `(tenant_id, session_id, seq)`, l'événement entier en JSON, les facettes à part et filtrées par `json_extract` ; contrôle de séquence et écriture dans une transaction `BEGIN IMMEDIATE`, WAL et commits synchrones). Une écriture refusée est reprise par l'écrivain de session, qui relit la position et réécrit ; deux runs d'une même session partagent leur écrivain dans l'instance.

**Réalisation (phase 5.3a)** (détails : `fonctions.md`, point 22) : backend `postgres` (extra `postgres`, `asyncpg`). Table `loom_events`, mêmes colonnes et index qu'en SQLite, facettes en `jsonb` filtrées par contenance, index GIN. Le DSN vient de la variable que `storage.events.dsn_env` nomme, jamais de la config. Contrôle de séquence et insertion sous verrou consultatif par `(tenant, session)`, clé primaire en dernier mot (`SequenceConflict`). **Sécurité au niveau des lignes** : politique sur `tenant_id = current_setting('loom.tenant_id')` — posé par transaction —, en lecture et en écriture, `FORCE` pour qu'elle vaille aussi pour le propriétaire ; le réglage absent ne laisse rien passer. **Deux rôles** : le propriétaire pose le schéma, un rôle applicatif (`role`, `loom_app` par défaut) exécute, sans `UPDATE` sur le journal — l'immuabilité devient un privilège. Schéma créé à la première requête si le rôle le peut, sinon `loom storage sql` l'imprime pour un DBA. Un journal Postgres oblige à déclarer `storage.artifacts` : il ne donne pas de dossier. **Version 3 du schéma :** colonne `ingested` (identité), le rang d'écriture que suit `after` ; l'ouverture migre une table existante, et une écriture prend un verrou consultatif par client juste avant l'insertion pour que l'ordre des rangs soit celui de la visibilité. **Délais :** `command_timeout` (60 s), `lock_timeout` (10 s, posé par transaction), `acquire_timeout` (30 s) ; un verrou attendu trop longtemps lève `JournalBusy`. Le pool se règle par la clé `pool` de `storage.events` et `storage.idempotency`, et l'idempotence compare et pose ses échéances avec `now()` de la base, non l'horloge du client.

### 11.2 Projections

```
                    ┌─▶ Historique LLM   (messages envoyés au modèle)
Journal (append) ───┼─▶ RunState         (reprise, pause, checkpoint)
                    ├─▶ Traces           (arbre de spans pour l'interface)
                    ├─▶ Usage            (tokens, coûts)
                    ├─▶ run_summaries    (liste et filtres de l'interface)
                    ├─▶ State de session (valeurs posées par l'application et les outils)
                    └─▶ Rejeu            (réponses modèle et outils enregistrées)
```

- **Historique LLM :** matérialisé en **snapshot** à la fin de chaque run ; le journal n'est relu qu'au-delà. Il repart du dernier `session.compacted`, exclut les tentatives refusées et le raisonnement.
- **Checkpoint :** chaque événement durable en est un (#25).
- **`run_summaries` :** run_id, agent, statut, durées, coût, tokens, nombre d'étapes, erreurs ; mise à jour à chaque `run.transitioned` (#32).
- **State de session (F8, 2.0.6 ; `fonctions.md`, point 51) :** `session_state(events)`, fonction pure de `core/projections/state.py`, recalculée sur **tout** le journal : ni snapshot, ni compaction, ni coupe ne la changent. Dans l'ordre du journal : le `state` du `run.started` de chaque run racine, quel que soit le sort du run ; puis, à sa clôture `run.completed`, les écritures des outils d'un run racine terminé, sans celles des appels qu'une réparation a retirés de l'historique ; en dernier, celles du run en cours, s'il est désigné. Sous-runs et runs de compaction n'y entrent pas ; `null` efface une clé ; une valeur par défaut vaut pour une clé absente sans jamais être écrite. Dans le `RunState`, `posed_state` et `state_writes` (dans l'ordre des appels) ; `state_delta` fusionne les `state_writes`.

**Snapshot et compaction ne se confondent pas :** le snapshot est une vue matérialisée sans LLM, pour lire vite ; la compaction est un résumé par LLM, pour réduire le contexte.

**Réalisation (phase 4.1a) :** le snapshot est un événement du journal, `session.snapshot`, de la nouvelle catégorie `session` : il porte l'historique matérialisé et `up_to_seq`, la position jusqu'à laquelle il le remplace. Il est écrit à la fin d'un run racine terminé d'une session nommée, et seulement si le gain le justifie : au moins `sessions.snapshot_every` événements depuis le dernier marqueur. Sa position s'arrête avant le premier événement d'un run encore en cours, hors run de compaction (§11.3). L'historique repart du dernier marqueur écrit et rejoue la suite (4.1a prenait le plus grand `up_to_seq` ; corrigé en 4.1b, §11.3) ; un lecteur qui ignore les marqueurs obtient le même historique, plus lentement. Les marqueurs sont écartés de la projection d'un run et de son arbre : ils décrivent la session, pas le run qui les écrit. La lecture du journal, elle, reste entière à chaque run : le snapshot évite le rejeu, pas l'entrée-sortie (backlog #017).

### 11.3 Compaction

La compaction ne réécrit rien : elle ajoute `session.compacted` (résumé, `up_to_seq`) (#23).

```
runtime (fin du run) ──enqueue──▶ TaskQueue ──▶ worker
                                                  │
                                       sessions.CompactionJob
                                         1. lit la projection d'historique
                                         2. runtime.run("_compaction", segment)
                                            └─ engine + models + guards (fidélité)
                                         3. append session.compacted
```

- **Déclenchement :** à `run.completed`, si l'historique dépasse `compact_over_tokens` ; le `runtime` appelle `sessions.maybe_schedule(session_id)`.
- **Exécution :** agent interne `_compaction` (pas d'outils, un appel modèle, contrôle de fidélité en `on_output`), lancé comme un run système (`kind: compaction`, `triggered_by`). Un seul job par session à la fois (clé `session_id` + `up_to_seq`). Modèle dédié `compact_model`.
- **Résumé glissant :** les `keep_last` derniers tours **terminés avec succès** restent intacts ; le reste est résumé avec le résumé précédent. Gros résultats et images sont remplacés par leur référence ; raisonnement et tentatives refusées sont exclus.
- **Fidélité :** consigne de conserver identifiants, montants, dates, noms et numéros de devis ; contrôle déterministe que les nombres, e-mails et références du segment se retrouvent dans le résumé (une nouvelle tentative, puis avertissement).
- **Filet de sécurité :** au démarrage d'un run, si l'historique dépasse `compact_hard_tokens` sans résumé disponible, `sessions.ensure_fits()` lance `_compaction` en synchrone ; en cas d'échec, les tours les plus anciens sont retirés, avec un avertissement.
- **Exécutant :** tâche asyncio dans le process en mode librairie (`aclose()` attend les compactions en cours, dans la limite d'un timeout) ; tout worker en mode service.
- **Résumé bloquant (2.0.9) :** avec `blocking: true`, rien n'est mis en file ; le résumé dû se fait à l'ouverture du run suivant, qui l'attend, comme le filet de sécurité mais dès `over_tokens`. C'est le choix d'un process de courte vie (CLI), dont la fermeture n'attend pas indéfiniment les tâches de fond. Un run de compaction resté sans fin (fermeture, process tué) ne compte plus pour la coupe : il figeait la frontière de la session.
- **Mesure :** tokens avant et après, coût.

**Réalisation (phase 4.1b)** (détails : `fonctions.md`, point 23) : `sessions.compaction` produit un agent ordinaire, `_compaction` (sans outils, une itération, non publié, nom réservé), monté comme les autres (`loom validate` le monte aussi : une clé d'API manquante se voit au contrôle, non au premier résumé) ; le job lit le journal (une panne de la compaction n'échoue pas le run), choisit la coupe sur une frontière de run (`keep_last` tours terminés gardés ; `run_starts` rend les débuts de ces runs), rend le segment en texte et fait tourner l'agent — sans l'historique de la session, qui doublerait la requête et déborderait la coupe —, puis écrit `session.compacted` sans contrôle de séquence, suivi d'un snapshot rafraîchi qui contient déjà le résumé. Quand plusieurs marqueurs coexistent, c'est le **dernier écrit** qui fait foi, pas le plus large : sinon un snapshot antérieur mais couvrant un tour de plus masquerait le résumé. Le contrôle de fidélité est la politique fournie `loom.fidelity` (`on_output`, branchée d'office sur cet agent) : elle relève les repères du segment — références, adresses, nombres d'au moins trois chiffres — et demande une réparation s'il en manque, puis garde le résumé avec `fidelity: warning`. `ensure_fits` compacte en synchrone au démarrage d'un run au-delà de `hard_tokens` ; si la compaction échoue, `session.trimmed` retire les tours les plus anciens.

### 11.4 Artefacts

- Les pièces jointes sont validées à l'entrée, avant tout écrit : format par signature binaire (images JPEG, PNG, GIF, WebP au jalon J2), type annoncé cohérent, taille et nombre (`execution.attachments` : 5 Mio et 10 fichiers par défaut) (G1). Chacune donne un `artifact.stored`, puis le message de l'utilisateur les porte en références.
- Stockage hors journal, désigné par une URI adressée par le contenu : `artifact://<client>/<session>/<sha256>.<ext>`. Un même fichier n'est rangé qu'une fois par session, et la suppression d'une session touche un seul dossier.
- Les outils peuvent produire des artefacts, récupérables par l'appelant (G3) : `RunResult.artifacts`, `Loom.artifact(uri)`.
- En mode librairie, le stockage par défaut suit le journal : dossier `.artifacts` sous celui d'un journal JSONL, mémoire pour un journal en mémoire ; GCS en mode service (non réalisé).

### 11.5 RGPD

- Suppression physique par `session_id` ou `tenant_id`, artefacts compris : exception assumée à l'immuabilité du journal.
- Option : chiffrement des payloads avec une clé par client ; supprimer la clé rend son journal illisible, sauvegardes comprises (*crypto-shredding*) (#30).
- Sessions listables et exportables (F7). Les résumés de compaction sont supprimés avec la session.

**Réalisation (phase 4.1a) :** `Loom.sessions()` liste les sessions d'un client (la plus récemment écrite d'abord), `Loom.export_session()` rend tous les événements d'une session dans l'ordre du journal (les fichiers restent désignés par leur URI, `Loom.artifact()` en rend les octets), `Loom.delete_session()` supprime les fichiers puis le journal — dans cet ordre, car tant que le journal est là on sait ce qu'il reste à retirer — et rend le compte de ce qui est parti. En ligne de commande : `loom sessions list`, `loom sessions export <id> [--out]`, `loom sessions delete <id> [--yes]`. Le chiffrement par client (J5) n'est pas là.

**Réalisation (phase 5.5b) :** le chiffrement par client est là (§16.3, `fonctions.md` point 30). Le *crypto-shredding* est l'affaire de l'opérateur — loom ne détient pas les clés —, et ce que loom en tient, c'est le comportement : une clé effacée, la charge ne s'ouvre plus, mais **lister et supprimer marchent encore**, puisqu'ils ne lisent que la marque d'une ligne. Les deux voies de la suppression se complètent donc au lieu de se gêner : effacer la clé rend illisible ce qui existe, y compris les sauvegardes qu'on ne peut plus atteindre ; `delete_session` retire les octets qu'on atteint encore.

**Réalisation (phase 5.5c) :** la rétention est là (détails : `fonctions.md`, point 30). `storage.retention: {events_days: N}` efface les **sessions dormantes** — celles dont la dernière écriture dépasse la borne — par le chemin de `delete_session` : journal, fichiers et clés d'idempotence ensemble. `tenants[].retention` donne sa borne à un client, à côté de `storage` et non dedans (`storage` dit *où* ses données vivent ; déclarer ce bloc lui donnerait son propre journal), et `{events_days: null}` lui laisse annuler la règle commune. La décision ne lit **que la marque** d'une session, jamais son contenu : un journal scellé sans sa clé s'efface donc comme les autres, et c'est pour cela que le sceau tient l'horodatage depuis 5.5c. `loom retention` balaie — essai à blanc par défaut, `--yes` pour supprimer, `--json` pour un journal de sortie —, et la planification reste à la plateforme (comme en 5.4c). Conséquence assumée : une session muette plus longtemps que la borne part même si un run y attendait une approbation.

## 12. Exécution durable

### 12.1 File de tâches

Port `TaskQueue` (#27) : `submit(job, key, delay?)`, `status(job_id)`, `cancel(job_id)`.

| Job | Usage |
|---|---|
| `run` | Run en arrière-plan (H5) |
| `resume` | Reprise après une approbation |
| `compaction` | Résumé de session (§11.3) |
| `expire_approval` | Tâche différée qui émet `approval.expired` |
| Déclencheurs planifiés | H6 |

**La durabilité vient du journal, pas de la file :**

- Au démarrage, `runtime.recover()` remet en file les runs restés dans un état actionnable ; une file non durable suffit donc en mode librairie.
- Une livraison en double est sans risque : `drive(run_id)` reconstruit l'état depuis le journal.

**Un seul pilote par run :** le worker prend une concession (`run.claimed`, `worker_id`, `lease_until`) et la renouvelle ; si le worker meurt, elle expire et un autre reprend.

| Mode | File | Remarque |
|---|---|---|
| Librairie | asyncio, dans le process | Récupération au démarrage via `recover()` |
| Service | RabbitMQ | Acquittement en fin de job ; relivraison sans risque |

**Déclencheurs :** webhook (endpoint REST qui crée le run), planification (adaptateur cron qui met en file), file de messages (consommateur qui crée les runs).

**Réalisation (phase 5.4c) :** le **webhook**, sous la forme d'une porte déclarée. `triggers:` nomme une porte, son agent et un gabarit de message rendu sur la charge reçue (`{{ payload.… }}`, plus `{{ trigger }}` et `{{ delivery }}`) ; `POST /v1/hooks/{nom}` la sonne, et le run part en arrière-plan. Une porte ne nomme **pas** de client : il vient de la clé (#34), dont la liste `agents` borne du même coup ce qu'elle peut déclencher. L'en-tête de livraison déclaré devient le `run_id`, si bien qu'une relivraison retrouve son run (200, `repeated`) au lieu d'en ouvrir un second. La **planification est celle de la plateforme** : loom ne tient aucun cron, et un en-tête de livraison daté rend une tournée quotidienne idempotente. Le déclencheur « file de messages » reste ouvert. Un identifiant de livraison déjà pris par un run d'une autre porte, ou par un run ordinaire, est refusé (`DeliveryRefused`, 422 en REST) au lieu de rendre `repeated` sur le run d'autrui.

**Réalisation (phase 4.1b) :** le port est livré avec son adaptateur asyncio (une tâche par travail, dédoublonnage par `key`, `drain` et fermeture bornée par `execution.shutdown_timeout`). Un seul type de tâche est traité, `compaction` ; `run`, `resume` et `expire_approval` sont déclarés et refusés tant que leur phase n'est pas là. Une tâche en échec est journalisée et ne fait jamais échouer le run qui l'a demandée. `Loom.compact(session_id)` résume à la demande, sans tenir compte du seuil ; `Loom.drain()` attend les tâches en cours.

**Réalisation (phase 4.2b) :** le job `run` est traité. `Loom.submit(agent, message)` ouvre le run — inscrit au journal **avant le retour**, donc suivable, interrogeable et annulable aussitôt — et met son pilotage en file sous la clé `run:<run_id>` ; `result(run_id)` relit ce qu'il a produit. `Loom.recover()` balaie les sessions du locataire (ou une seule, avec `session_id`), remet en file les runs racine encore actionnables et rend leurs identifiants ; il est à appeler soi-même, car une instance ne redémarre pas les runs d'un autre process à l'insu de son appelant.

La concession est appliquée : `drive` écrit `run.claimed` avant de piloter et lève `ClaimConflict` si une concession vivante appartient à un autre worker. Le `worker_id` est engendré à la construction de l'instance ; le bail (`execution.lease`, 60 s) se renouvelle par minuteur au tiers de sa durée, et non entre deux étapes — un run bloqué dans une étape plus longue que son bail est vivant, et le perdrait. Un sous-run ne prend pas de concession : il tourne dans l'étape de son parent, qui tient la sienne. Le revers est assumé : un run dont le porteur est mort attend l'expiration du bail avant d'être repris, ce qui évite de doubler un worker simplement lent. Un pilote qui a perdu sa concession — un autre worker l'a reprise après l'expiration d'un bail qu'il n'a pas pu renouveler — n'écrit plus rien sur le run : il écrit par une vue de l'écrivain de session, qui voit la prise au passage et refuse ses écritures (`ClaimConflict`), sous-runs et idempotence compris ; l'appel en cours est soldé par le nouveau pilote comme après un plantage (#18).

**Réalisation (phase 4.3a) :** les travaux `resume` et `expire_approval` sont traités, par le même pilote que `run`. Un travail **différé** n'est plus considéré comme en cours : `drain()` ne l'attend pas et la fermeture l'abandonne, au lieu de retenir le process pour un réveil à venir. Un run mené par la file reçoit le même traitement qu'un run appelé en direct — snapshot d'historique, compaction mise en file, réveil d'une approbation.

**Réalisation (phase 5.3b)** (détails : `fonctions.md`, point 27) : file `rabbitmq` (extra `rabbitmq`)
et commande `loom worker`. Une instance ne fait alors que publier, les workers consomment ; le port
gagne `drain()` (une file qui publie n'a rien à attendre) et un raffinement `ServedQueue` (`serve`,
`stop`), à quoi `loom worker` s'adresse. Acquittement après exécution, donc livraison **au moins une
fois** ; délai imité par une file d'attente à durée de vie qui retombe dans la file de travail ;
`state` et `cancel` rendent `unknown` et faux. Un travail qui bute sur une concession vivante est
reposé pour l'après-bail : c'est ce qui fait qu'un run passe d'un worker mort à un vivant sans
intervention.

**Réalisation (phase 5.3c)** (détails : `fonctions.md`, point 5) : port `EventBus` (`publish`,
`notices`) et adaptateurs `postgres` (`LISTEN`/`NOTIFY`, connexion dédiée) et `redis` (pub/sub). Une
`Notice` porte le client, la session, l'étendue du lot et la **source** qui l'a écrit ; le contenu
reste au journal, que l'abonné relit — imposé par la borne de 8 000 octets d'un `NOTIFY`, et
souhaitable pour que RLS et le masquage gardent la main. Le journal notifiant publie après écriture
et suit le bus : ce qu'il relit va aux mêmes abonnés, donc SSE et les autres accès ne changent pas.
Chacun garde sa position par journal, ce qui rattrape une nouvelle perdue ; un process sans abonné
ne relit rien. Un bus en panne n'échoue pas une écriture. Magasin d'idempotence `redis` au passage
(réservation par script Lua, appartenances dans un ensemble, oubli automatique à la rétention).

### 12.2 Pause en mode librairie

- Un agent qui peut se mettre en pause (outil en `approval: always | policy`, ou politique qui peut renvoyer `Pause`) exige un `EventStore` durable (JSONL au minimum) : erreur de config, avertissement seulement en profil dev (#28). La garde suit les mêmes déclarations pour les outils MCP et de paquet — `tools` du serveur ou de la source, puis la référence de l'agent, puis `tenants[].approvals`, qui l'emporte —, sans connexion réseau, et vaut par client : un client au journal en mémoire sous une racine durable est refusé, l'inverse est accepté.
- **Réalisation (phase 4.3a) :** le contrôle est une erreur de chargement, les profils arrivant en J5. `Loom.approve()` et `Loom.reject()` écrivent la décision et mettent un travail `resume` en file ; `run(..., approver=…)` décide dans la boucle, sans passer par `PAUSED`, et journalise quand même la demande et sa décision. Réglages sur l'agent : `approval: {expires_in, on_expiry, scope}` (`scope` retirée en 2.0.17 au profit d'`access.approve`, §16.4), `expires_in` valant 24 h par défaut — rien d'autre ne borne l'attente d'un humain, et `null` la rend explicitement illimitée.
- Approbation asynchrone (défaut) : `run()` renvoie `RunResult(status=paused, run_id, pending_approvals)` ; plus tard, `await loom.approve(run_id, décision)` écrit la décision et met un `resume` en file.
- Approbateur en ligne : `run(..., approver=callback)` appelle le callback dans le process, sans état `PAUSED` durable (scripts, CLI, tests).
- Un job `expire_approval` est planifié dès la demande.

## 13. Bus d'événements et streaming

Le journal fait foi, le bus sert à notifier vite (#5).

```
drive ──append──▶ EventStore ──publish──▶ Bus ──▶ abonnés
      └──── model.delta (éphémères) ─────▶ Bus
```

- **Ordre :** écriture, puis publication ; un événement notifié existe toujours dans le journal.
- **Publication non bloquante :** le run n'attend jamais un abonné.
- **File bornée par abonné :** en cas de débordement, l'abonné perd les éphémères, reçoit un marqueur de trou et se resynchronise depuis le journal (`after_seq`).
- **Abonnés exhaustifs** (exports OTel, ledger persistant) : ils lisent le journal avec un curseur ; le bus ne leur sert que de signal. *Réalisé autrement pour l'export OTel (6.1a) : pas de curseur gardé, mais une relecture du run au journal à sa clôture, par le process qui l'a écrite. Prix : un process qui meurt entre la clôture et l'envoi perd cette trace (le journal, lui, a tout).*
- **Plusieurs workers :** `BusBackend` distribué (Postgres `LISTEN/NOTIFY`, Redis ou RabbitMQ).

**Streaming HTTP** (#38) :

- SSE pour les runs ; reconnexion par `Last-Event-ID` = `seq` : relecture du journal jusqu'au présent, puis bascule sur le direct.
- Actions (`approve`, `cancel`) en `POST` REST.
- Pas de WebSocket en V2. Pour la voix (`artisan-voice`), Pipecat gère le transport audio et appelle loom-ia par l'API Python (`loom.stream()`) ou par SSE.

## 14. Observabilité et rejeu

### 14.1 Traces

- Les spans découlent du journal (`span_id`, `parent_span_id`) : modèle maison pensé pour l'interface (#29).
- OpenTelemetry est un export, via un `EventSink` qui traduit les événements en spans.
- L'API de lecture (`EventQuery`, `run_summaries`) sert l'interface : lister, filtrer, afficher l'arbre et la chronologie d'un run (K5).

**Réalisation (phase 6.1a)** (détails : `fonctions.md`, point 29) : `telemetry/spans.py` tire les spans d'un run de son journal, sans OpenTelemetry — un span par `span_id` (run, étape, appel d'outil, rôle, juge) et un span `chat` par `model.responded`, qui dure ce qu'a duré l'appel. Les noms suivent les conventions GenAI d'OTel (`invoke_agent`, `execute_tool`, `chat`), les attributs aussi (`gen_ai.*`), le reste est sous `loom.*`. L'adaptateur `adapters/telemetry/otel.py` (extra `otel`) les traduit avec les identifiants du journal : `trace_id` = `root_run_id`, `span_id` = 64 bits du `span_id` de loom. L'export part **à la clôture d'un run**, relu au journal, par le process qui l'a écrit (`listen(own=True)`) : un run repris ailleurs part entier et une fois ; un run inachevé ne part pas.

**Réalisation (phase 6.2c — la trace à relire)** (détails : `fonctions.md`, point 32) : `Loom.trace(run_id)`, `GET /v1/traces/{run_id}`, `loom://traces/{run_id}` et `loom inspect <run_id>` rendent les spans de l'export, run et sous-runs, avec un en-tête replié du journal (statut, usage, coût, durée de pilotage, réponse finale). Chaque événement porte sa charge sans contenu (`data`) et son contenu à part (`content`), ou `None` sans `read_content` ; pas de masquage par motifs. Un run inachevé a sa trace, ses spans encore ouverts le disant ; les corps bruts n'y sont jamais. `loom inspect` en fait un arbre lisible, réponse finale entière et bilan ; `--json` rend la trace de l'API.

### 14.2 Niveaux de capture

| Niveau | Contenus | Protection |
|---|---|---|
| Journal | Complets, toujours | Isolation par client, chiffrement au repos, rétention configurable, suppression RGPD |
| Exports (OTel, logs) | Métadonnées par défaut, contenus en opt-in | Masquage configurable (e-mails, téléphones, IBAN…) |
| API de traces / interface | Selon le scope de la clé (`read` ou `read_content`) | La portée seule : sans `read_content` aucun contenu, avec le contenu en clair — pas de masquage par motifs, qui reste aux exports (décision du 05/10, 6.2c ; « masquage à l'affichage » prévu d'abord) |

**Réalisation (phase 5.2a)** (détails : `fonctions.md`, point 39) : chaque charge d'événement déclare ses `content_fields` — les champs qui portent ce qu'un utilisateur a écrit, ce qu'un modèle a répondu, ce qu'un outil a reçu et rendu —, et `redacted(event)` rend le JSON privé de ces champs, en nommant à côté ce qui est parti. Sans la portée `read_content`, les relectures REST passent par là : statuts, durées, coûts, ventilation et notes des juges restent, la correspondance part. Le **journal garde tout** : c'est un réglage d'accès, pas de stockage. Les niveaux de capture des exports et le masquage fin (e-mails, IBAN) restent à J6.

**Réalisation (phase 6.1a)** : `telemetry.capture.exports` vaut `metadata` (défaut) ou `content`, et un client a la sienne (`tenants[].telemetry.capture`). En `metadata`, seuls l'enveloppe, les facettes, l'usage, les coûts et les durées sortent ; en `content`, chaque champ déclaré `content_fields` part en plus, sous `loom.content.<chemin>`, après masquage par motifs (`telemetry.redaction` : `secret`, `email`, `phone`, `iban` fournis et toujours appliqués, et des `{name, regex}` qui s'y ajoutent). Le masquage par motifs ne touche que les exports : l'API garde sa règle de portée (`read_content`). Un `content` sans collecteur est refusé au chargement.

### 14.3 Rejeu

Le rejeu est toujours possible, puisque le journal contient les réponses des modèles et les résultats d'outils (#31).

| Mode | Modèles | Outils |
|---|---|---|
| Identique | Réponses lues dans le journal | Résultats lus dans le journal |
| Variante (autre modèle, prompt ou config) | Lus dans le journal pour une requête identique (même empreinte), avant comme après la divergence ; appels réels sinon (décision du 05/10, 6.2b) | Lus dans le journal quand l'appel correspond (nom et arguments) ; jamais réexécutés s'ils ont des effets de bord (doublure ou erreur) ; exécutés sinon |

- **Détection de divergence :** `request_hash` dans `model.responded` (empreinte de la requête) et comparaison des transitions (§9.3).
- **Décisions des politiques :** réévaluées dans les deux modes (6.2a) ; à l'identique, elles retombent pareil tant que la politique n'a pas changé.
- **Échanges HTTP bruts :** opt-in, pour le débogage.

**Réalisation (phase 6.1b)** (détails : `fonctions.md`, point 31) : `telemetry.capture.raw_exchanges` (racine ou client) ajoute au journal un `model.exchanged` par requête HTTP au fournisseur, à chaque tentative, avant le `model.retried` ou le `model.responded` qu'elle précède. Le moteur ouvre un registre autour de chaque tentative ; le client HTTP du SDK (`RecordingClient`, qui enrobe `send`) y dépose ce qu'il a envoyé et lu, décompressé ; le modèle simulé y dépose un échange synthétique. Avant l'écriture : en-têtes et paramètres secrets remplacés par `[retiré]`, octets de fichier par leur taille et leur empreinte, corps coupés à `raw_max_bytes` (256 Kio par défaut) en le disant. Sous le sceau et la rétention comme le reste ; jamais exportés que par leurs métadonnées. Le rejeu (6.2) les ignore.

**Réalisation (phase 6.2a — le rejeu identique)** (détails : `fonctions.md`, point 31) : `Loom.replay(run_id)` et `loom replay <run_id>`. Le rejeu tourne **en mémoire**, sur une copie de la session arrêtée juste après la demande du run, et sous le **même `run_id`** (un juge tiré au sort retombe pareil). La logique de loom tourne avec la config d'aujourd'hui ; le monde est servi par le journal — réponses des modèles par empreinte, résultats d'outils et de sous-agents par `call_id`, approbations par leur décision. La **première** divergence arrête le rejeu et se rapporte : l'appel, et la partie de la requête qui a changé (`request_parts` : modèle, système, outils, messages, réglages). Rien n'est écrit dans le journal ; `--export` garde celui du rejeu. Code de sortie : 0 identique, 1 divergent, 2 impossible.

**Réalisation (phase 6.2b — la variante)** (détails : `fonctions.md`, point 31) : `Loom.replay(run_id, mode="variant", models=…, doubles=…)` et `loom replay <run_id> --mode variant [--model ETAPE=MODELE] [--double OUTIL=REF]`. Même montage qu'à l'identique — en mémoire, même `run_id`, la logique de loom qui tourne —, avec la config d'aujourd'hui, ou un autre modèle par étape (`main`, un rôle, `judge:<nom>`). Le livre porte l'arbre du run (sous-agents compris). Une requête que le journal connaît (même empreinte) reçoit sa réponse, **avant comme après** la divergence ; les autres partent pour de vrai, le vrai client n'étant créé qu'au premier appel qui part. Un outil est cherché au journal par son nom et ses arguments ; sinon : sa doublure, un sous-agent relancé (en variante lui aussi), un outil à effets de bord **refusé** (jamais réexécuté, le modèle reçoit une erreur qui le dit), un outil sans effets exécuté. Une approbation reprend la décision du journal, est accordée quand rien ne part (doublure, refus), et refusée pour une exécution réelle. Le rapport compare les deux runs : issue, réponse, appels servis et partis, sort de chaque appel d'outil, tokens, coût et dépense réelle, durée de pilotage, verdicts des juges. Code de sortie : 0 si la variante est allée au bout, 1 sinon, 2 impossible. La dépense n'entre pas dans les compteurs du client. Le rejeu dit sa divergence une fois (`WARNING` à l'identique, `INFO` en variante) ; le moteur, qui la reçoit comme un arrêt voulu (`ModelError.by_client`), ne la note plus qu'en `DEBUG`.
- **Usages :** diagnostic, évals comparatives entre modèles et configurations (O1), tests de non-régression à partir de traces (O3).

**Réalisation (phase 6.3a — les évals)** (détails : `fonctions.md`, point 31) : `Loom.evaluate(suite)` et `loom eval suite.yaml`. Une suite (YAML) désigne une config et un agent, et porte des **cas** — une demande, des contrôles (`status`, `contains`, `not_contains`, `matches`, `fields`, `called`, `not_called`) et des critères notés par le **juge d'éval** — et les **variantes** à comparer (autre config, ou autre modèle par étape, comme la variante du rejeu), chaque cas joué `repeat` fois. Un cas sans `status` n'est vert que si le run est terminé : un échec, un arrêt ou une pause le rend rouge (pour attendre l'échec, `status: failed`). Chaque variante est montée **à part** : journal temporaire, ni collecteur, ni quotas, ni plafonds de période ; rien n'entre dans le journal ni les compteurs de l'instance, `export` garde un journal par run. Un outil à effets de bord n'est **jamais** exécuté : sa doublure répond, sinon le modèle reçoit une erreur (décision du 06/10) ; l'approbation est accordée quand rien ne part, refusée pour une exécution réelle. Le juge d'éval note la réponse finale **hors du run**, son coût à part ; il voit la demande et les résultats des outils que la suite nomme (`tool_results`). `max_cost_usd` plafonne la dépense, vérifié avant chaque run. Rapport par variante et par cas, code de sortie 0 (tout passe), 1 (un attendu tombe, ou un run non joué), 2 (suite injouable).

**Réalisation (phase 6.3b — la non-régression depuis les traces)** (détails : `fonctions.md`, point 31) : un journal exporté (`loom sessions export`, `loom eval --export`) se rejoue à l'identique avec la config d'aujourd'hui, sans être dans le journal de l'instance : `Loom.replay_journal(fichier)` et `loom replay --journal FICHIER` rejouent chacun de ses runs racines finis, au nom du client qu'il porte, et nomment ceux qui sont restés inachevés ; un **cas de rejeu** d'une suite d'évals (`replay: journaux/*.jsonl`) rejoue ses journaux, lus avant le premier run, avec la config de chaque variante, et passe s'ils se rejouent ; `loom_ia.testing.assert_replays(config, *journaux)` fait de même dans un test, l'agent monté à part, et lève avec chaque écart. Un cas peut être joué au nom de son client. Le corpus `tests/regression/` rejoue les runs enregistrés des exemples J1 à J5. Code de sortie : 0 tout se rejoue, 1 un run diverge ou reste inachevé, 2 journal impossible à rejouer.

**Réalisation (phase 6.3c — le kit de test)** (détails : `fonctions.md`, point 31) : `loom_ia.testing.Bench` met un agent de sa config au banc d'essai, monté à part comme une éval : des faux modèles par identifiant (`ScriptedModel`, ou tout client de modèle, servis par `Loom(models=…)`), un modèle réel non remplacé refusé à son premier appel sauf `real_models=True`, des faux outils par nom avec la règle des doublures d'éval, les contrôles d'un cas d'éval (`expect`, qui lève en disant ce qui tombe), les appels de chaque run (`calls`), l'export d'un journal qui se rejoue. `called` lit désormais les arguments que l'outil a reçus — références résolues, arguments d'une politique. Deux configs d'un même process ont chacune leurs modules voisins, même de même nom (#50).

**State de session (2.0.6)** (détails : `fonctions.md`, point 51) : le rejeu recopie la session jusqu'à la demande du run, `run.started` compris, donc le state que l'application a posé. Un résultat d'outil **lu au journal** garde le state que le journal a retenu, sans que les sources `from` soient recalculées — un changement de ces seules sources ne fait donc pas diverger un rejeu identique. Un résultat **neuf** — doublure en variante, doublure ou refus en éval, faux du banc, ou, en variante, résultat retrouvé dans le journal d'un autre run de l'arbre — reçoit les sources `from` et les contrôles comme celui de l'outil (`ToolReplay.from_journal`). Un cas d'éval pose son state (`cases[].state`) et `expect.state` contrôle celui que le run laisse ; le corpus `tests/regression/` gagne `j7/relance`, et chaque suite y est aussi **jouée** en simulé, ce que le rejeu seul ne vérifie pas.

### 14.4 Logs

- `logging` de la stdlib : `getLogger("loom_ia.…")` et `NullHandler` ; loom-ia ne configure jamais les handlers de l'application hôte (#45).
- `run_id`, `span_id` et `tenant_id` passent dans `extra`.
- `loom_ia.telemetry.configure_logging()` (JSON ou console), optionnel, est utilisé par la CLI et le mode service.
- Les logs restent secondaires : l'observabilité passe d'abord par le journal (K7).

**Réalisation (phase 6.1b)** : en `INFO`, en plus des transitions et de la vie des connexions MCP, une ligne par appel de modèle (`Modèle <modèle> (rôle <nom> | juge <nom>) : durée, tokens, coût`) et une par appel d'outil (`Outil <nom> : durée`, suivi de `(erreur)` si le résultat en est une), avec `run_id`, `span_id` et `tenant_id`, sans aucun contenu. Elles sont écrites par le process qui écrit l'événement : une fois.

## 15. Coûts et budgets

- **Comptage :** tokens d'entrée, de sortie, de cache et de raisonnement, lus dans `model.responded` (J1).
- **Coût :** calculé avec la grille tarifaire du modèle réellement utilisé, secours compris (J2).
- **Ventilation :** par run, rôle, modèle, session et client (J3). La consommation des sous-agents remonte au parent ; la compaction est comptée comme un run système de l'agent `_compaction` (réalisation 4.1b : c'est l'agent qui la distingue dans le rapport, son appel de modèle restant le rôle `main`).
- **Plafonds :** par run, session, client et période ; action : avertir ou arrêter (J4). Le budget est une politique `before_model` : `Stop` fait passer le run en `FINALIZING`, qui produit une réponse forcée sans outils (dépassement borné à une génération).
- **Sous-agents :** chacun reçoit une part du budget de son parent.
- **Rapport :** consommation détaillée d'un run ou d'une session (J5).

**Réalisation (phase 3.4)** (détails : `fonctions.md`, point 1) :

- Tarifs par palier (`pricing.tiers`), choisis par appel selon ses tokens d'entrée.
- Ledger : projection des `model.responded` (`core/projections/ledger.py`), sans double compte des sous-agents ; ventilation par run, rôle (`main`, rôles, `judge:<nom>`), modèle et session.
- Budgets : `budgets` (racine) et `budget` (agent), fusionnés clé par clé ; `run: {max_cost, max_tokens, max_calls}`, `session: {max_cost, max_tokens}`, `on_exceed: stop | warn`. Politique fournie `loom.budget` à `before_model` : `budget.exceeded` une fois par limite, puis `Stop` avec `stop`. Le budget de session compte les runs précédents de la session (calculé dans le journal par `drive`).
- Sous-agents : `budget_share` = part de ce qui reste au parent au moment de l'appel, écrite dans le `run.started` de l'enfant ; parent épuisé : l'enfant n'est pas lancé.
- Rapport : `Loom.report(run_id | session_id=…)`, `loom report` ; depuis 3.6, dans le résultat de chaque run (`report`) et par REST (`GET /v1/sessions/{id}/report`) et MCP (`run_report`), voir §18. Modèle sans tarif sous budget en dollars : avertissement (backlog #010). Par client et par période : J5.
- Réponse forcée : consigne en dernier message de sa requête (`FINALIZE_HINT`, jamais journalisée) ; `OnOutput.finalizing` ; une réparation de la réponse forcée est une génération de plus que celle qui borne le dépassement.

**Réalisation (phase 5.1b)** (détails : `fonctions.md`, point 34) :

- Budget d'un client : `budgets.tenant` — `max_cost_per_day`, `max_tokens_per_day`, `max_cost_per_month`, `max_tokens_per_month` —, fusionné clé par clé comme les autres budgets. Fenêtres **calendaires, en UTC** : un compteur par fenêtre suffit, il se reconstruit depuis le journal, et la remise à zéro est une date.
- Contrôle **au lancement du run**, une fois, et non avant chaque appel : le run qui franchit le plafond va jusqu'au bout, le suivant est refusé (`BudgetExhausted`, avec les secondes jusqu'à la remise à zéro). Un run refusé n'écrit rien au journal, donc pas de `budget.exceeded` : `BudgetScope` reste `run | session`.
- Compteur : port `UsageCounter` et adaptateur mémoire (Postgres et Redis en 5.3). `record` **pose** ce qu'a coûté un run racine au lieu de l'ajouter, ce qui rend l'enregistrement idempotent et permet au réchauffage depuis le journal de chevaucher la vie courante sans compter deux fois.
- Quota d'un client : `quotas.runs_per_minute`, fenêtre **glissante** de 60 s, vérifiée à la façade (donc par les quatre accès), **par instance** `Loom` : la fenêtre est en mémoire, une commande `loom run` ne l'atteint jamais, et N process accordent N fois le quota. Débit d'une clé d'API : `rate_limit.per_minute`, même fenêtre, vérifié par l'accès HTTP (routes REST et MCP HTTP, une fenêtre par clé et par application) — c'est la clé qu'il protège, lectures comprises, et non le client.
- Rapport : `Loom.consumption(tenant_id, period=…)` et `loom report --period day|month`, relus dans le journal à chaque appel, donc valables même pour un client sans budget.

## 16. Sécurité

### 16.1 Clés API

- Préfixe identifiable (`lk_...`), stockées hachées, jamais dans les logs (#39).
- Rattachées à un client, avec des scopes (`run`, `read`, `read_content`, `approve`, `admin`) et la liste des agents autorisés. Depuis 2.0.17, une clé identifie un **utilisateur** (`user`), qui porte les droits et le client ; ses `scopes` et ses `agents` ne font que restreindre (§16.4).
- Rotation, révocation et limitation de débit par clé.
- En V2, les clés sont déclarées hachées dans la config ; `loom keys create` affiche la clé une seule fois et donne le hash (#50).
- Portées vérifiées : `run` (lancer), `read` (agents, statuts, événements, rapports) et, depuis 3.6, `admin` pour lancer un run sans ses juges (`judges: skip`).

**Réalisation (phase 5.2a) :** `expires` sur une clé — elle est reconnue puis **refusée** (401 « expirée le … »), et rien ne tombe au chargement ; `loom validate` signale une clé périmée ou qui expire sous sept jours. `read_content` est vérifiée : sans elle, une relecture rend l'enveloppe sans le contenu (§14.2). `approve` sans `read_content` fait trancher à l'aveugle, et les deux commandes le disent. Rotation et révocation restent ce qu'elles sont en V2 : deux clés déclarées en même temps, et une clé retirée de la config. `read_content` et `rate_limit` sont des notions REST — Python, la CLI et le MCP en stdio n'ont pas de clé.

### 16.2 Point d'accès MCP

- `approve` n'est jamais exposé comme outil MCP ; la validation passe par l'elicitation (un humain répond) ou par l'API REST.
- En HTTP : clé dans l'en-tête `Authorization`, validation de l'en-tête `Origin` (imposée par la spec MCP), écoute sur `localhost` seulement en local.
- En stdio : pas d'authentification, mais un profil local restreint. Depuis 2.0.17, le serveur agit au nom d'un utilisateur nommé à son lancement (`loom mcp --user`), dont les droits valent (§16.4).
- La spec MCP recommande OAuth pour les serveurs distants : il faudra vérifier que les clients visés acceptent une clé dans l'en-tête.
- Les sorties des agents sont renvoyées à un LLM tiers : risque d'injection de prompt à garder en tête.

**Réalisation (phase 5.2b)** (détails : `fonctions.md`, point 39) : le serveur MCP est monté dans l'application REST sous `<base_path>/mcp` quand `server.mcp.http` est vrai, et **il exige des clés** — le contrôle tombe au chargement. La clé est lue **à chaque requête**, avant le protocole : un 401 ordinaire si elle manque, est inconnue ou a expiré ; sinon elle donne le client et les portées, si bien qu'un **seul serveur sert tous les clients**. Lancer demande `run`, relire demande `read`, et sans `read_content` une relecture est masquée comme en REST. `Origin` absent passe, déclaré passe, inconnu donne 403 ; un `Host` étranger donne 421, la liste des hôtes étant remplie par loom avec son adresse d'écoute. `approve` n'est toujours pas un outil MCP.

### 16.3 Isolation et secrets

- Isolation logique par client sur le journal, les artefacts, les connexions MCP (`scope: tenant`), les secrets, les budgets (#34) ; RLS en Postgres ; `TenantRouter` pour une isolation physique.
- Secrets lus via `SecretProvider` ; la config ne contient que des noms de variables (`api_key_env`).
- Chiffrement au repos du journal ; clé par client en option (§11.5).

**Réalisation (phase 5.1a) :** port `SecretProvider` (`secrets(tenant_id) -> Mapping[str, str]` : la table d'un client, telle qu'elle descend aux adaptateurs) et adaptateur `EnvironmentSecrets`, qui résout la redirection `secrets` d'un client sur l'environnement. Ce qu'un client ne redirige pas y est lu tel quel ; une redirection vers une variable absente vaut **vide**, jamais le secret commun. La table d'un client (celle qui part aussi aux fabriques de paquets tiers) ne contient que ce que la config nomme et ce que les clients redirigent, copiée au premier accès (une variable changée après la création de `Loom` n'y paraît pas) et en lecture seule, pas l'environnement entier : en multi-clients, un plugin qui lit une variable que la config ne nomme pas ne la trouve pas, et la lui donner demande une redirection `secrets: {X: X}` ; sans clients déclarés, c'est l'environnement, en lecture seule. Le client d'une requête REST vient de sa **clé d'API** et de nulle part ailleurs ; en MCP stdio, où il n'y a pas de clé, un serveur sert un client, choisi à son lancement. Chiffrement : J5.5 ; RLS : faite en 5.3a, avec le journal Postgres (§11.1).

**Réalisation (phase 5.5b — le sceau ; détails : `fonctions.md`, point 30) :** `storage.encryption: {keys: [NOM_DU_SECRET]}` scelle la charge de chaque événement et les octets de chaque fichier, en AES-256-GCM. Port `Cipher`/`Keyring` (`core/ports/cipher.py`), codec de ligne (`adapters/stores/codec.py`, partagé par les trois journaux qui sérialisent), enrobage `SealingArtifactStore`, adaptateur `AesGcmCipher` et trousseau `SecretKeyring` dans l'extra **`crypto`**. La **clé vient des secrets du client** : le sceau se déclare à la racine — un client ne le surcharge pas —, et ce qui lui est propre est sa clé, par la redirection de 5.1a. Effacer sa variable rend son journal illisible pour de bon (*crypto-shredding*) sans toucher au voisin ; deux clients qui partagent une clé sont **dits** au chargement, comme un client qui n'en a plus. **Rotation :** avec `keys: [NEUVE, ANCIENNE]`, un client dont la variable de la clé de tête (`NEUVE`) est absente ou vide est refusé **en entier**, écriture comme lecture, même si `ANCIENNE` est là — il ne scelle jamais en silence avec l'ancienne — ; sa session reste listable et supprimable. Poser la variable de tête pour tous les clients avant de mettre la nouvelle clé devant dans `keys` ; un secret de queue absent reste toléré, il ne sert qu'à ouvrir. L'enveloppe du journal reste en clair, donc les requêtes filtrent comme avant, et lister comme supprimer une session ne demandent pas la clé — c'est ce que le RGPD exige. Un magasin d'idempotence **partagé** (`sqlite`, `postgres`, `redis`), lui, garde en clair les résultats qu'il mémorise ; le magasin `journal` les range dans le journal, donc sous le sceau.

### 16.4 Utilisateurs et rôles d'accès (2.0.17)

Conception et décisions : `docs/loom_role_user.md` ; référence des clés : `configuration.md` (`security`, `server.http.user`, `access`) ; réalisation : `fonctions.md`, point 52.

- **Personne n'agit sans nom.** Toute config déclare au moins un rôle d'accès et un utilisateur (`security.roles`, `security.users`) ; sans eux, le chargement s'arrête en donnant la config minimale. Chaque action — lancer, répondre, arrêter, approuver — est faite au nom d'un utilisateur déclaré, qui la signe au journal (`by`, et `via` pour une passerelle) ; son client est celui du run. Le mode ouvert a disparu : une API REST sans clé n'agit qu'au nom de `server.http.user`, sur la boucle locale, sans MCP HTTP et hors `prod`, et sinon ne démarre pas.
- **Une seule matrice, pour tous les accès** (`access/authz.py`) : `Actor` résolu par l'accès — clé d'API, `as_user` d'une passerelle, `--user` / `LOOM_USER`, `user=` —, et des règles qui testent des **permissions**, jamais des noms de rôles. Le contrôle est dans `Loom` : REST, MCP, CLI et SDK passent par lui, ce qui ferme le trou par lequel la CLI et le SDK échappaient à tout contrôle.

```
clé d'API ─┐                       ┌─ run, answer, cancel ── rôle effectif qui porte la permission,
as_user ───┼─→ Actor (utilisateur, ─┤                         vaut pour l'agent, figure dans access.<action>
--user ────┤    client, rôles      │                         (si l'agent en déclare), et que la clé laisse
user= ─────┘    effectifs, via)    └─ approve / reject ──── UN rôle qui porte approve, vaut pour l'agent,
                                                              figure parmi les approbateurs figés,
                                                              + amend pour corriger,
                                                              + self_approve si c'est le lanceur,
                                                                sur un agent qui ne l'interdit pas
```

- **Le même rôle pour toute la décision.** Les conditions d'une approbation portent sur un seul rôle : un rôle annexe qui aurait `self_approve` n'ouvre pas l'auto-approbation sur des demandes où il n'est pas approbateur.
- **Figé, ou relu.** Les approbateurs et l'interdiction d'auto-approbation sont figés dans `approval.requested`, comme `expire_at` : une config changée pendant l'attente ne change pas qui peut trancher une demande déjà posée, et une interface peut dire « en attente de : gérant » sans la config. Les rôles des utilisateurs, eux, sont relus : un utilisateur qui perd `gerant` perd aussitôt le droit de trancher. On fige des rôles, pas des personnes.
- **Passerelle.** Une application qui authentifie elle-même ses utilisateurs appelle loom avec une seule clé et dit au nom de qui elle agit (`as_user`). Il lui faut `act_as`, et elle n'exerce au nom de l'utilisateur que les rôles de son `act_as_roles` : une passerelle bornée à `assistante` n'obtient jamais les pouvoirs d'un gérant en passant par lui. Pas d'endossement en chaîne. Le MCP n'a pas d'`as_user` : un modèle ne choisit jamais l'identité.
- **Approbateur en ligne.** Celui d'un script ou l'élicitation MCP agit pour le lanceur : il ne prend que ce que le lanceur peut trancher (`LimitedApprover.takes`), le reste attend en pause et un approbateur habilité tranche ailleurs ; c'est le lanceur qui signe.
- **CLI.** L'identité y est déclarative : la commande lit et écrit le journal elle-même, ses droits sont un garde-fou contre l'erreur, pas une sécurité. Pour la sécurité : les droits du système de fichiers, ou le passage par REST.
- **Sans contrôle** : le rejeu (il sert les décisions du journal), les évaluations et le banc d'essai (chemin interne, `UNCHECKED`) — ils éprouvent un agent, ils n'agissent au nom de personne.
- **Refus** : `AccessDenied` (une `PermissionError`) dans le SDK, 403 en REST, un résultat d'erreur en MCP, « Accès refusé : … » et code 2 en CLI ; le message nomme l'utilisateur, l'action, l'agent et ce qui manque — un rôle qui n'a pas la permission, ou une clé qui la retire ou ne couvre pas l'agent, y compris quand REST ou MCP refuse avant le SDK. Rien n'est écrit au journal de session pour une tentative refusée : chacune donne une ligne WARNING sur le logger `loom_ia.access.audit` — accès, action, utilisateur, passerelle, clé, permission, agent, client, run, motif —, écrite une fois, là où le refus quitte `Loom` ou, pour ce que `Loom` ne voit pas (clé inconnue, débit, restriction d'une clé, `as_user`), à l'accès, et la même ligne au fichier `security.audit.path`, obligatoire, que `loom retention` borne à `security.audit.retention_days` (D-9).

**Essai de bout en bout (05/11)** — Marie lance, Paul (gérant) approuve, Lucie (lecture) est refusée ; Paul s'approuve lui-même, puis l'agent l'interdit et Denis, second gérant, tranche à sa place ; en REST, une passerelle lance au nom de Marie mais ne peut pas approuver au nom de Paul. Le déroulé complet est dans `fonctions.md`, point 52.

## 17. Configuration

### 17.1 Principes

- Un seul format : **YAML** (#35), lu avec `safe_load` puis validé strictement par les modèles Pydantic.
- Prompts dans des fichiers à part (`system_file`), relatifs à `resources_dir`.
- Une amorce (`loom-boot.yaml`), toujours lue en premier, qui dit où lire la config ; un fichier racine (`loom.yaml`) et un dossier d'agents (`agents_dir` → `agents/*.yaml`). L'amorce porte le profil et le fichier d'environnement, lus avant la config ; `loom.yaml` porte tout le reste, dont `workpath`, le dossier de travail (2.0.22, `docs/analyse-source-config.md`).
- Deux racines pour les chemins relatifs : les documents (`agents_dir`, `resources_dir`, `schema_file`) se rapportent au dossier de `loom.yaml` ; le travail (stockage, audit, données des outils, `cwd` des serveurs MCP, modules Python voisins) à `workpath`, lui-même relatif au dossier de l'amorce. Une config en conteneur garde ses documents dans l'image et son travail dans un volume (`workpath: /loom-data`).
- Une seule source de config pour l'instant : des fichiers (`config.source: file`). Le bloc `config` de l'amorce est prévu pour d'autres sources (base de données, URL), écartées pour l'instant pour des raisons de sécurité (une config distante peut lancer des commandes sur l'hôte) ; aucun rechargement à chaud.
- Secrets : uniquement des noms de variables.
- `loom.schema.json` est généré depuis Pydantic et sert à l'éditeur (complétion, erreurs, via `yaml-language-server: $schema=...`) ; loom-ia ne le lit pas.
- La config en Python (M2) utilise les mêmes modèles Pydantic.

**Décisions de schéma** (#50) :

1. **Références vers du code Python** (outils, hooks, conditions) : un nom enregistré en code (`@loom.tool`) ou un chemin d'import `module:attr` ; le nom enregistré est essayé d'abord. `imports:` liste les modules chargés au démarrage. Les modules voisins sont importables depuis `workpath` (le dossier de travail est ajouté à `sys.path` le temps du chargement ; `tools.Wireframe` se lit `<workpath>/tools/Wireframe`). Deux configs d'un même process ont chacune les leurs, même sous un même nom : un module voisin que loom a importé pour une autre config est retiré de `sys.modules` et réimporté depuis le dossier de celle qu'on charge ; ce que la première en a déjà pris reste à elle ; un module que loom n'a pas importé comme voisin (installé, de la bibliothèque standard, importé par l'application) n'est jamais touché (6.3c, décision du 06/10). Une troisième forme, pour les outils seulement : `loom.<outil>` désigne un outil fourni par loom-ia (`loom_ia.tools_builtin`, catalogue `BUILTIN_TOOLS`), dont le module n'est importé qu'à la première référence ; aucun n'est actif d'office, et le modèle le voit sous son nom sans le préfixe (`fetch_page`). `loom.x:y`, avec un `:`, reste un chemin d'import. Le préfixe `loom.` est réservé : aucun nom enregistré ne le porte, `register()` le refuse (2.0.7, décisions des 15 et 16/10, `docs/tools-builtin-analyse.md`).
2. **Variables dans les prompts et les templates :** `{{ var }}`, avec un moteur interne minimal (sans Jinja) ; une variable inconnue est une erreur.
3. **Profils :** fusion profonde des objets, remplacement des listes ; `params` et `llm` sont remplacés en bloc.
4. **Annotations MCP** (`readOnlyHint`, `destructiveHint`, `idempotentHint`) : valeurs par défaut de `side_effects` et `idempotent`, surchargeables par la config.
5. **Clés API en V2 :** stockées hachées dans la config ; `loom keys create` affiche la clé une seule fois et donne le hash.
6. **Version du schéma :** `version: 1` obligatoire.

### 17.2 L'amorce `loom-boot.yaml` et le fichier racine `loom.yaml`

```yaml
# loom-boot.yaml
version: 1
profile: dev                          # dev | prod ; --profile et LOOM_PROFILE l'emportent
env_file: .env                        # relatif au dossier de l'amorce
config:
  source: file                        # seule source disponible
  path: .                             # dossier de loom.yaml
  file: loom.yaml
```

```yaml
# loom.yaml
version: 1
workpath: .                           # obligatoire ; relatif au dossier de l'amorce
imports: [myapp.tools, myapp.policies]
agents_dir: agents/
resources_dir: prompts/                 # base des *_file

models: [...]                         # ModelSpec
mcp_servers: [...]                    # McpServerSpec
tool_sources: [...]                   # ToolSourceSpec : sources de paquets installés (J6.4b)
storage: {...}
sessions: {...}
execution: {...}
budgets: {...}                        # défauts globaux
telemetry: {...}
tenants: [...]
security: {...}
server: {...}
profiles: {prod: {...}}               # surcharges partielles, fusionnées au chargement
```

### 17.3 Modèles

```yaml
models:
  - id: HAIKU
    sdk: anthropic                    # anthropic | openai
    api: chat                         # openai seulement : chat | responses
    model: claude-haiku-5-5
    base_url: https://api.anthropic.com
    api_key_env: ANTHROPIC_API_KEY
    max_tokens: 4096
    params: {temperature: 0}          # bloc transmis tel quel
    timeouts: {first_token: 20, idle: 30, total: 120}
    retry: {max_attempts: 3, max_delay: 30}
    circuit_breaker: {failures: 5, cooldown: 60}
    cache: {system: true, tools: true, messages: true, ttl: 5m}   # sdk: anthropic ; 5m | 1h
    capabilities:
      tools: true
      vision: true
      thinking: false
      native_json: true
      streaming: true
      image_input: [base64, url]
      image_formats: [jpeg, png, gif, webp]
      max_image_bytes: 5242880
      tool_result_media: true
      context_window: 200000
    pricing:                          # $ / M tokens
      input: 1.0
      output: 5.0
      cache_read: 0.1
      cache_write: 1.25
      tiers:                          # au-delà de `above` tokens d'entrée par appel (cache compris)
        - {above: 200000, input: 2.0, output: 10.0}   # un prix absent reprend celui de base
```

### 17.4 Agents (`agents/*.yaml`)

```yaml
name: relance_devis
description: Relance les devis en attente.
expose: {rest: true, mcp: true}
main:                                 # RoleSpec, sans name
  model: M3_MAIN
  fallbacks: [SONNET]
  system_file: relance_devis/main.md
  context: [session_state]            # le state en fin de chaque requête (2.0.6) ; ou [{session_state: [clés]}]
max_iterations: 10
timeout: 300
max_depth: 2
stream_output: after_guards           # live | after_guards ; défaut : after_guards si la réponse finale est contrôlée
output: {...}                         # OutputSpec (réponse finale, A7)
judge: {...}                          # JudgeSpec (on_output)
budget: {...}                         # surcharge des défauts
approval: {expires_in: 86400, on_expiry: deny}
access:                               # qui lance, répond, arrête et approuve (2.0.17, §16.4) ; des rôles d'accès
  run: [gerant, assistante]           # absent : tout rôle qui a `run`
  approve: {default: [gerant], tools: {envoyer_email: [approbateur, gerant]}}
  self_approval: false                # durcit : personne ne tranche ses propres runs
state:                                # state de la session (2.0.6) : les seules clés qu'elle peut porter
  devis_courant:
    schema: {type: string, pattern: "^D-[0-9]{4}-[0-9]{3}$"}   # JSON Schema, contrôlé au chargement
    description: Numéro du devis dont parle la conversation.     # donnée à qui reçoit la clé
    from: [{tool: chercher_devis, path: /numero}]             # posée par chaque résultat réussi ; ou value: …
  signature:
    schema: {type: string, maxLength: 80}
    required: true                    # run refusé tant que la clé n'a pas de valeur
  ton:
    schema: {enum: [cordial, ferme]}
    default: cordial                  # lue quand la clé manque, jamais écrite ; exclut required
tools:
  - python: myapp.tools:chercher_devis
    timeout: 30
    offload_over: 20000
    side_effects: none
    idempotent: true
    output: {...}                     # OutputSpec du résultat (jamais réparé)
  - mcp: crm
    include: [rechercher, fiche_client, envoyer_email]
    tools:
      fiche_client: {output: {...}}   # l'emporte sur mcp_servers[].tools
  - mcp: agenda
    exclude: [supprimer_creneau]
  - source: carnet                    # source d'un paquet installé (J6.4b), comme un serveur MCP
    alias: c                          # préfixe : c__chercher_devis
    tools:
      chercher_devis: {timeout: 5}
roles:
  - name: rediger_relance
    description: Rédige un e-mail de relance de devis.
    model: HAIKU
    system_file: relance_devis/rediger.md
    input_schema: {...}
    input_template: "Devis : {{ context.tool_results.chercher_devis }}\nDemande : {{ context.user_input }}\nTon : {{ args.ton }}"
    context: [user_input, {tool_results: [chercher_devis]}]   # tout contexte déclaré sert au template
    llm: {max_tokens: 1024, params: {temperature: 0}}
    terminal: false
    timeout: 60                       # sinon, délais et retry du modèle
    output: {...}
    judge: {...}
  - name: lire_photo                  # rôle vision
    description: Décrit les photos jointes par le client.
    model: HAIKU                      # capabilities.vision: true exigée
    input_schema: {...}
    context: [user_input, attachments]   # masqué quand le run n'a pas de pièce jointe
subagents:                            # outils de kind agent, un argument : message
  - agent: verifier_devis
    name: verifier                    # défaut : le nom de l'agent
    description: Vérifie la cohérence d'un devis.   # défaut : celle de l'agent
    budget_share: 0.3                 # part de ce qui reste au budget du run appelant
policies:
  - hook: loom.require_tool           # politique fournie : un premier appel d'outil imposé
  - hook: myapp.policies:plafond_montant   # nom enregistré (imports) ou module:attr
    name: plafond                     # nom dans le journal ; défaut : celui de la politique
    points: [before_tool]             # défaut : tous ceux que la politique déclare
    params: {max: 5000}
    timeout: 2                        # défaut : 5 s ; null le retire
    on_error: block                   # block (défaut) | allow
    max_attempts: 1                   # réparations (Retry) permises dans un run
```

**OutputSpec et JudgeSpec :**

```yaml
output:
  schema: {...}                       # ou schema_file
  must_match: "..."                   # regex
  must_not_match: "```"
  max_chars: 12000
  normalize: true
  repair: {max_attempts: 1, tools: auto}      # auto | none | allowed
  on_failure: fail                            # fail | unverified | fallback
  fallback_message: "..."                     # exigé par fallback

judge:
  model: SONNET
  fallbacks: [HAIKU]                  # secours, comme pour main et les rôles
  name: engagements                   # défaut : output (réponse finale), nom du rôle (rôle)
  context: [user_input, {tool_results: [chercher_devis]}]   # liste fixe des rôles
  when:                               # toutes les clauses présentes ; absent : toujours
    sample: 0.2                       # tirage déterministe par run
    condition: myapp.judges:montant_eleve   # (JudgeInput) -> bool
    tenants: [dupont-plomberie]
  criteria:
    - {name: engagements, rule: "...", min_score: 0.8, blocking: true}   # défauts : 0.8, true
  repair: {max_attempts: 1, tools: auto}   # auto : l'orchestrateur garde ses outils
  on_failure: fail                    # fail | unverified | fallback
  fallback_message: "..."
  llm: {max_tokens: 1024}
  timeout: 30                         # défaut : délais et retry du modèle
  on_error: block                     # block | allow : modèle en échec, verdict invalide
```

`when.profiles` arrive avec les profils (J5). Un juge ne se déclare pas sur un outil Python ou MCP.

**State de session (2.0.6 ; `fonctions.md`, point 51) :** le nom d'une clé est un identifiant (lettres, chiffres, `_`, 64 caractères, pas de chiffre en tête). Une source `from` nomme un outil de l'agent (Python, rôle, sous-agent, ou un préfixe MCP ou de source) avec un seul `path` (pointeur JSON dans les données du résultat, `""` pour toutes) ou une seule `value` (`null` efface la clé). `path` exige des données : refusé au chargement pour un outil Python qui annonce `str`, `None` ou `Image` sans contrat de sortie à schéma, pour un rôle sans contrat de sortie à schéma et pour un sous-agent. Un rôle reçoit le state par son `context` — `session_state`, ou `{session_state: [clés]}` —, cité par son `input_template` (`{{ context.session_state.ton }}`) ; un juge ne le reçoit pas. Les tailles se règlent à la racine : `sessions: {state: {max_value_bytes: 1024, max_total_bytes: 4096}}`, en octets de JSON compact.

### 17.5 Serveurs MCP

```yaml
mcp_servers:
  - name: crm                         # sans « __ » : il préfixe les outils
    transport: http                   # stdio | http
    url: https://crm.example/mcp
    headers_env: {Authorization: CRM_TOKEN}   # en-tête ← variable d'environnement
    scope: tenant                     # shared | tenant (J5.1) | run
    connect_timeout: 10               # connexion et initialisation
    idle_timeout: 300                 # shared : fermeture après inactivité ; null la garde
    circuit_breaker: {failures: 5, cooldown: 60}   # défaut ; null le retire
    tools:
      envoyer_email: {side_effects: irreversible, approval: always}
      rechercher: {description: "Cherche un client du CRM par nom ou numéro."}   # ce que lit le modèle (J6.4d)
  - name: math
    transport: stdio
    command: python
    args: [serveurs/serveur_math.py]
    cwd: .                            # relatif à workpath ; par défaut workpath
    env: {NIVEAU: "2"}                # valeurs en clair
    env_from: {JETON: MATH_TOKEN}     # variable du serveur ← variable de loom-ia
    scope: run
```

Un agent peut référencer plusieurs serveurs : voir §9.5.

Réglages par outil (`tools`) : `side_effects`, `approval`, `idempotent`, `timeout`, `offload_over`, `output`, et depuis J6.4d `description`, qui remplace ce que le modèle lit de l'outil. Ils valent aussi pour une source de paquet (`tool_sources[].tools`) et pour la référence d'un agent, qui l'emporte ; pas pour un outil Python, dont la description est sa docstring.

**Sources de paquets installés** (J6.4b) : un paquet déclare un point d'entrée du groupe `loom_ia.tools`, qui désigne sa fabrique (`ToolSourceFactory`) ; la config la déclare ici, et un agent la référence comme un serveur MCP (`source:`, `alias`, `include` ou `exclude`, `required`, `tools`).

```yaml
tool_sources:
  - name: carnet                      # sans « __ » : il préfixe les outils (carnet__chercher_devis)
    entry_point: carnet               # point d'entrée du groupe loom_ia.tools
    params: {fichier: carnet.json}    # remis tels quels à la fabrique, qui les vérifie
    tools:
      chercher_devis: {side_effects: none}   # nom court ; l'agent l'emporte
  - name: forge                       # la sandbox Firecracker (J6.4c), déclarée par loom-ia
    entry_point: forge
    params:
      vm_dir: ~/temp                  # dossier de VM construit par firecracker/make_vm.sh
      catalog_dir: outils             # catalogue des outils forgés, relatif à workpath
      limits: {wall_ms: 10000}        # plafonds d'un job, clés d'execd
```

Le paquet n'est importé qu'au montage d'un agent qui référence la source ; la fabrique reçoit `name`, `params`, la table des secrets du client et le dossier de travail (`workpath`, sous le nom `base_dir`), et rend un `ToolSource` dont loom n'utilise que `open` (et `aclose` s'il existe). Un nom de source ne peut pas être celui d'un serveur MCP. Détails : `fonctions.md`, point 41.

**Sandbox (forge) :** la racine d'une session reste `root:root 0711` ; le job ne possède que `code/`, `in/`, `out/`, `work/` et `run/` (0700, qui porte `result.json`), et le changement de propriétaire ne suit pas les liens. Un tube à la place de `result.json` ou d'un fichier est refusé (`file.get` rend `not_found`) et `file.get` ne suit aucun lien. Dans l'image, `/proc` est remonté en `hidepid=2` (unité `procfs-hidepid.service`, requise avant `execd`) : un job ne lit que ses propres processus.

### 17.6 Stockages, sessions, exécution

```yaml
storage:
  events:      {backend: jsonl, path: data/events}      # memory|jsonl|sqlite|postgres (+ dsn_env) ; firestore : non réalisé
                                                        # jsonl : dossier ; sqlite : fichier de la base
                                                        # postgres : dsn_env, et role (défaut loom_app, null pour s'en passer)
  artifacts:   {backend: local, path: data/artifacts}   # local|memory ; défaut : suit le journal (gcs : non réalisé)
  idempotency: {backend: journal}                       # journal|memory|sqlite (+ path)|postgres (+ dsn_env)
                                                        # firestore|redis plus tard
  bus:         {backend: memory}                        # memory|postgres (+ dsn_env)|redis (+ url_env)
                                                        # ne porte que des nouvelles ; le contenu reste au journal
  queue:       {backend: asyncio, max_running: 16}      # asyncio|rabbitmq (+ url_env) ; max_running : asyncio seul
                                                        # rabbitmq : les tâches tournent dans `loom worker`
  encryption:  {keys: [LOOM_JOURNAL_KEY]}               # absent : contenus en clair au repos (5.5b)
                                                        # noms de secrets ; le premier ferme (il doit exister pour chaque client), tous ouvrent
                                                        # chaque client redirige ce nom vers sa variable
  retention:   {events_days: null}                      # null : rien ne s'efface (5.5c)
                                                        # sinon : sessions dormantes effacées par `loom retention`
                                                        # un client peut avoir la sienne : `tenants[].retention`

sessions:
  snapshot_every: 50                  # événements depuis le dernier marqueur avant un snapshot
  compaction:                         # absent : la session n'est jamais résumée
    model: HAIKU
    over_tokens: 12000
    hard_tokens: 150000
    keep_last: 6
    fidelity_check: true
    blocking: false                   # true : résumé à l'ouverture du run suivant, qui l'attend
    system_file: null                 # surcharge du prompt interne

execution:
  shutdown_timeout: 30                # délai laissé aux tâches de fond à la fermeture
  tools: {timeout: 30, validate_arguments: true, offload_over: 50000}
  attachments: {max_bytes: 5242880, max_files: 10, types: [image/jpeg, image/png, image/gif, image/webp]}
  lease: 60
```

### 17.7 Budgets et télémétrie

```yaml
budgets:                              # défauts ; un agent les surcharge par `budget`, clé par clé
  run:     {max_cost: 0.05, max_tokens: 200000, max_calls: 25}   # max_calls : orchestrateur, rôles, juges
  session: {max_cost: 1.0, max_tokens: 2000000}                  # runs précédents + run en cours
  tenant:  {max_cost_per_day: 10.0, max_tokens_per_month: 20000000}   # par client et par période (5.1b)
  on_exceed: stop                     # warn | stop

telemetry:
  logging:   {level: INFO, format: console}             # console | json
  capture:                                              # un client la surcharge, clé par clé
    exports: metadata                                   # metadata | content
    raw_exchanges: false                                # échanges HTTP bruts au journal (6.1b)
    raw_max_bytes: 262144                               # borne d'un corps brut, coupé au-delà
  redaction:                                            # masqué dans le contenu exporté : secret, email,
    patterns: [{name: devis, regex: "D-\\d{4}-\\d{3}"}] # phone, iban toujours, puis les siens
  exporters:                                            # sans collecteur, rien ne sort que les logs
    - type: otel                                        # seul type à ce jalon (OTLP)
      endpoint_env: OTEL_EXPORTER_OTLP_ENDPOINT         # variable qui porte l'adresse
      protocol: http/protobuf                           # http/protobuf | grpc
      headers_env: OTEL_EXPORTER_OTLP_HEADERS           # en-têtes (clé=valeur,…), secrets
      service_name: loom-ia
      timeout: 10
```

Le bus,
que la conception plaçait ici (`telemetry.bus`), est un stockage partagé entre
process : il se déclare dans `storage.bus` (5.3c), et `telemetry.bus` est refusé
en le disant. La file d'un abonné n'a pas de borne réglable.

### 17.8 Clients, sécurité, serveur

```yaml
tenants:                              # sans cette section, seul `default` existe (#33)
  - id: dupont-plomberie
    agents: [relance_devis]           # ce qu'il peut lancer ; vide signifie tous
    tools_deny: []                    # outils retirés, sous le nom que voit le modèle
    models: {M3_MAIN: SONNET}         # correspondance des modèles
    budgets: {tenant: {max_cost_per_day: 5.0}}   # fenêtres calendaires, en UTC
    quotas: {runs_per_minute: 30}                # fenêtre glissante de 60 s
    approvals: {envoyer_email: always}
    secrets: {CRM_TOKEN: DUPONT_CRM_TOKEN}
    variables: {entreprise: Dupont Plomberie}
    storage: null                     # isolation physique (TenantRouter)
    telemetry: {capture: {exports: content}}     # sa capture des exports (6.1a)

security:                             # obligatoire depuis 2.0.17 (§16.4)
  roles:
    - id: gerant
      permissions: [run, answer, cancel, approve, self_approve, amend, read, read_content, admin]
    - id: passerelle
      permissions: [run, answer, cancel, read, read_content, act_as]
      act_as_roles: [assistante]        # ce qu'elle exerce au nom d'autrui (as_user)
    - id: assistante
      permissions: [run, answer, cancel, read, read_content]
  users:
    - {id: denis, roles: [gerant], tenant: dupont-plomberie}
    - {id: marie, roles: [assistante], tenant: dupont-plomberie}
    - {id: dupont-app, roles: [passerelle], tenant: dupont-plomberie}
  api_keys:
    - id: dupont-app
      user: dupont-app                  # la clé identifie, l'utilisateur porte droits et client
      hash: "sha256:…"                  # de `loom keys create` : sha256: + 64 chiffres hexa minuscules
      scopes: [run, read, act_as]       # restreint, n'ajoute jamais
      agents: [relance_devis]
      rate_limit: {per_minute: 60}      # débit de la clé (5.1b)
      expires: 2027-01-01T00:00:00Z     # fin de validité (5.2a) ; date avec fuseau
  audit:                              # obligatoire : un refus d'accès par ligne (D-9)
    path: data/audit.jsonl
    retention_days: 365               # loom retention efface au-delà ; absent : tout est gardé

server:
  http: {host: 127.0.0.1, port: 8760, base_path: /loom, max_body_bytes: 134217728}  # plafond d'un corps (413)
  # http: {user: denis}             # sans clé : instance locale au nom de denis (2.0.17)
  mcp:
    http: true                      # monte le MCP sous <base_path>/mcp (exige des clés)
    allowed_origins: []             # Origin acceptés ; absent = client natif, il passe
    allowed_hosts: []               # en plus de l'adresse d'écoute, que loom ajoute
    file_roots: []                  # dossiers lisibles par un lien file://

triggers:                           # portes d'entrée déclarées (H6, 5.4c)
  - name: relance-du-matin          # POST /v1/hooks/relance-du-matin
    agent: relance_devis
    message: "C'est l'heure de la tournée : relance les devis en attente."
    delivery_header: X-Delivery-Id   # devient le run_id : une relivraison ne relance rien
  - name: devis-signe
    agent: relance_devis
    message: "Relance {{ payload.client.nom }} sur le devis {{ payload.devis.numero }}."
    session: "devis-{{ payload.devis.numero }}"
    delivery_header: Stripe-Id
```

**Réalisation (phase 5.1a) :** `tenants` et `security.api_keys[].tenant` sont débloqués ; la liste des clients est **fermée** dès qu'elle existe, et une clé dont le client n'est pas déclaré est refusée au chargement. `storage` d'un client accepte `events` et `artifacts`, et doit déclarer `events` (un bloc muet donnerait au client un journal en mémoire) : sans lui, le chargement échoue en nommant le client — déclarer `storage.events`, `{backend: memory}` si c'est voulu, ou retirer le bloc pour partager le journal de la racine ; `idempotency` y est refusé en nommant 5.3 (le port n'a le client que sur `reserve`). Contrôles au démarrage ajoutés : client en double, agent ou modèle de remplacement inconnu, modèle qui se remplace lui-même, variable `{{ }}` d'un prompt non définie pour un client, clé d'API sur un client non déclaré. `rate_limit` et `expires` d'une clé attendent 5.2, `budgets`/`quotas` d'un client 5.1b.

**Réalisation (phase 5.1b) :** `budgets` et `quotas` d'un client sont débloqués, ainsi que `rate_limit` d'une clé d'API (#39) ; `expires` reste renvoyé à 5.2. `budgets` d'un client surcharge celui de la racine clé par clé et porte en plus `tenant: {max_cost_per_day, max_tokens_per_day, max_cost_per_month, max_tokens_per_month}`.

**Réalisation (phase 5.2a) :** `expires` d'une clé est débloqué — dernière clé de `LATER_API_KEY`, qui se vide. La date doit porter un fuseau ; une clé déjà expirée charge sans erreur et est refusée à l'appel.

**Réalisation (phase 5.2b) :** `server.mcp.http`, `allowed_origins` et `allowed_hosts` sont débloqués — `LATER_MCP_ACCESS` se vide. `http: true` sans `security.api_keys` est une erreur de chargement : le MCP publie des outils, il ne s'ouvre pas sans clé.

**Réalisation (2.0.17) :** `security.roles` et `security.users` deviennent obligatoires ; `api_keys[].user` remplace `api_keys[].tenant`, et `scopes` ne fait plus que restreindre ; `server.http.user` sert une instance locale sans clé ; `access` apparaît dans un agent, et `approval.scope` disparaît. Contrôles au chargement : §16.4 et `configuration.md`.

**Réalisation (phase 5.4c) :** `triggers` apparaît. Une porte porte un `name` (dernier segment de la route : minuscules, chiffres, `_` et `-`), un `agent`, un `message` (gabarit), et deux réglages optionnels — `session` (gabarit aussi, pour rassembler les livraisons d'un même sujet) et `delivery_header`. Contrôles au chargement : noms uniques, agent déclaré, gabarits analysables. Un agent **non publié en REST** est accepté : une porte déclarée n'est pas l'API ouverte, et c'est la façon de n'ouvrir un agent qu'à un planificateur. Une porte ne nomme **pas** de client — il vient de la clé (#34).

### 17.9 Profils et contrôles

- Profils `dev` et `prod` (M4), dans `profiles:`. Fusion profonde des objets, remplacement des listes, `params` et `llm` remplacés en bloc. Différences décidées : juge corrélé et juge bloquant échantillonné en avertissement (dev) ou en erreur (prod ; avertissements seulement depuis 3.3, jusqu'aux profils) ; stockage non durable pour un agent qui peut se mettre en pause toléré en dev seulement ; `judges="skip"` autorisé en dev seulement.

**Réalisation (phase 5.5a) :** `profile` et `profiles` sont débloqués — `LATER_ROOT` se vide.

- **Trois états, pas deux.** Sans `profile`, loom se comporte **exactement** comme avant : les avertissements restent des avertissements et les deux erreurs restent des erreurs. `prod` durcit les premiers, `dev` assouplit les secondes. Aucune config existante ne change de comportement en s'installant.
- **Le profil se choisit à trois endroits**, du plus fort au plus faible : `--profile`, `LOOM_PROFILE`, puis `profile:` dans le fichier. `chosen_profile` rend l'arbitrage **et sa provenance**, que `loom validate` et `loom serve` impriment : un profil qu'on ne voit pas est un profil qu'on oublie. Un profil inconnu est refusé en nommant d'où il vient.
- **Ce que `prod` durcit** (une erreur de chargement là où c'était un avertissement) : juge corrélé et juge bloquant échantillonné (3.3), modèle sans tarif sous un budget en dollars (#010 ; budgets de run, de session et de client), secours à fenêtre plus petite (#10), service éparpillé dont les fichiers ne suivent pas (5.3c), API REST sans clé déclarée (#39 ; depuis 2.0.17, c'est `server.http.user` que `prod` refuse, une API sans clé ni utilisateur local ne démarrant plus nulle part), et `judges="skip"` (qui retire un contrôle).
- **Ce que `dev` assouplit** : un agent qui peut se mettre en pause (outil Python, MCP ou de paquet, ou approbation de client) sur un journal non durable (#28) — perdre un run en pause à la fermeture est le prix d'un essai sur une machine, pas en service.
- **`when.profiles` d'un juge** est débloqué : ailleurs, le juge est **sauté et le journal le dit** (`guard.checked`, `outcome: skipped`, `reason: other_profile`), plutôt que de ne pas être monté. Un juge déclaré ne disparaît pas en silence parce qu'on a changé de profil ; et c'est cohérent avec `when.tenants`, évalué lui aussi à l'exécution.
- **Un seul endroit décide** : `runtime.announce(config, warnings)` logue ou lève selon le profil. Les fonctions qui *trouvent* les avertissements n'ont pas changé — elles rendent toujours une liste de phrases.
- **Surcharges par client :** liste fermée (§6).
- **Enregistrement des agents** (#48) : statique, par la config ou le code ; `loom serve --reload` recharge les agents en dev (réalisé en 6.4a : le process qui sert est relancé, voir §18.4) ; enregistrement dynamique plus tard.

**Contrôles au démarrage** (M5) : rôle ou modèle inconnu, extra manquant, décision de politique non autorisée à un point, capacités des modèles de secours, juge corrélé, stockage durable requis, champ `api` incompatible avec le `sdk`, et :

- `version` inconnue ;
- `system` et `system_file` fournis ensemble ;
- référence Python introuvable ;
- variable `{{ }}` non définie ;
- clé métier d'idempotence avec un backend `journal` ou `memory` ;
- juge bloquant échantillonné ;
- `scope: tenant` sans secrets pour un client ;
- serveur MCP référencé mais non déclaré, préfixes MCP en double ;
- client déclaré deux fois, agent ou modèle de remplacement d'un client inconnu, modèle qui se remplace lui-même, clé d'API sur un client non déclaré, variable `{{ }}` d'un prompt non définie pour un client (5.1a).

## 18. Accès

### 18.1 API Python

```python
# Exemple indicatif
loom = Loom.from_config("loom-boot.yaml")

loom.register(
    AgentSpec(
        name="relance_devis",
        main=Role(model="M3_MAIN", system="..."),
        roles=[...],
        tools=[FunctionTool(chercher_devis), mcp("crm")],
    )
)

async with loom:
    res = await loom.run("relance_devis", "Relance M. Dupont", session_id="c-42")
    async for ev in loom.stream("relance_devis", "..."):
        ...
    await loom.approve(res.run_id, decision)
```

Depuis 2.0.17, chaque action nomme son utilisateur : `run(…, user="marie")`, `approve(run_id, user="paul")` (§16.4).

- `run()` accepte `session_id`, `tenant`, des pièces jointes, `judges` (`auto`, `force`, `skip` ; depuis 3.3) et un `approver` optionnel ; il renvoie un `RunResult` (statut, réponse, `run_id`, approbations en attente). Depuis 3.6, le `RunResult` porte aussi `unverified`, la consommation ventilée du run et de ses sous-runs (`report`), les verdicts des juges (`verdicts`) et, pour un échec, son type (`error_type`) à part de son message (`error`) ; REST et MCP rendent ce même résultat. `artifacts` liste aussi les fichiers des sous-runs. Une session dont l'historique est illisible lève `SessionUnreadable` **avant** d'ouvrir le run : rien n'est écrit.
- `stream()` renvoie un itérateur d'événements (durables et éphémères).
- `report(run_id)` ou `report(session_id=…)` rend la consommation d'un run (et de ses sous-runs) ou d'une session : total, par run, par rôle, par modèle (depuis 3.4).
- Les disjoncteurs des modèles et des serveurs MCP sont communs aux runs d'une instance ; `Loom(config, breakers=…)` les partage entre instances (depuis 3.5a).
- `stream()`, `follow()` et `events()` rendent l'arbre du run : ses événements et ceux de ses sous-runs, dans l'ordre du journal ; `subruns=False` s'en tient au run.
- `sessions()`, `export_session(session_id)` et `delete_session(session_id)` listent, exportent et suppriment les journaux de session (F7, depuis 4.1a) ; `session(session_id)` en rend la fiche — ses runs, et les approbations qu'il faut trancher pour que la conversation avance (4.5). L'API REST les expose toutes (18.2). `delete_session` lève `UnusableId` pour une session ou un client vide (REST : 422, CLI : code 2) ; seul `tenant_id=None` désigne le client par défaut. Un run fini, ou déjà passé à son état final, n'attend plus rien : `pending_approvals` est vide, et `approve()` / `reject()` rendent `()` sans rien écrire.
- `compact(session_id)` résume une session à la demande et `drain()` attend les tâches de fond (depuis 4.1b) ; `aclose()` les attend aussi, dans la limite d'`execution.shutdown_timeout`.
- **State de session (2.0.6) :** `run()`, `stream()` et `submit()` prennent `state={clé: valeur}` — `None` efface une clé —, écrit dans le `run.started` après contrôle. Une écriture refusée (clé non déclarée, schéma, taille), un agent qui ne déclare pas de state, ou une clé `required` restée sans valeur lèvent `StateRefused` (`loom_ia.engine`, une `ValueError`, `problems` : un motif par clé) **avant** d'ouvrir le run : rien n'est écrit, pas même la compaction de sécurité. `session_state(session_id, tenant_id=…)` relit le state de la session — ce qui est écrit, sans valeurs par défaut ; `UnknownSession` pour une session vide, `SessionUnreadable` pour une session illisible. Le `RunResult` ne porte pas de state.
- **Consommation (5.1b) :** `consumption(tenant_id, period="day" | "month")` rend ce qu'un client a dépensé sur la fenêtre en cours, ce qu'il lui reste sur chaque plafond et la date de remise à zéro ; elle relit le journal, donc elle vaut aussi pour un client sans budget. `run()`, `stream()` et `submit()` lèvent `BudgetExhausted` (enveloppe de la période épuisée) ou `QuotaExceeded` (runs par minute) **avant** d'ouvrir le run : rien n'est écrit.
- **Utilisateurs (2.0.17) :** `user=` est obligatoire sur `run`, `stream`, `submit`, `resume`, `approve`, `reject`, `answer`, `cancel` et `trigger` (un identifiant déclaré, ou un `Actor` résolu par un accès) ; `by=` est retiré. Le client est celui de l'utilisateur, qui devient le lanceur du run. `can(user, permission, agent=…, run_id=…, call_id=…)` dit si l'action passerait, sans rien écrire. Un refus lève `AccessDenied`, avant toute écriture.
- **Client (5.1a) :** `run()`, `stream()` et `submit()` prennent `tenant=`, raccourci de `CallerContext(tenant_id=…)` ; toutes les lectures prennent `tenant_id=`. `tenants` liste les clients de l'instance, `tenant(id)` rend ce qu'un client surcharge, et `context(agent, tenant_id)` monte l'agent **pour ce client**. Un agent fermé à un client lève `AgentNotAllowed` ; un client non déclaré, `UnknownTenant`.
- **Déclencheurs (5.4c) :** `triggers` liste les portes déclarées, `trigger_spec(nom)` en rend une, et `trigger(nom, charge, delivery_id=…, tenant_id=…)` ouvre son run en arrière-plan et rend un `Triggered` — la porte, le run, sa session, son statut, et `repeated` si cette livraison avait déjà été reçue. La route REST s'y adosse.
- **Listes et recherche (5.4a) :** `runs(agent=…, status=…, since=…, until=…, limit=…, sessions=…)` rend une `RunPage` — les runs du client repliés au journal, du plus récent au plus ancien, avec ce que la page a coûté (`scanned`) et si une borne l'a arrêtée (`truncated`). `query(EventQuery)` interroge le journal ; l'ordre est celui de l'écriture au journal et `after` reprend la pagination après l'événement indiqué (voir `GET /v1/events`, 18.2). Les deux accès REST (18.2) s'y adossent. `runs(limit=N)` continue de lire tant qu'une session restante peut porter un run plus récent que le dernier de la page ; `truncated` reste vrai si des sessions restent non lues.

### 18.2 HTTP REST

Application ASGI (FastAPI, extra `loom-ia[http]`), autonome ou montée dans un projet existant :

```python
app.mount("/loom", loom.asgi_app(rest=True, mcp=True))
```

| Méthode | Route | Rôle | Portée |
|---|---|---|---|
| `GET` | `/v1/agents` | Lister les agents | `read` |
| `POST` | `/v1/agents/{name}/runs` | Lancer un run (synchrone, ou `background: true`) | `run` |
| `GET` | `/v1/runs/{id}` | Statut et résultat | `read` |
| `GET` | `/v1/runs/{id}/events` | Streaming SSE | `read` |
| `POST` | `/v1/runs/{id}/approve` · `/reject` | Validation humaine | `approve` (+ `self_approve`, `amend`) |
| `POST` | `/v1/runs/{id}/answer` | Réponse à une question `loom.ask` | `answer` |
| `POST` | `/v1/runs/{id}/cancel` | Annulation | `cancel` (`run` avant 2.0.17) |
| `GET` | `/v1/sessions` | Lister les sessions | `read` |
| `GET` | `/v1/sessions/{id}` | Fiche : runs et approbations en attente | `read` |
| `GET` | `/v1/sessions/{id}/events` | Journal entier en JSONL | `read` |
| `GET` | `/v1/sessions/{id}/report` | Consommation de la session | `read` |
| `DELETE` | `/v1/sessions/{id}` | Effacement RGPD | `admin` |
| `GET` | `/v1/runs` | Résumés des runs du client | `read` |
| `GET` | `/v1/events` | Recherche au journal (`EventQuery`) | `read` |
| `GET` | `/v1/traces/{run_id}` | Trace d'un run : ses spans, sous-runs compris (6.2c) | `read` (contenu : `read_content`) |
| `POST` | `/v1/hooks/{nom}` | Livraison d'un déclencheur (H6) | `run` |

OpenAPI est généré, ce qui permet de générer le client de l'interface.

- **Pièces jointes :** le lancement d'un run accepte le JSON ou `multipart/form-data` (fichiers sous `attachments`). Limites de `execution.attachments` ; envoi trop gros refusé sur son en-tête ou, sans `Content-Length`, à mesure qu'il arrive (413), pièce refusée en 422. Tout corps — JSON, déclencheurs — est de plus plafonné par `server.http.max_body_bytes` (413). Le MCP HTTP l'est aussi, mais le SDK `mcp` le plafonne déjà à 4 Mio (413 en texte brut, avant tout code de Loom-IA) : `max_body_bytes` ne peut qu'abaisser ce plafond, pas le relever.
- **Sous-runs :** le flux SSE d'un run contient les événements de ses sous-runs (`?subruns=false` pour le run seul) ; il se ferme sur la clôture du run demandé. Une clé limitée à certains agents reçoit **403** sur ce flux si l'arbre déjà écrit contient un agent interdit (filtrer ne cacherait rien : la réponse d'un sous-agent figure aussi dans l'appel d'outil de son parent) ; un sous-agent interdit qui apparaît après l'ouverture ferme le flux sur un dernier `event: error`, et une reconnexion avec `Last-Event-ID` reçoit le 403 ; `?subruns=false` reste permis. La ressource MCP `loom://runs/{id}/events` refuse de même.
- **Entrées mal formées :** un `session_id` ou `run_id` que le journal JSONL ne peut pas nommer (lettres, chiffres, `.`, `_`, `-`, 128 caractères) donne 422 ; un `Last-Event-ID` non numérique est ignoré ; un JSON en UTF-8 invalide, une charge de déclencheur trop imbriquée, ou des `metadata` / `arguments` imbriqués au-delà de 64 niveaux donnent 422 (au-delà, la session était empoisonnée : `JournalCorrupted` à la relecture) ; un multipart illisible, 400.
- **Erreurs du journal :** un verrou Postgres attendu trop longtemps lève `JournalBusy` (503, avec la cause d'asyncpg en `__cause__`) ; `SessionUnreadable`, `ProjectionError` et `JournalCorrupted` donnent un 500 JSON avec `detail`. Un run qu'un autre worker pilote (`ClaimConflict`) donne 409, avec `Retry-After` jusqu'à la fin de son bail (au moins 1 s), depuis la 2.0.5 (avant : 500).
- **Résultat (3.6) :** celui de l'API Python (`RunResult`, voir 18.1), en JSON. Un run échoué garde le code 201 (`status: failed`, `error_type`, `error`). Le champ `judges` du corps règle les juges du run ; `skip` demande la portée `admin`.
- **Rapport de session (3.6) :** `GET /v1/sessions/{id}/report`, la consommation de toute la session (portée `read`, droit sur chaque agent de la session).
- **Arrière-plan (4.5) :** `background: true` rend 202 et `{run_id, session_id, status}` — le run est inscrit au journal avant la réponse, donc lisible et suivable aussitôt.
- **Décisions (4.5) :** `approve` et `reject` prennent un `call_id` optionnel (sans lui, tout ce que le run attend est tranché), un motif, et pour un accord des arguments corrigés. L'approbateur inscrit au journal est **l'identifiant de la clé d'API**, qu'un `by` dans le corps remplace : une passerelle nomme ainsi l'humain qui a tranché. Depuis 2.0.17, c'est l'utilisateur de la clé, et `by` est remplacé par `as_user`, réservé à une passerelle qui a `act_as` ; sans `call_id`, seules les demandes que l'utilisateur peut trancher le sont, et s'il n'en reste aucune, 403.
- **Utilisateurs (2.0.17) :** l'acteur d'une requête est l'utilisateur de sa clé, ou celui d'`as_user` (corps des lancements, multipart compris, et de `answer`, `approve`, `reject`, `cancel`) ; `user_id` et `by` sont retirés. Un refus de droits donne 403. Sans clé, l'instance agit au nom de `server.http.user` ; sans clé ni utilisateur local, `create_app` refuse de démarrer (`ConfigError`), de même pour un utilisateur local servi hors de la boucle locale.
- **Client (5.1a) :** il vient de la **clé d'API**, et de nulle part ailleurs — rien dans le corps d'une requête ne le change. Toute lecture est donc bornée au client de la clé : la session d'un autre est « introuvable », pas « interdite », puisqu'on n'a aucun moyen d'apprendre qu'elle existe. Lancer un agent publié mais fermé à ce client donne 404, identique à un agent inconnu — la liste du 404 ne nomme que les agents de ce client —, tandis qu'une clé limitée à certains agents reçoit 403. Sans clé déclarée, l'instance agit pour `default` : si la config nomme ses clients et pas `default`, tout est refusé, et `create_app` le dit au démarrage. (Depuis 2.0.17, sans clé, le client est celui de `server.http.user`.)
- **Contenu et expiration (5.2a) :** une clé expirée est reconnue puis refusée (401, avec sa date). Sans la portée `read_content`, les **relectures** sont masquées — `GET /runs/{id}`, le SSE d'un run, l'export JSONL d'une session, la fiche d'une session — tandis que la réponse d'un `POST …/runs` ne l'est jamais : ce qu'une clé lance, elle le reçoit. Une clé qui lance en arrière-plan et relit son résultat a donc besoin de `read_content`, et une clé qui approuve aussi, faute de voir ce qu'elle tranche.
- **Débit et budgets (5.1b) :** un client qui a épuisé son enveloppe de la période, ou dépassé ses runs par minute, reçoit **429** avec un `Retry-After` — quelques secondes pour un débit, la bascule de la fenêtre pour une journée épuisée. Le `rate_limit` d'une **clé** donne le même 429, mais il compte toutes ses requêtes, lectures comprises, et vaut avant même que la demande ne soit servie.
- **Sessions (4.5) :** la liste est refusée à une clé limitée à certains agents — elle ne dit pas de quels agents sont les runs d'une session, et la filtrer honnêtement demanderait de lire chaque journal. La fiche et l'export vérifient le droit sur chaque agent rencontré ; l'effacement, irréversible et commun à tous les agents de la session, demande `admin`.
- **Résumés de runs (5.4a, #32) :** `GET /v1/runs` rend les runs du client, du plus récemment écrit au plus ancien, filtrables par `agent`, `status` (répétable), `since` et `until`. Ils sont **lus au journal** — session par session, repliés à la lecture — et non tenus dans une projection : aucun second état à garder juste, et les chiffres sont ceux de la fiche d'une session. Le prix est une lecture par journal ouvert, borné par `limit` (runs rendus) et `sessions` (journaux ouverts) ; la page dit ce qu'elle a coûté (`scanned`) et si une borne l'a arrêtée (`truncated`). Un filtre ne baisse pas ce prix, il s'applique après le repli. Aucun contenu dans une liste — seulement le **type** d'un échec —, donc rien à masquer, et une clé limitée à certains agents y a droit : chaque run dit de quel agent il est, si bien que la liste se filtre honnêtement, là où `/sessions` doit refuser.
- **Recherche au journal (5.4a, #22, #32) :** `GET /v1/events` expose `EventQuery` en paramètres — `session_id`, `run_id`, `type`, `category`, `status`, `agent`, `role`, `tool_name`, `model_id`, `since`, `until`, `after`, `limit`. Le client vient de la clé : rien dans l'URL ne le nomme, donc on ne cherche que chez soi. L'ordre est celui de **l'écriture au journal**, non celui des identifiants : l'`event_id` (UUIDv7) est posé à la création du brouillon, avant l'écriture, et un écrivain lent (approbateur REST, sous-agents, autre worker) peut écrire après un autre un événement d'identifiant plus petit — borner sur l'id le ferait manquer à qui suit le journal. `after` reprend donc après l'événement indiqué *dans l'ordre d'écriture* ; un `after` que le journal ne connaît pas (session effacée) retombe sur la comparaison des identifiants. Mémoire, SQLite et Postgres tiennent cet ordre (rowid ; colonne `ingested`, version 3 du schéma, tirée sous un verrou par client) ; le journal JSONL, un fichier par session, reste trié par identifiant. Sans `read_content`, les mêmes événements arrivent privés de leur contenu. Les facettes libres ne sont pas interrogeables par l'URL ; les deux que `EventQuery` nomme le sont.
- **Déclencheurs (5.4c, H6) :** `POST /v1/hooks/{nom}` sonne une porte déclarée (`triggers:`). Le corps est la charge de l'appelant — du JSON, ou rien : un planificateur n'a que l'heure à dire. Le message part du gabarit de la porte, le run est lancé en **arrière-plan** (202, `Triggered`), et la portée `run` est exigée sur **l'agent que la porte nomme**. L'en-tête déclaré (`delivery_header`) devient le `run_id` : une relivraison rend 200 avec `repeated`, sans rien relancer. Une charge illisible, un identifiant de livraison inutilisable ou déjà pris par un autre run donnent 422 ; une porte inconnue, ou dont l'agent est fermé au client de la clé, 404 — le même, en ne nommant que les portes de ce client.une porte inconnue, ou dont l'agent est fermé au client de la clé, 404 — le même, en ne nommant que les portes de ce client. La portée `run` est vérifiée **avant** de chercher la porte : une clé sans `run` reçoit 403 pour une porte inconnue comme pour une connue, de sorte que les noms existants ne se devinent pas.
- **State de session (2.0.6) :** le corps d'un lancement ne pose pas de state (D5 : REST et MCP plus tard, sous une portée dédiée) ; un champ `state` y est refusé (422), comme tout champ inconnu. Un run que le state refuse — une clé `required` sans valeur dans la session — donne **422**, sur `POST /v1/agents/{name}/runs` comme sur `POST /v1/hooks/{nom}`. `run.started.state` est du contenu : masqué sans `read_content`.
- **Document OpenAPI (5.4a) :** chaque route porte un résumé et une famille (`agents`, `runs`, `sessions`, `journal`), chaque famille est décrite, et les deux façons de présenter une clé (`Authorization: Bearer`, `X-API-Key`) sont déclarées — de quoi essayer l'API depuis sa propre page. Un test vérifie que le document reste complet quand une route s'ajoute.

### 18.3 Serveur MCP

- Chaque agent devient un outil MCP ; trois outils de contrôle s'ajoutent : `run_status`, `run_report` et `cancel`. Un agent publié en MCP ne peut pas porter l'un de ces trois noms : `loom mcp` et `create_app` refusent de démarrer (`ConfigError`) — le renommer, ou mettre `expose.mcp: false`.
- Traces et sessions exposées en ressources en lecture seule (`loom://runs/{id}`, et depuis 6.2c la trace en spans : `loom://traces/{run_id}{?session_id}`).
- Transports : stdio (local, `loom mcp`) et HTTP, monté dans la même application que l'API REST.
- Limites : notifications de progression seulement, pas de flux d'événements complet.
- **Approbations (4.5) :** `approve` n'est jamais un outil MCP (16.2). Si le client déclare l'`elicitation`, chaque demande part en formulaire (accorder ou refuser, avec un motif) et la réponse est tranchée **dans la boucle** : le run ne passe pas par `PAUSED`, et le journal garde qui a décidé (`mcp:<client>`, faute d'identité plus précise sur stdio ; depuis 2.0.17, le lanceur, qui ne tranche que ce que ses rôles permettent — le reste attend en pause). Un formulaire ne corrige pas les arguments d'un appel : cela reste à l'API. Sinon, le run s'arrête en pause et l'outil **rend la main aussitôt, sans erreur** : le texte dit ce qui attend, le résultat structuré porte `run_id` et `pending_approvals`, un humain tranche ailleurs, et `run_status` relit le run. En MCP HTTP, l'élicitation n'est pas employée : le run se met en pause, comme sans elle.
- **Pièces jointes :** argument `attachments` de l'outil d'un agent : image en base64, ou lien `artifact://` (fichier déjà rangé, même client) ou `file://` (seulement sous `server.mcp.file_roots`, vide par défaut). Le résultat structuré liste les fichiers du run.
- **Progression :** si le client fournit un `progressToken`, le déroulé du run (appels d'outils, fichiers, sous-agents et leurs appels) lui arrive en notifications de progression. Un outil inconnu ou refusé (arguments refusés par le schéma, référence `result:` invalide, politique, approbation) s'y lit `· outil : refusé — <motif>` (motif coupé à 160 caractères), comme dans `loom run --stream` ; une vraie panne d'outil reste `fait (erreur)`.
- **Résultat (3.6) :** le texte est la réponse ; le résultat structuré est celui de l'API Python (`unverified`, usage, coût, ventilation, verdicts). Une réponse non vérifiée est suivie d'un second texte qui le dit. Un run échoué est un résultat d'erreur (`isError`) dont le texte dit en clair ce qui l'a arrêté (« Échec de l'agent … : … ») ; son type est dans `error_type`. Les juges suivent leur `when` (pas de forçage par MCP).
- **State de session (2.0.6) :** l'outil d'un agent ne pose pas de state (D5) : son schéma refuse un argument `state`. Un run que le state refuse — une clé `required` sans valeur dans la session — rend un résultat d'erreur (`isError`) dont le texte est le refus (« State refusé : … »), sans résultat structuré ni notification de progression : aucun run n'est ouvert, rien n'est écrit. Ce résultat vient du SDK `mcp`, qui rend en erreur toute exception de l'outil : le serveur ne traite pas `StateRefused` lui-même.
- **Rapport (3.6) :** outil `run_report` (`run_id` ou `session_id`) : consommation d'un run et de ses sous-runs, ou d'une session, en texte et en structuré.
- **Client (5.1a) :** en stdio il n'y a pas de clé, donc rien dans le protocole ne dirait au nom de qui une requête arrive : **un serveur sert un client**, choisi à son lancement (`loom mcp --tenant`, `create_server(loom, tenant=…)`). Tout ce qu'il publie, lance et relit porte ce client-là. Depuis 2.0.17, il sert un **utilisateur** : `loom mcp --user` (ou `LOOM_USER`), `create_server(loom, user=…)` obligatoire ; le client est le sien, et ses droits valent.
- **HTTP (5.2b) :** monté sous `<base_path>/mcp` dans l'application REST, et il exige des clés. La clé est lue **à chaque requête**, avant le protocole (401 ordinaire si elle manque, est inconnue ou a expiré), si bien qu'un **seul serveur sert tous les clients** : `list_tools` ne publie que les agents ouverts à cette clé-là, `call_tool` exige `run` pour lancer et `read` pour relire, et `run_status` est masqué sans `read_content`. `Origin` et `Host` sont validés (spec MCP) : 403 pour une origine inconnue, 421 pour un hôte étranger.
- **Ressources (5.4b, #32) :** le journal en lecture seule, sous `loom://`. Deux index se **listent** — `loom://runs` (la page de `Loom.runs()`, 5.4a) et `loom://sessions` — et le reste se construit d'un **gabarit**, puisqu'on ne peut pas énumérer les runs d'un client sans ouvrir chaque journal : `loom://runs/{run_id}{?session_id}` et `…/events`, `loom://sessions/{session_id}` et `…/events`, `loom://artifacts/{client}/{session}/{fichier}`. La session est un paramètre et non un segment, exactement comme en REST. Un fichier se lit aussi sous l'URI que le journal publie (`artifact://…`) : un `resource_link` rendu par loom n'est plus un lien mort, et c'est la réponse au manque relevé en 2.5 — les octets d'un fichier du run ne se téléchargeaient nulle part. Ils sont bornés par `execution.attachments.max_bytes`, faute d'une borne de lecture à part. Les règles sont celles des routes de lecture : `read` pour lire, masquage sans `read_content`, et `loom://sessions` refusé à une clé limitée à certains agents, là où `loom://runs` se filtre honnêtement. Le serveur déclare `subscribe: false` — pas d'abonnement, la limite « progression seulement » n'a pas changé.
- **Arrêt (5.4b, A5) :** outil `cancel` (`run_id`, `session_id`, `by` — retiré en 2.0.17 : l'utilisateur du serveur ou de la clé signe, avec la permission `cancel`). Arrêter un run qu'on peut lancer n'est pas une permission de plus : c'est la portée `run` sur **son** agent, vérifiée après avoir lu de quel agent il est, comme en REST. Un run déjà terminé n'est pas une erreur — `cancelled: false`, et le texte le dit. Faute d'un `by`, c'est l'identifiant de la clé d'API qui signe la décision au journal ; en stdio il n'y a personne à nommer.

### 18.4 CLI

Dans le noyau, avec `argparse`. Commandes mentionnées dans la conception : `loom serve` (extra `http`, `--reload` en dev), `loom worker`, `loom mcp`, et les commandes de la fonction N4 : lancer un run, rejouer, inspecter une trace, valider la config. Réalisées : `validate`, `run`, `resume`, `serve`, `mcp`, `keys create`, `schema`, `report` (consommation d'un run ou d'une session, 3.4), `replay` (6.2a et 6.2b), `inspect` (6.2c : l'arbre lisible d'un run, `--full`, `--json`), `sessions list | export | delete` (F7, 4.1a), `approve` et `reject` (4.5) — la décision met un travail de reprise en file dans l'instance de la commande, qui la pilote et affiche la réponse ; `--no-wait` écrit et sort. Depuis 2.0.15, `answer` répond de même à une question du modèle (`loom.ask`) ; `run` affiche la question en attente sur stdout et sort en 0, et un `run --session` sans `--run-id` y répond par son message. Depuis 5.1a, `--tenant` dit au nom de quel client agir (`run`, `resume`, `approve`, `reject`, `mcp`), et `validate` montre les clients avec ce que chacun surcharge, puis monte les agents **par client**. Depuis 5.1b, `report --period day|month` rend la consommation d'un client sur la fenêtre en cours — dépense, plafonds, reste et remise à zéro —, `validate` montre aussi le budget et le quota de chaque client, et `--tenant` s'applique enfin à `report` et aux trois `sessions`. Depuis 5.2a, `keys create` prend `--tenant`, `--expires` (date ISO ou durée : `90j`, `12h`) et `--rate-limit`, et imprime le bloc YAML complet ; `validate` montre une ligne par clé — client, portées, agents, débit, état de l'expiration — et signale une clé qui approuve sans pouvoir lire. Depuis 5.4b, `validate` et `serve` annoncent les ressources MCP quand le serveur HTTP est monté : elles ne dépendent d'aucun réglage, et c'est la clé de la requête qui dit ce qu'une lecture en voit. Depuis 5.5a, `--profile` est une option **globale** (elle l'emporte sur `LOOM_PROFILE` et sur le fichier), et `validate` comme `serve` impriment le profil actif, sa provenance et ce qu'il change. Depuis 5.4c, `validate` liste les **portes** déclarées avec leur route, leur agent, leur session et leur en-tête de livraison — et signale celle qui n'en a pas, dont une relivraison rouvrirait un run ; `serve` imprime l'adresse de chaque porte, celle qu'on donne au planificateur de la plateforme. Depuis 6.4a, `serve --reload` (#48) relance le **process** qui sert à chaque changement d'un fichier de la config, rien n'étant rechargé à chaud : un superviseur garde la socket — partagée, une requête de la relève attend dans sa file — et surveille le dossier de la config sauf ce que loom y écrit (journaux, fichiers, bases SQLite, ceux de chaque client) et le bruit d'usage ; un **nouveau** process charge la config et monte chaque agent pour chaque client (clients de modèle jamais appelés : une clé absente ne bloque pas) pendant que l'ancien sert ; s'il échoue, il dit pourquoi et l'ancien continue ; sinon il prend la main une fois l'ancien sourd, et l'ancien finit ses requêtes et ses runs comme sur un Ctrl+C. Refusé en profil `prod`. `watchfiles` vient avec l'extra `http`. Depuis 2.0.6, `run --state CLE=VALEUR` (répétable) pose du state à l'ouverture du run — la valeur se lit en JSON (`3`, `true`, `null` qui efface, `"texte"`), sinon elle est prise telle quelle ; une clé donnée deux fois donne le code 2 (« --state : clé donnée deux fois : … »), un state refusé aussi (« Demande refusée : State refusé : … ») —, et `state <session> [--tenant]` imprime le state d'une session en JSON, sans les valeurs par défaut (code 1 pour une session inconnue). Depuis 2.0.17, `--user` (sinon `LOOM_USER`, qui peut se poser dans le `.env` du projet) est obligatoire sur `run`, `resume`, `approve`, `reject`, `answer` et `mcp` — sans lui, « Au nom de qui ? … », code 2 — ; `--by` est retiré ; un `--tenant` qui n'est pas celui de l'utilisateur est refusé ; un refus de droits dit « Accès refusé : … » (code 2). `keys create` prend `--user` à la place de `--tenant`, et `validate` a une section ACCÈS : rôles, comptes, clés et leur utilisateur, accès de chaque agent, avec ses avertissements (§16.4). Depuis 2.0.22, `--config` désigne l'amorce (`./loom-boot.yaml` par défaut), qui dit où lire `loom.yaml` ; `validate` montre la config lue (`Config`), le dossier de travail (`Workpath`) et le profil « par l'amorce » ; `serve --reload` surveille aussi l'amorce et, dans un `workpath` placé hors du dossier de la config, les seuls `.py` — les données qu'y écrivent les outils ne relancent rien.

**Codes de sortie :** 0 (réussi), 1 (run échoué ou erreur d'exécution, dont `JournalCorrupted`), 2 (refus : usage, config, extra manquant, agent / approbation / run / client inconnu, `AgentNotAllowed`, `UnusableId`, `SessionUnreadable`, `JournalBusy`, `OSError`), le refus tient en une ligne de `stderr`, sans trace. `--version` rend la version, et `python -m loom_ia` vaut `loom`. **`serve --host`** remplace l'adresse de la config, et c'est l'adresse **servie** qui décide si une API sans clé est « ouverte » (avertissement en dev, refus en prod ; depuis 2.0.17, refus partout : un utilisateur local n'est servi que sur la boucle locale) : `--host 0.0.0.0` sur une config en `127.0.0.1` est jugé comme tel, et inversement.

## 19. Projet

| Sujet | Décision |
|---|---|
| Package | `loom-ia`, nouveau dépôt ; import `loom_ia` (#42) |
| Licence | Apache 2.0, en-têtes SPDX `Apache-2.0` (#46) |
| Python | 3.14, géré avec uv, en local comme dans l'image Docker (#43) |
| Découpage | Un package avec des extras (#41) |
| Dépendances du noyau | `httpx2` (outil fourni `loom.fetch_page`, décision D1 du 16/10), `pydantic`, `pyyaml`, `jsonschema` (borne haute `<4.27` : `core/bounded_regex.py` copie des fonctions privées), `regex` (motifs bornés dans le temps), et, importés directement, `jsonschema-specifications` et `referencing` ; toute nouvelle dépendance justifiée par écrit ; borne haute sur les majeures fragiles ; `uv.lock` versionné (#44) |
| Logs | `logging` de la stdlib (#45) |

**Arborescence :**

```
src/loom_ia/
  core/          model/  events/  ports/
  engine/        loop  executor  roles  hooks
  guards/  usage/  sessions/  artifacts/  agents/
  runtime/  telemetry/  replay/  tenancy/  config/
  adapters/
    models/      anthropic  openai_chat  openai_responses
    stores/      memory  jsonl  sqlite  postgres   (firestore : non réalisé)
    artifacts/   local                           (gcs : non réalisé)
    bus/         memory  postgres  redis
    queue/       asyncio  rabbitmq
    mcp/         client
    telemetry/   otel
    firecracker/ vm  session  forge (sandbox, J6.4c)
  access/        api (façade Python)  http/  mcp_server/  cli/
  testing/       faux modèles, faux outils
```

**Extras :**

| Extra | Dépendances |
|---|---|
| `anthropic` | `anthropic` |
| `openai` | `openai` |
| `mcp` | `mcp` (borne `<2`) |
| `http` | `fastapi`, `uvicorn`, `sse-starlette`, `python-multipart`, `watchfiles` (et `starlette`) |
| `sqlite` | `aiosqlite` |
| `postgres` | `asyncpg` |
| `crypto` | `cryptography` |
| `rabbitmq` | `aio-pika` |
| `redis` | `redis` |
| `otel` | `opentelemetry-sdk` et un exporteur |
| `office` | `openpyxl` (outil fourni `loom.excel`) |
| `pdf` | `reportlab`, `pypdf` (outil fourni `loom.pdf` ; `loom.word` n'a besoin d'aucun extra) |
| `sql` | `sqlglot`, `asyncpg` (outil fourni `loom.sql`) |
| `all` | Tous les extras |

Les extras `firestore` et `gcs` ne sont pas réalisés.

- Outils de dev (pytest, ruff, pyright, import-linter) dans `[dependency-groups]`.
- Adaptateurs externes par entry points (`loom_ia.adapters`), par exemple un package `loom-ia-firecracker` pour la sandbox. Réalisé en 6.4b pour les outils seulement : le groupe `loom_ia.tools` (sources d'outils, `tool_sources`) ; les autres ports n'en ont pas. La sandbox a finalement rejoint loom-ia (J6.4c, `loom_ia.adapters.firecracker`, sans extra) : loom-ia déclare sa source `forge` dans ce groupe, et la plateforme qu'elle pilote vit dans le dossier `firecracker/` du dépôt, hors du paquet.

**Règles `import-linter` :**

```
couches   : access > runtime > engine > core
interdits : core, engine  ↛  adapters, anthropic, openai, fastapi, mcp
indépendance : adapters.models ↮ adapters.stores ↮ adapters.queue …
```

**Tests :**

- CI noyau seul (`uv sync`, sans extra) et CI complète (`uv sync --all-extras`), celle-ci avec les **services** : Postgres, RabbitMQ et Redis en conteneurs, et `--require-services` pour qu'une variable absente ou un extra manquant y soit un échec et non un saut (sans quoi un job vert ne dirait rien).
- Tests d'adaptateur ignorés si l'extra manque (`pytest.importorskip`), sauf sous `--require-services`.
- `apply` testé sans simulation ; `step` et `drive` avec les faux modèles et faux outils du package `testing`.
- Tests de contrat des adaptateurs de modèles avec des réponses HTTP enregistrées (`httpx2.MockTransport`).

## 20. Questions ouvertes

Aucune : l'ordre de réalisation (#47) est décidé, c'est celui de `jalons.md`.

**Évolutions prévues après V2 :** API d'administration et port `TenantStore` ; enregistrement dynamique d'agents déclaratifs ; stratégie de réparation par un modèle dédié ; WebSocket si un besoin apparaît.
