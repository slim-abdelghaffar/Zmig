#!/usr/bin/env bash
# Préparation du Zimbra CIBLE avant une migration (jamais sur la source !).
#
#   ./scripts/prepare-zimbra-target.sh           applique (en demandant confirmation)
#   ./scripts/prepare-zimbra-target.sh --status  affiche l'état sans rien changer
#   ./scripts/prepare-zimbra-target.sh --restore remet le planning de sauvegarde et le redolog d'origine
#
# Pourquoi : Zimbra écrit chaque message deux fois (store + redolog). Avec
# zimbraRedoLogDeleteOnRollover=FALSE les archives redolog ne sont purgées que par les sauvegardes :
# pendant une migration la place disque nécessaire DOUBLE (mesuré le 20/12 : 15 Go de redolog pour
# 9 Go de mails). Les sauvegardes programmées (01:00) recopient en plus tout le store migré.
# Après la migration : --restore, puis une sauvegarde complète (zmbackup -f -a all).
set -euo pipefail
STATE_DIR="$(cd "$(dirname "$0")/.." && pwd)/data"
SAVE="$STATE_DIR/zimbra_target_before_migration.txt"
Z() { sudo su - zimbra -c "$*" </dev/null; }  # </dev/null : ne pas avaler l'entrée des boucles while read

[[ -d /opt/zimbra ]] || { echo "Zimbra absent : à lancer sur la machine CIBLE"; exit 1; }
HOST=$(Z zmhostname)

status() {
  echo "Serveur : $HOST"
  Z "zmprov gs $HOST zimbraRedoLogDeleteOnRollover zimbraRedoLogEnabled" | grep -v '^#'
  echo "Archives redolog : $(sudo du -sh /opt/zimbra/redolog/archive 2>/dev/null | cut -f1)"
  echo "Planning de sauvegarde :"; Z "zmschedulebackup -q" 2>/dev/null | sed -n '3,$p' || echo "  (module de sauvegarde absent)"
  df -h /opt/zimbra | tail -1
}

case "${1:-}" in
  --status) status; exit 0 ;;
  --restore)
    [[ -f "$SAVE" ]] || { echo "Rien à restaurer ($SAVE absent)"; exit 1; }
    OLD=$(awk -F': ' '/^zimbraRedoLogDeleteOnRollover/ {print $2}' "$SAVE")
    Z "zmprov ms $HOST zimbraRedoLogDeleteOnRollover ${OLD:-FALSE}"
    # Lignes « f 0 1 * * 6 -a all », « i 0 1 * * 0-5 », « d 1m 0 0 * * * » : type, [rétention], cron, options
    grep -E '^\s+[fid] ' "$SAVE" | while read -r type rest; do
      ret=""
      if [[ $type == d ]]; then read -r ret rest <<<"$rest"; fi
      read -r c1 c2 c3 c4 c5 opts <<<"$rest"
      Z "zmschedulebackup -A $type $ret '$c1 $c2 $c3 $c4 $c5' $opts"
    done
    echo "Restauré. Redémarrer mailboxd pour le redolog (zmmailboxdctl restart), puis faire une sauvegarde complète."
    status; exit 0 ;;
esac

status
echo
echo "Va : 1) sauvegarder l'état actuel dans $SAVE"
echo "     2) zimbraRedoLogDeleteOnRollover=TRUE (le redolog n'est plus archivé)"
echo "     3) supprimer les archives redolog FERMÉES (inutiles hors restauration ponctuelle)"
echo "     4) suspendre les sauvegardes programmées (zmschedulebackup -F)"
echo "     5) redémarrer mailboxd (≈1 min de coupure webmail/IMAP sur la CIBLE) pour appliquer 2)"
read -r -p "Continuer ? [o/N] " ok
[[ "$ok" == [oOyY]* ]] || { echo "Annulé."; exit 1; }

mkdir -p "$STATE_DIR"
{ echo "# $(date -Is) $HOST"; Z "zmprov gs $HOST zimbraRedoLogDeleteOnRollover"; Z "zmschedulebackup -q" 2>/dev/null; } > "$SAVE"
Z "zmprov ms $HOST zimbraRedoLogDeleteOnRollover TRUE"
sudo find /opt/zimbra/redolog/archive -maxdepth 1 -name 'redo-*.log' -type f -print0 |
  while IFS= read -r -d '' f; do sudo fuser -s "$f" </dev/null || { sudo rm -f -- "$f" </dev/null; echo "supprimé : $f"; }; done
Z "zmschedulebackup -F" 2>/dev/null || true
Z "zmmailboxdctl restart"
echo; status
echo "État d'origine sauvegardé dans $SAVE (restauration : $0 --restore)."
