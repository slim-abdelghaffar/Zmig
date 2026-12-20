# Remarques et points à étudier

Constats du test réel du 20/12/2026 (cible de test 6 vCPU / 12 Go RAM, source = restauration de la
production, 43 domaines, **559 comptes, 818,7 Go de boîtes** — la première découverte n'en voyait que 500 /
772 Go, voir « Découverte coupée à 500 »). Aucune adresse réelle de client ici : les
cas sont décrits de façon anonyme.

## À traiter avant la vraie migration

1. **Photo de profil non migrée.** `thumbnailPhoto` et `jpegPhoto` sont dans `ACCOUNT_STRIP`
   (`app/zimbra/attrs.py`) : valeur binaire mal transportée en SOAP JSON. À faire : la copier par LDAP
   (source lecture, cible écriture) comme le hash du mot de passe, puis vérifier dans le webmail.
2. **Partages de dossiers entre utilisateurs (droits d'accès) à vérifier.** imapsync ne copie pas les
   ACL (`--syncacls` non utilisé) ; le TGZ contient peut-être les droits des dossiers contacts/agenda.
   À tester : partager un dossier mail + un agenda sur la source, migrer, regarder sur la cible.
   Si absent : relire les grants (`GetFolderRequest` donne `acl`) et les recréer (`FolderActionRequest
   op=grant` sur la cible) — les points de montage chez le destinataire suivront.
3. **Comptes non actifs (locked/closed) : chemin TGZ non mesuré.** 109 comptes, 241 Go, mail compris,
   passent par l'export REST TGZ (le plus gros ≈ 32 Go). Mesurer sur 1 gros compte bloqué : durée,
   place temporaire (fichier + import), délai d'import (`rest_import` timeout 2 h).
4. **Porte-documents ajouté le 20/12** (`tgz_types` += `document`). Vérifier sur un compte qui a des
   fichiers que l'import cible les place bien dans Briefcase, sans doublon au delta.
5. **Taille réelle de la source (mesurée sur .33 le 20/12 soir)** : `zmprov gqu` = **818,7 Go** pour
   559 comptes ; disques : store 910 Go utilisés / 1,3 To, `/opt` 202 Go / 417 Go, `/` 10 Go. Les
   « 2,6 To » étaient la taille des disques, pas les boîtes. Contenu (lecture SOAP des dossiers) :
   2,49 M mails, 32 527 contacts, 3 789 rendez-vous, 6 tâches, 11 fichiers de porte-documents.
   **Prévoir sur la vraie cible ≥ 818,7 × 1,3 ≈ 1,1 To sur /opt/zimbra (+10 %).**
   ⚠ **La source a des sauvegardes programmées** (`f` sam 01:00, `i` dim-ven 01:00, `d 1m`, avec
   `--mail-report`) et aucune session de sauvegarde existante : la première incrémentale sera
   convertie en complète (~820 Go vers `/opt/zimbra/backup`, 215 Go libres sur `/opt`) → `/opt` plein,
   Zimbra source arrêté, + forte charge pendant la migration, + rapports envoyés par mail.
   C'est une modification de la source : **décision de l'utilisateur** (ZMIG ne la fait pas). Sur la
   source : `su - zimbra -c "zmschedulebackup -q"` puis, si accord, `zmschedulebackup -F`.
6. **Charge de la source inconnue** (pas d'accès shell pendant le test). Surveiller CPU/IO de la
   source pendant la première grosse vague ; baisser `imap_max_*` si elle souffre.
7. **Dimensionner la vraie cible** : le goulot est la cible (écriture store + index + base + redolog).
   CPU, RAM (≈ 200 Mo par imapsync + mailboxd), disque rapide. Viser < 70 % CPU, < 20 % iowait.
8. **Corbeille : 1 élément manquant sur 2 comptes** (vérification 2mpharma.tn du 20/12 soir :
   32/34 identiques après ajout du porte-documents, 2 écarts `/Trash` src 10 → cible 9 et 3 → 2).
   Hypothèse : élément non-mail supprimé (contact/document/rendez-vous) rangé dans la Corbeille,
   qu'imapsync ne voit pas et que le TGZ n'exporte pas depuis la Corbeille. À confirmer
   (`SearchRequest` types=contact,document,appointment dans `in:trash` sur la source). Impact faible
   (corbeille), mais à trancher avant de promettre « 0 écart ».

## Constats et corrections déjà faites

- **Découverte coupée à 500 comptes** (corrigé le 20/12) : Zimbra répond `more=false` et
  `searchTotal=500` sur une page pleine de `SearchDirectoryRequest` alors qu'il reste des entrées.
  ZMIG s'arrêtait → 59 comptes (46 Go, fin de l'alphabet) invisibles, et alias/listes au-delà de 500
  aussi. `_search_all` continue désormais tant que la page est pleine (test
  `test_search_all_ignores_false_more_on_full_page`). **Contrôle à faire à chaque découverte** : nombre
  de comptes ZMIG = `zmprov -l gaa | wc -l` sur la source, et total = `zmprov gqu`.

- **Redolog** : avec `zimbraRedoLogDeleteOnRollover=FALSE`, chaque message est écrit deux fois et les
  archives ne sont purgées que par les sauvegardes → le disque se remplissait 2× plus vite. Le
  changement de cet attribut **ne prend effet qu'au redémarrage de mailboxd**. Automatisé dans
  `scripts/prepare-zimbra-target.sh`.
- **Sauvegardes programmées de la cible** (01:00) : auraient recopié tout le store migré pendant la
  nuit. Suspendues par le script de préparation, à restaurer après (`--restore`).
- **Messages perdus sans erreur** : sans `--addheader`, imapsync ignore les messages sans Message-ID
  (cas réel : 2 messages dans une boîte de 777) ; sans `--syncduplicates`, il ne copie qu'un exemplaire
  des doublons d'un dossier. Les deux options sont maintenant par défaut. Un delta récupère les
  messages manquants des comptes déjà migrés (vérifié).
- **Gros message en échec** (13 Mo) : `timeout waiting 120s for data from server` quand la cible est
  saturée → `--timeout2 600`.
- **Perl OpenSSL système** : `libcrypt-openssl-rsa-perl` + `-bignum-perl` (pour imapsync) ont cassé
  amavis/MTA sur la cible. imapsync fonctionne sans eux. `install.sh` les refuse.
- **Dashboard** : l'option « enchaîner la synchro » et le défilement des tableaux étaient réinitialisés
  par le rafraîchissement toutes les 5 s ; le navigateur gardait l'ancien `app.js` en cache.
  Corrigé (état conservé, DOM réécrit seulement si changement, `?v=` + `Cache-Control: no-cache`).
- **Fausses alertes de surveillance** : `zimbraNetworkRealtimeActivation` et
  `zimbraFeatureActualUsageCount` (licence) changent seuls → ajoutés aux attributs volatils.
- **Élément « manquant » dans la corbeille** : la corbeille Zimbra contient aussi des éléments non-mail
  (fichiers, contacts supprimés) invisibles en IMAP ; avec le porte-documents migré, l'écart doit
  disparaître — à confirmer par la vérification.
- **galsync** : son carnet `_zimbra` n'est pas comparé (régénéré par `zmgsautil` à la bascule).

## Idées d'amélioration (non urgentes)

- Découper en 8 tranches (`imapsync_split_parts`) les boîtes > 30 Go pour raccourcir la fin.
- Suppressions sur la source après la copie : non propagées (la cible garde un peu plus). Option
  `--delete2` à étudier pour le dernier delta de bascule seulement.
- Rapport exportable (CSV/PDF) pour le client : comptes, volumes, résultat de la vérification.
- Notifications e-mail/webhook à configurer (onglet Configuration) avant une nuit sans surveillance.
- Le délai du worker est constant ; un réglage automatique selon CPU/iowait de la cible serait utile.
