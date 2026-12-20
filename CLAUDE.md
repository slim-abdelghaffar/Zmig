# ZMIG — instructions pour Claude Code

ZMIG migre un Zimbra **source** vers un Zimbra **cible** (comptes, mots de passe identiques, mails,
contacts, agenda, tâches, porte-documents, listes, alias, puis delta continu jusqu'à la bascule).
Backend FastAPI + dashboard web (port 8090), **installé et exécuté sur la machine Zimbra CIBLE uniquement**.
L'utilisateur parle français : répondre en français, simplement, avec des chiffres concrets.

## 1. Règles absolues (à respecter avant toute action)

1. **La source est en LECTURE SEULE.** Jamais d'écriture, de modification, de login utilisateur, de
   `zmprov ms`, de redémarrage sur la source. Tout passe par `app/safety.py` :
   SOAP = liste blanche `Get*/Search*/Count*` ; REST = `GET /home/<compte>/?fmt=tgz` uniquement ;
   LDAP `read_only=True` ; IMAP via le proxy local `app/imapproxy.py` (SELECT→EXAMINE, BODY.PEEK,
   STORE/EXPUNGE/APPEND/COPY/MOVE… refusés). Ne jamais affaiblir ces gardes ; ne jamais passer d'option
   imapsync `*1` hors liste blanche (`--delete1`, `--expunge1`… interdits).
2. **Hôtes interdits** : `10.10.10.10` = production réelle → **aucune connexion, par aucun moyen** (même
   ping, même « pour vérifier »). Liste dans `safety.FORBIDDEN_HOSTS` (+ `ZMIG_FORBIDDEN_HOSTS=a,b`).
   Utiliser des IP, pas les noms (un nom peut résoudre vers la production). Avant de contacter un hôte
   que l'utilisateur n'a pas explicitement donné : demander.
3. **Avant de se connecter à la source**, faire vérifier par l'utilisateur sur la source :
   `ss -tn | grep 10.10.10.10` doit être vide (la source est une restauration de la production).
4. **Ne jamais installer de module Perl système lié à OpenSSL sur une machine Zimbra**
   (`libcrypt-openssl-rsa-perl`, `libcrypt-openssl-bignum-perl`…) : ils ont arrêté amavis, antispam,
   antivirus et MTA sur la cible (libcrypto 3.0 système vs 3.3 Zimbra). `install.sh` les refuse.
   Après tout ajout de paquet Perl : `zmcontrol status` (amavis doit tourner).
5. **Ne pas arrêter un processus qu'on n'a pas lancé** (ex. un `run.sh` lancé par l'utilisateur dans son
   terminal) sans le lui demander. Vérifier `pgrep -af "uvicorn app.main"` avant de (re)démarrer.
6. **Redémarrer ZMIG seulement quand aucun job ne tourne** (sinon les imapsync en cours sont coupés et
   une tentative est consommée) : `SELECT count(*) FROM jobs WHERE status='running'` doit valoir 0.
7. **Disque de la cible** : ne jamais laisser le store Zimbra se remplir (Zimbra cible s'arrête).
   Vérifier `df -h /opt/zimbra` avant toute vague ; voir § 4.
8. Ne jamais committer `data/` (base SQLite avec mots de passe chiffrés, `.secret.key`,
   `ui_password.txt`), ni de mot de passe, ni d'adresse e-mail réelle de client.
9. Toute suppression (`rm`) doit viser des fichiers nommés et vérifiés (`fuser`), pas une boucle/glob
   non résolu.

## 2. Déroulé sur une nouvelle VM (le plus rapide)

```bash
git clone https://github.com/slim-abdelghaffar/Zmig.git zmig && cd zmig
./install.sh --no-start                 # paquets, imapsync 2.314 (tools/), venv, tests, service systemd
./scripts/prepare-zimbra-target.sh      # redolog + sauvegardes de la CIBLE (voir § 4), demande confirmation
sudo systemctl start zmig               # puis http://<ip-cible>:8090, admin / data/ui_password.txt
```
Puis dans le dashboard, dans l'ordre :
1. **Configuration des sites** : `storage_dir` → le gros volume ; site source (IP, admin SOAP 7071,
   IMAP 993/ssl, LDAP `uid=zimbra,cn=admins,cn=zimbra` + `zmlocalconfig -s zimbra_ldap_password`) ;
   site cible idem. « Tester la connexion » des deux côtés (SOAP, LDAP, IMAP).
2. **1. Découverte** (lecture seule) → domaines, COS, comptes, tailles. **Contrôler** que le nombre de
   comptes = `zmprov -l gaa | wc -l` sur la source et le total = `zmprov gqu` (cf. bug « 500 »).
3. **2. Réplication config** → COS, domaines, liste blanche d'attributs.
4. **3. Phase de test** : 2-3 comptes, checklist, **Valider** (sinon chaque lancement en masse
   redemande une confirmation).
5. **Migration automatique** : cocher les domaines (aucun = tous) → **Démarrer**. Ensuite plus rien à
   faire : domaine après domaine, création + synchro initiale + vérification + delta activé.
   L'utilisateur peut partir (il l'a demandé explicitement : la migration ne doit pas attendre ses avis).
6. **Rapport de migration** : avancement, comptes vérifiés complets / avec écart / en erreur.
7. Bascule : onglet **9** (checklist, `zmgsautil` pour la GAL, statuts source réappliqués).

Vérifications rapides pendant une vague (lecture seule, sur la cible) :
```bash
journalctl -u zmig -f
df -h /opt/zimbra; free -m; vmstat 5 3                       # CPU, iowait, swap
.venv/bin/python -c "import sqlite3;c=sqlite3.connect('file:data/zmig.db?mode=ro',uri=True);print(c.execute(\"select kind,status,count(*) from jobs group by 1,2\").fetchall())"
```

## 3. Architecture (où modifier quoi)

| Fichier | Rôle |
|---|---|
| `app/main.py` | API FastAPI + routes du dashboard (auth Basic, `admin` / `data/ui_password.txt`) |
| `app/safety.py` | **Gardes lecture seule** + hôtes interdits + journal `data/logs/source_audit.log` (rotation 20×50 Mo) |
| `app/imapproxy.py` | Proxy IMAP lecture seule entre imapsync et la source |
| `app/imapsync.py` | Ligne de commande imapsync (source via proxy, cible en direct), `kill_all()` d'urgence |
| `app/jobs.py` | File de jobs en base, workers (`workers`), retry exponentiel (`max_attempts`), reprise au redémarrage |
| `app/scheduler.py` | Tick 10 s : détection, delta, surveillance, services, disque, migration automatique |
| `app/autopilot.py` | **Migration automatique domaine par domaine** + avancement/ETA (`progress()`) |
| `app/verify.py` | **Vérification de complétude** : éléments par dossier source vs cible (`AccountCheck`) |
| `app/detect.py` | Détection « delta nécessaire » : empreinte `GetFolderRequest` (n, s, i4ms, i4next) |
| `app/phases/sync.py` | Synchro initiale/delta : imapsync (mail) + TGZ REST (contacts, agenda, tâches, documents) |
| `app/phases/accounts.py` | Création des comptes (attributs LDAP, zimbraId préservé, hash du mot de passe, alias, identités) |
| `app/phases/discovery.py` | Inventaire source + surveillance (diff périodique, attributs volatils ignorés) |
| `app/settings.py` | Réglages par défaut (`TUNING_DEFAULTS`) ; surcharge en base via l'onglet Configuration |
| `app/static/app.js` | Dashboard sans dépendance ; rafraîchi toutes les 5 s (ne réécrit le DOM que si le HTML change) |
| `install.sh`, `scripts/prepare-zimbra-target.sh` | Installation, préparation du Zimbra cible |
| `tools/imapsync` | imapsync 2.314 (NLPL), version testée |

Chemin d'un compte : `create_account` (prio 20) → `initial_sync` (50) → `delta_sync` (60 si changement
détecté, 80 balayage de sécurité). Priorité plus petite = traitée d'abord ; bouton manuel = 40.

