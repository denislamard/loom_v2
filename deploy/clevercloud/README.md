# Rétention planifiée chez Clever Cloud

Modèles à copier **tels quels** dans le dossier `clevercloud/` à la racine du dépôt d'un agent déployé chez Clever Cloud (application Python, pas Docker) :

- `cron.json` : lance `retention.sh` chaque nuit à 2 h UTC (3 h à Paris en hiver, 4 h en été) ;
- `retention.sh` : `loom retention --yes --json` sur l'instance 0 seulement. Il doit rester **exécutable** (`chmod +x`, à vérifier après la copie : `git ls-files -s clevercloud/retention.sh` donne `100755`).

Sans `storage.retention: {events_days: N}` dans le `loom.yaml` de l'agent, rien n'est effacé. Explications : `docs/howto/03-production.md`, chapitre 24, « Mettre la rétention à l'heure ».
