#!/usr/bin/env bash
# Lance ZMIG sur le site cible.
#   ZMIG_HOME        : base SQLite, clé de chiffrement, mot de passe du dashboard (défaut ./data)
#   ZMIG_UI_USER     : utilisateur du dashboard (défaut admin)
#   ZMIG_UI_PASSWORD : mot de passe du dashboard (défaut : généré dans $ZMIG_HOME/ui_password.txt)
#   ZMIG_DB_URL      : optionnel, ex. postgresql+psycopg://zmig:***@localhost/zmig
#   ZMIG_BIND / ZMIG_PORT : adresse d'écoute (défaut 0.0.0.0:8090 — 8080 est pris par mailboxd Zimbra)
#   ZMIG_TLS_CERT / ZMIG_TLS_KEY : active HTTPS directement dans uvicorn
set -euo pipefail
cd "$(dirname "$0")"
export ZMIG_HOME="${ZMIG_HOME:-$PWD/data}"
TLS=()
if [[ -n "${ZMIG_TLS_CERT:-}" && -n "${ZMIG_TLS_KEY:-}" ]]; then
  TLS=(--ssl-certfile "$ZMIG_TLS_CERT" --ssl-keyfile "$ZMIG_TLS_KEY")
fi
# Un seul processus : l'orchestrateur, le scheduler et le proxy IMAP vivent dans ce processus.
exec .venv/bin/uvicorn app.main:app --host "${ZMIG_BIND:-0.0.0.0}" --port "${ZMIG_PORT:-8090}" --workers 1 "${TLS[@]}"
