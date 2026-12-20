# ZMIG — migration Zimbra → Zimbra

Plateforme (backend FastAPI + dashboard web) qui tourne **uniquement sur le site cible** et pilote
toute la migration. Le site source (production) n'est utilisé **qu'en lecture**.

## Installation (machine Zimbra CIBLE)

```bash
git clone https://github.com/slim-abdelghaffar/Zmig.git zmig && cd zmig
./install.sh --no-start                 # paquets, imapsync 2.314, venv, tests, service systemd
./scripts/prepare-zimbra-target.sh      # redolog + sauvegardes de la cible (place disque x2 sinon)
sudo systemctl start zmig               # http://<ip-cible>:8090 — admin / data/ui_password.txt
```

Service : `sudo systemctl start|stop|restart zmig`, journal : `journalctl -u zmig -f`.
Ne pas lancer `run.sh` en parallèle (même port 8090). Tests : `.venv/bin/python -m pytest -q`.
**Lire `CLAUDE.md`** (règles de protection, stockage, déroulé) et `docs/REMARQUES.md` (points ouverts).

## Premier paramétrage (onglet « Configuration des sites »)

1. **Répertoire de travail** : pointer `storage_dir` vers le volume de 4,5 To réservé
   (TGZ temporaires, cache imapsync, logs). La base d'état reste dans `ZMIG_HOME`.
2. Site **source** : IP, admin SOAP (7071), IMAP (993/ssl), LDAP
   (`uid=zimbra,cn=admins,cn=zimbra`, mot de passe : `zmlocalconfig -s zimbra_ldap_password`).
3. Site **cible** : mêmes champs (+ port HTTPS utilisateur pour le test de login).
4. « Tester la connexion » sur chaque site (SOAP, LDAP, IMAP admin).

Les mots de passe sont chiffrés en base (clé `data/.secret.key`, mode 600).

## Déroulé

| Phase | Onglet | Ce qui se passe |
|---|---|---|
| 1 | Découverte | Inventaire complet de la source (domaines, COS, comptes dont système, resources, listes et membres, alias, tailles) |
| 2 | Réplication config | Création des COS / domaines sur la cible, diff de la config globale/serveur, application de la liste blanche |
| 3 | Phase de test | 2-3 comptes : création + hash mdp + synchro initiale, checklist (hash identique, login cible, comptages), validation manuelle |
| 4-5 | Comptes & synchro | Création (par domaine ou global) puis synchro initiale (imapsync + TGZ), en parallèle, retry auto |
| 6 | Delta | Détection des boîtes qui ont changé (lecture des compteurs de dossiers source, 60 s) → liste « Delta nécessaire » et delta immédiat de ces comptes ; delta de sécurité des autres toutes les 60 min |
| 7 | Services | Ping, ports, `GetServiceStatusRequest` côte à côte |
| 8 | Surveillance | Scan périodique de la source, diff avec l'inventaire, notification immédiate |
| 9 | Bascule | Contrôles automatiques + checklist manuelle + procédure IP (rien d'automatique) |
| — | Migration automatique | Domaine après domaine sans intervention : création, synchro, vérification, delta ; garde-fous disque |
| — | Rapport | Avancement, comptes vérifiés complets / avec écart / en erreur, resynchronisation |

Tant que la phase 3 n'est pas validée, tout lancement en masse affiche un avertissement
et exige une confirmation explicite.

## Garantie lecture seule sur la source

Chaque canal vers la source passe par un point de contrôle unique ; tout le reste lève
`ReadOnlyViolation` (non rejoué) et est journalisé dans `data/logs/source_audit.log`.

| Canal | Contrôle |
|---|---|
| SOAP admin | liste blanche explicite de requêtes de lecture (`Get*`, `Search*`, `Count*`) — `app/safety.py` ; vérifiée **avant** toute connexion |
| REST | `GET /home/<compte>/?fmt=tgz` uniquement ; le fichier est écrit sur le disque cible |
| LDAP | connexion `ldap3` en `read_only=True` ; la classe source n'expose que la recherche |
| IMAP | imapsync ne parle **jamais** directement à la source : il passe par un proxy local (`app/imapproxy.py`) qui réécrit `SELECT` en `EXAMINE` (boîte en lecture seule côté serveur), force `BODY.PEEK`, et refuse STORE, EXPUNGE, APPEND, COPY, MOVE, CREATE, DELETE, RENAME, SUBSCRIBE, ACL, IDLE… Les options imapsync agissant sur host1 (`--delete1`, `--expunge1`…) sont refusées, même saisies à la main |

Toute commande bloquée par le proxy déclenche une notification critique.

## Limites connues (à lire avant la bascule)

- **Pas testé sur un vrai Zimbra.** Validé par des tests automatisés (gardes lecture seule,
  proxy IMAP contre un faux serveur, imapsync réel au travers du proxy, enchaînement
  découverte → config → création → surveillance sur des réponses simulées). La phase 3 est
  là pour valider le comportement réel (notamment l'export/import REST TGZ et le comptage
  `GetFolderRequest` avec un jeton admin) avant tout lancement en masse.
- **Effets inhérents à l'authentification** : un login admin (SOAP/IMAP) peut mettre à jour
  `zimbraLastLogonTimestamp` du compte admin (au plus une fois par
  `zimbraLastLogonTimestampFrequency`, 7 j par défaut) et apparaît dans les logs d'audit de
  la source. C'est inévitable pour toute lecture ; l'outil ne fait aucun login *utilisateur*
  sur la source (le test de login se fait sur la cible ; l'égalité des hash prouve le même mdp).
- **Delta contacts/agenda** : `after:` filtre par date d'élément ; les modifications
  d'éléments anciens sont rattrapées par l'export complet périodique (`tgz_full_every_h`,
  24 h par défaut). Les **suppressions** ne sont pas propagées.
- **Cadence delta** : la détection (`GetFolderRequest` en lecture, un appel par compte et par
  minute, `detect_interval_s`) signale les comptes dont la boîte source a changé depuis leur
  dernière synchro ; seuls ceux-là sont resynchronisés aussitôt (délai typique 1 à 2 min). Les
  comptes illisibles par la détection repassent en rotation classique. Les autres reçoivent un
  delta de sécurité toutes les `delta_sweep_min` minutes. Le journal `source_audit.log` tourne
  (20 × 50 Mo). Dans la fenêtre de bascule les limites sont relevées (`imap_max_cutover`).
- **GAL sync** : le compte est recréé, mais la source de données GAL doit être recréée
  avec `zmgsautil` (point de la checklist de bascule).
- **Partages entre utilisateurs** : les ACL de dossiers mail ne sont pas copiées par imapsync
  (`--syncacls` non activé) ; à vérifier (voir `docs/REMARQUES.md`).
- **Photo de profil** : non migrée pour l'instant (voir `docs/REMARQUES.md`).
- **Config serveur** : seuls les attributs de la liste blanche sont appliqués ; le reste est
  affiché en diff. Si les zimbraId ne peuvent pas être préservés, la cible en attribue de
  nouveaux (repli automatique).
