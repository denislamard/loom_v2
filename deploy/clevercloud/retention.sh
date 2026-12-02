#!/bin/bash -l
# Rétention de loom (storage.retention), lancée par clevercloud/cron.json.
# -l charge l'environnement de l'application (ses variables, uv dans le PATH).
# Le cron tourne sur chaque instance : une seule fait le balayage.
[[ "${INSTANCE_NUMBER:-0}" == "0" ]] || exit 0
cd "$APP_HOME" && uv run --no-dev loom retention --yes --json