Développement :
```bash
.venv/bin/python -m pytest -q            # doit rester vert (63 tests au 20/12/2026)
```
Pas de Node sur les machines Zimbra : pour vérifier la syntaxe de `app.js`, utiliser QuickJS en pip
dans un dossier temporaire (`pip install --target /tmp/x quickjs` puis `new Function(src)`).
Après modification de `app/static/*`, incrémenter `?v=` dans `index.html` (cache navigateur).
Les fichiers statiques sont relus à chaque requête (pas besoin de redémarrer) ; le Python, si.

## 4. Stockage — à dimensionner AVANT de lancer

Mesures réelles (test du 20/12/2026, cible 6 vCPU / 12 Go RAM) :

| Poste | Taille |
|---|---|
| Store Zimbra cible | ≈ taille des boîtes source (pas de compression) |
| Index | ≈ +10 à 15 % |
| **Redolog** | **≈ +100 %** si `zimbraRedoLogDeleteOnRollover=FALSE` (archives jamais purgées sans sauvegarde) |
| Sauvegarde programmée (01:00) | recopie tout le store migré dans `/opt/zimbra/backup` |
| TGZ temporaires (`storage_dir/tgz`) | jusqu'à 3 (10 en fenêtre de bascule) exports simultanés ; supprimés dès l'import |

