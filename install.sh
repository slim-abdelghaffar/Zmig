#!/usr/bin/env bash
# Installation de ZMIG sur le SITE CIBLE (machine Zimbra cible, Ubuntu 22.04/24.04).
#
#   ./install.sh            installe tout et démarre le service zmig
#   ./install.sh --no-start installe sans démarrer (à faire si la source n'a pas encore été vérifiée)
#
# À lancer avec un utilisateur normal ayant sudo (pas root, pas zimbra). Idempotent : relançable.
#
# ATTENTION Zimbra : on n'installe AUCUN module Perl système qui lie OpenSSL (libcrypt-openssl-rsa-perl,
# libcrypt-openssl-bignum-perl…). Le 20/12/2026 ils ont arrêté amavis/antispam/antivirus/MTA sur la
# cible (libcrypto 3.0 système chargée avant celle de Zimbra 3.3). imapsync n'en a pas besoin.
set -euo pipefail
cd "$(dirname "$0")"
DIR="$PWD"
START=1
[[ "${1:-}" == "--no-start" ]] && START=0

say() { printf '\n\033[1;34m==> %s\033[0m\n' "$*"; }
die() { printf '\n\033[1;31mERREUR : %s\033[0m\n' "$*" >&2; exit 1; }

[[ $EUID -eq 0 ]] && die "lancer avec un utilisateur normal (sudo sera demandé), pas root"
command -v sudo >/dev/null || die "sudo est requis"
[[ -d /opt/zimbra ]] || echo "AVERTISSEMENT : /opt/zimbra absent — ZMIG doit tourner sur la machine Zimbra CIBLE."

say "1/6 Paquets système (Python, ldap-utils, dépendances Perl d'imapsync — sans OpenSSL XS)"
PERL_DEPS=(libauthen-ntlm-perl libcgi-pm-perl libdata-uniqid-perl libencode-imaputf7-perl
  libfile-copy-recursive-perl libfile-tail-perl libio-socket-inet6-perl libio-socket-ssl-perl libio-tee-perl
  libhtml-parser-perl libmail-imapclient-perl libparse-recdescent-perl libmodule-scandeps-perl
  libreadonly-perl libregexp-common-perl libsys-meminfo-perl libterm-readkey-perl libunicode-string-perl
  liburi-perl libwww-perl libproc-processtable-perl libdigest-hmac-perl libnet-dns-perl)
sudo apt-get update -qq
sudo apt-get install -y -qq --no-install-recommends python3 python3-venv ldap-utils make time "${PERL_DEPS[@]}"
BAD=$(dpkg -l 2>/dev/null | awk '/^ii/ && $2 ~ /^libcrypt-openssl-(rsa|bignum)-perl/ {print $2}')
if [[ -n "$BAD" && -d /opt/zimbra ]]; then
  die "paquets dangereux pour Zimbra présents : $BAD — les retirer (sudo apt-get remove $BAD) puis relancer"
fi

say "2/6 imapsync 2.314 (fourni dans tools/, licence NLPL)"
sudo install -m 755 tools/imapsync /usr/local/bin/imapsync
imapsync --version >/dev/null || die "imapsync ne démarre pas (dépendance Perl manquante ?)"
echo "imapsync $(imapsync --version)"

say "3/6 Environnement Python (.venv)"
[[ -d .venv ]] || python3 -m venv .venv
.venv/bin/pip install -q --upgrade pip
.venv/bin/pip install -q -r requirements.txt

say "4/6 Tests automatiques"
.venv/bin/python -m pytest -q 2>&1 | tail -1

say "5/6 Service systemd zmig"
mkdir -p data
sed -e "s#@USER@#$USER#g" -e "s#@DIR@#$DIR#g" zmig.service | sudo tee /etc/systemd/system/zmig.service >/dev/null
sudo systemctl daemon-reload
sudo systemctl enable zmig >/dev/null
if [[ $START -eq 1 ]]; then
  sudo systemctl restart zmig
  sleep 4
  systemctl is-active --quiet zmig || die "zmig ne démarre pas : journalctl -u zmig -n 50"
fi

say "6/6 Contrôle Zimbra (amavis doit toujours tourner)"
if [[ -d /opt/zimbra ]]; then
  sudo su - zimbra -c 'zmcontrol status' 2>/dev/null | grep -Ei "amavis|mta|antivirus|antispam|mailbox" || true
fi

IP=$(hostname -I | awk '{print $1}')
cat <<EOF

ZMIG installé.
  Dashboard  : http://$IP:8090   utilisateur : admin   mot de passe : $( [[ -f data/ui_password.txt ]] && cat data/ui_password.txt || echo "généré au 1er démarrage dans data/ui_password.txt")
  Service    : sudo systemctl status|restart|stop zmig    journal : journalctl -u zmig -f
  Étape suivante (OBLIGATOIRE avant une vraie migration) : ./scripts/prepare-zimbra-target.sh
  Puis : voir CLAUDE.md, section « Déroulé sur une nouvelle VM ».
EOF