Donc : lancer `scripts/prepare-zimbra-target.sh` (redolog non archivé + sauvegardes suspendues +
redémarrage mailboxd), prévoir **taille source × 1,3** sur `/opt/zimbra` + 10 % de marge, et pointer
`storage_dir` vers un volume ayant la place du plus gros compte non actif (TGZ). Après la migration :
`scripts/prepare-zimbra-target.sh --restore` puis `zmbackup -f -a all`.

Garde-fous en place : la migration automatique saute un domaine qui ne tient pas
(`autopilot_disk_factor`, défaut 1,3), met les workers en pause sous `autopilot_min_free_gb` (15 Go)
et tue les imapsync sous la moitié de ce seuil. Les exports TGZ sont refusés sous `disk_alert_pct`.

LVM : sur Ubuntu Server, l'installateur n'attribue souvent que la moitié du groupe de volumes à `/`
(`sudo vgs` → `VFree`). Agrandir à chaud : `sudo lvextend -r -l +100%FREE /dev/ubuntu-vg/ubuntu-lv`.

## 5. Ce qui est migré, et comment on le prouve

| Élément | Comment |
|---|---|
| Mails, dossiers, drapeaux, dates | imapsync `--usecache --syncinternaldates --addheader --syncduplicates` |
| Contacts, agenda, tâches, **porte-documents** | export REST TGZ `types=contact,appointment,task,document` puis import cible |
| Comptes non actifs (locked/closed) | IMAP refusé par la source → tout passe par le TGZ (`message` ajouté) |
| Mot de passe | hash LDAP copié tel quel (même mot de passe, aucun login sur la source) |
| Préférences, filtres, réponse auto, transferts, quotas | attributs LDAP du compte (sauf `ACCOUNT_STRIP`) |
| Identités, signatures | entrées LDAP enfants |
| Alias, listes de diffusion | création cible |

**Preuve** : onglet *Rapport* → « Vérifier tous les comptes migrés » compare, dossier par dossier,
le nombre d'éléments source/cible (`app/verify.py`). Un dossier avec moins d'éléments sur la cible
= écart, avec bouton Resynchroniser. La migration automatique vérifie chaque domaine terminé.
Objectif avant bascule : 0 écart, 0 erreur.

Options imapsync de qualité, **dans la ligne de commande par défaut** (`app/imapsync.py`) :
`--addheader` (messages sans Message-ID, sinon ignorés), `--syncduplicates` (doublons d'un même
dossier, sinon un seul exemplaire), `--timeout2 600` (gros messages vers une cible chargée).

## 6. Performances mesurées (pour estimer)

- 1 imapsync seul : 4 à 4,7 Mo/s (≈ 15 Go/h).
- Vague réelle 33 comptes / 29,7 Go : **34 min, 52 Go/h en moyenne** (pointes 86 Go/h), 8 workers,
  17 connexions IMAP. Goulot = la **cible** (CPU 80 %, iowait 30 %, swap), pas le réseau.
- Petit compte (< 0,2 Go) : ≈ 15 s. Chaque imapsync ≈ 200 Mo de RAM.
- 818,7 Go (559 comptes) sur une cible de cette taille ≈ **16 h**. Plus de workers n'aide que si la cible a de la marge
  (CPU < 70 %, iowait < 20 %, pas de swap).
- Connexions vers la source plafonnées : `imap_max_normal` 12 / `imap_max_cutover` 40 (fenêtre
  `cutover_start`–`cutover_end`, défaut ven 18:00 → lun 08:00). Ce sont des plafonds, pas des cibles.

## 7. Remarques / à étudier

Voir **`docs/REMARQUES.md`** (points ouverts : photo de profil, partages de dossiers, TGZ des comptes
non actifs non mesuré, charge de la source, sauvegardes programmées sur la source, etc.).
