# unchk-offline

![Version](https://img.shields.io/badge/Version-2.2.0-0072BC)
![Python](https://img.shields.io/badge/Python-3.8%2B-00A651?logo=python&logoColor=white)
![Dependencies](https://img.shields.io/badge/Dependances-0%20stdlib-F7941D)
![Platform](https://img.shields.io/badge/OS-Windows%20%7C%20macOS%20%7C%20Linux-lightgrey)
![License](https://img.shields.io/badge/Licence-MIT-blue)
[![GitHub](https://img.shields.io/badge/GitHub-Tarikshiba-181717?logo=github&logoColor=white)](https://github.com/Tarikshiba)
[![Portfolio](https://img.shields.io/badge/Portfolio-tarikshiba.github.io-0072BC?logo=googlechrome&logoColor=white)](https://tarikshiba.github.io/)

Télécharge et range automatiquement tes cours de la plateforme Moodle de l'UN-CHK pour réviser hors-ligne, au choix via une interface graphique locale ou un terminal animé aux couleurs de l'UN-CHK.

L'outil fonctionne pour toutes les filières de l'UN-CHK (SIMAC, IDA, MAI, MIC, MIO, SJPA, SEG, ANG, de la Licence 1 au Master 2). Il détecte automatiquement ta vraie filière, tes UE et tes matières depuis ta plateforme de formation.

> **Nouveautés de la v2.2.0** ([Télécharger la dernière version](https://github.com/Tarikshiba/unchk-offline/releases/latest)) :
> - **Vidéos de TD BigBlueButton** : téléchargement en flux `.mp4`/`.webm` + transcription du chat `.md`, rangés automatiquement dans `Enregistrements/CM/` et `Enregistrements/GRP-x/` (bascule automatique du groupe actif Moodle pour tous les groupes et prise en charge des formats Vidéo et Présentation).
> - **Pause et reprise fiable** : fichiers partiels `.part` repris par HTTP `Range` même après coupure réseau ou fermeture complète du programme, bouton **Mettre en pause** (Web) et `Ctrl+C` propre (terminal).
> - **Sélection fine** : cartes matières façon Moodle, choix **chapitre par chapitre** ou **vidéo par vidéo** (avec retéléchargement `(v2)` si besoin), compteurs réels (`Vidéo 1/3`, `Chapitre 1/3`) et file d'attente détaillée.
> - **Mises à jour et signalement intégrés** : notification automatique dès qu'une nouvelle release GitHub ou une annonce est publiée, guides illustrés intégrés et bouton **Signaler un bug** (WhatsApp / Email pré-rempli sans jamais exposer ton cookie).

<p align="center">
  <img src="docs/preview-gui.png" alt="Interface graphique locale unchk-offline" width="880" />
</p>

<details>
<summary>Voir aussi l'aperçu du mode Terminal coloré et animé</summary>
<p align="center">
  <img src="docs/preview-cli.svg" alt="Aperçu du terminal animé unchk-offline" width="840" />
</p>
</details>

---

## Ce que fait unchk-offline

Au lieu d'ouvrir 200 liens Moodle un par un, le programme télécharge l'ensemble de tes supports et construit cette arborescence :

```text
Cours_UNCHK/
├── UE 1 - Système et Administration/
│   ├── Système d'exploitation 2/
│   │   ├── Index_du_cours.md          <-- Sommaire complet + liens QCM et salle de TD
│   │   ├── 00 - General/
│   │   │   └── A propos.pdf
│   │   ├── 01 - Généralités, Shell, commandes.../
│   │   │   ├── Support de cours.html  <-- Livre Moodle lisible hors-ligne (images incluses)
│   │   │   ├── Ressources/            <-- PDF complémentaires
│   │   │   └── Exercices/             <-- Sujets de TD / Labs (.pdf, .docx) + énoncés (.md)
│   │   ├── Enregistrements/           <-- Vidéos BigBlueButton (.mp4) + chat (.md) rangés par groupe
│   │   │   ├── CM/                    <-- Séances Cours Magistral
│   │   │   └── GRP-3/                 <-- Séances de ton groupe de TD
│   │   └── ...
├── UE 2 - Algorithmique et Programmation 2/
└── ...
```

L'application propose deux modes sans aucune dépendance externe (bibliothèque standard Python 3 uniquement). Le mode interface graphique tourne en local sur `127.0.0.1` sous forme d'assistant pas-à-pas en quatre étapes (Connexion Promo + Filière avec guides illustrés, Choix de l'action avec reprise directe d'une pause précédente, Sélection par cartes matières avec filtres `L1` à `M2` / semestre / chapitres / tableau vidéo et dossier natif « Parcourir... », Transfert avec portrait progressif, débit temps réel `Ko/s` et `Mo/s`, file d'attente et mise en pause propre). Le mode terminal reprend exactement les mêmes fonctions aux couleurs de l'UN-CHK (Bleu `#0072BC`, Vert `#00A651`, Orange `#F7941D`) avec retour à l'étape précédente (`r`), mise en pause propre (`Ctrl+C`), reprise persistante après redémarrage, choix par chapitre ou par vidéo, raccourci de signalement (`s`) et menu final en boucle sans ressaisir son cookie.

Les livres Moodle sont enregistrés en `.html` autonomes avec images embarquées en base64 et scripts actifs supprimés. Les enregistrements vidéo BigBlueButton des salles de TD sont classés automatiquement dans `Enregistrements/CM/` et `Enregistrements/GRP-x/` en `.mp4`/`.webm` en flux direct vers disque avec mise en pause et reprise automatique en cas de coupure, accompagnés de la transcription du chat en `.md`. Tu peux choisir séance par séance (par exemple uniquement la vidéo d'hier), forcer un retéléchargement en `(v2)` sans écraser l'ancien fichier, filtrer par niveau (`L1` à `M2`) ou semestre, ou activer le mode veille pour récupérer chaque nouvelle vidéo dès sa publication tant que ton PC reste allumé.

Tes préférences (promo, filière, URL Moodle, dossier de destination et état de reprise) sont mémorisées localement dans `~/.unchk-offline/config.json` (partagé entre le web et le terminal, sans jamais enregistrer `MoodleSession`). Au lancement, l'application vérifie discrètement (en HTTPS, sans cookie et sans bloquer hors-ligne) si une nouvelle version GitHub ou une annonce est disponible. Les noms mal encodés sont corrigés automatiquement et les chemins restent courts pour Windows et OneDrive. Si tu relances le programme plus tard dans le semestre, les fichiers et vidéos déjà présents sont ignorés et seuls les ajouts sont téléchargés.

---

## Choisis ta méthode d'utilisation

### Option 1 : Version Windows `.exe` (rien à installer)

Cette option convient si tu viens de recevoir ton ordinateur et que tu ne veux pas installer Python :

1. Ouvre la page [Releases](https://github.com/Tarikshiba/unchk-offline/releases/latest) sur GitHub.
2. Télécharge `unchk-offline-windows.zip`.
3. Fais clic droit sur le fichier `.zip`, puis Extraire tout, puis Extraire.
4. Ouvre le dossier extrait et double-clique sur **unchk-offline.exe** : l'interface graphique s'ouvre dans ton navigateur. Pour le mode terminal avec le `.exe`, ouvre `cmd` dans le dossier et lance `unchk-offline.exe --cli`.

> **Note sur Windows SmartScreen ("Windows a protégé votre ordinateur") :**
> Comme ce projet open-source étudiant ne possède pas de certificat commercial payant, Windows affiche un écran de précaution au premier lancement. Clique sur **Informations complémentaires** puis **Exécuter quand même**.
> Le binaire est compilé automatiquement par GitHub Actions depuis ce code source public (voir [.github/workflows/release.yml](.github/workflows/release.yml)) et publié avec son empreinte `SHA256SUMS.txt`. Si tu veux zéro alerte Windows, utilise l'Option 2 ci-dessous.

### Option 2 : Interface graphique par double-clic (avec Python)

1. Installe Python 3 si besoin (voir la section Installer Python plus bas).
2. En haut à droite de cette page GitHub, clique sur **Code** puis **Download ZIP**, et extrais le dossier.
3. Double-clique sur **Lancer_Interface.bat** sous Windows, ou lance `./lancer_interface.sh` sous macOS / Linux.
4. L'interface graphique s'ouvre dans ton navigateur.

### Option 3 : Mode Terminal coloré et animé

```bash
git clone https://github.com/Tarikshiba/unchk-offline.git
cd unchk-offline
python unchk_offline.py
```

Sous macOS et Linux, utilise `python3 unchk_offline.py`.

---

## Récupérer l'URL et MoodleSession (15 secondes)

Attention : ne reste pas sur l'ENT (`ent.unchk.sn`). Ouvre d'abord ta plateforme de formation Moodle :

1. Connecte-toi à ton ENT UN-CHK (`https://ent.unchk.sn`).
2. Dans le menu de gauche, clique sur **Formation** (repère 1) puis **Plateformes de formation** (repère 2).
3. Dans le tableau « Liens des plateformes », clique sur le lien en vert de ta filière et promo (repère 3, par exemple `LSIMAC - L1 - Promo 13`, ou ton lien IDA, MAI, MIC, MIO, SJPA, SEG). Tu peux aussi cliquer sur l'icône verte dans Actions.

<p align="center">
  <img src="docs/guide-ent.png" alt="Parcours ENT : Formation, Plateformes de formation, Lien vert" width="840" />
</p>

4. Ta plateforme Moodle s'ouvre sur le Tableau de bord (`https://xxxxx.unchk.sn/my/`).
5. Copie l'adresse dans la barre du haut (par exemple `https://istne0fgp135.unchk.sn`). Même si tu laisses `/my/` ou `/my/courses.php` à la fin, le script nettoie l'adresse tout seul.
6. Toujours sur cette page Moodle, ouvre les outils du navigateur :
   - Méthode universelle : fais un **clic droit n'importe où sur la page** puis clique sur **Inspecter** (ou `Ctrl + Shift + I`).
   - Au clavier : appuie sur **F12** (sur certains PC portables où `F12` règle le volume ou le mode avion, utilise **Fn + F12** ou le clic droit).
7. Dans le panneau qui s'ouvre :
   - Chrome, Brave, Edge : clique sur l'onglet **Application** (repère 1, clique sur `>>` s'il est caché), déroule **Cookies** à gauche, puis clique sur `https://...unchk.sn` (repère 2).
   - Firefox : onglet **Stockage**, puis **Cookies**, puis `https://...unchk.sn`.
8. Repère la ligne **MoodleSession** (repère 3), double-clique sur sa Valeur (exemple fictif : `a1b2c3d4e5f6g7h8i9j0k1l2m3`) et copie-la avec `Ctrl + C`.

<p align="center">
  <img src="docs/guide-cookie.png" alt="Trouver le cookie MoodleSession dans les outils développeur" width="840" />
</p>

Le cookie `MoodleSession` est un jeton temporaire qui prouve à Moodle que tu es connecté dans ton navigateur. Il expire dès que tu te déconnectes.

---

## Installer Python sur Windows (pour Options 2 et 3)

Ouvre le menu Démarrer, tape `cmd`, clique sur Invite de commandes puis lance `python --version`. Si `Python 3.x.x` s'affiche, passe à la suite.

Sinon, télécharge Python sur [python.org/downloads](https://www.python.org/downloads/) et lance l'installeur. Avant de cliquer sur Install Now, coche impérativement la case **Add python.exe to PATH** tout en bas de la première fenêtre.

---

## Lire les cours hors-ligne et mettre à jour

- Fichiers `.pdf` et `.docx` : ouvrables avec ton lecteur habituel.
- Fichiers `.html` (livres Moodle) : double-clic pour les lire dans ton navigateur sans connexion, images incluses. Pour obtenir un PDF, fais `Ctrl + P` puis Enregistrer au format PDF.
- `Index_du_cours.md` : sommaire de la matière avec les liens vers les QCM Moodle et la salle de TD BigBlueButton.
- Mise à jour : relance le programme vers le même dossier. Les fichiers déjà présents sont ignorés et seuls les nouveaux supports sont téléchargés.

---

## Options en ligne de commande

```bash
# Ouvrir l'interface graphique locale
python unchk_offline.py --gui

# Lister tes UE et cours sans télécharger
python unchk_offline.py --url https://istne0fgp135.unchk.sn --list-only

# Télécharger des cours précis (ex: numéros 1 à 12) avec 6 téléchargements en parallèle
python unchk_offline.py -u https://istne0fgp135.unchk.sn -o "./Semestre2" -c "1-12" -w 6

# Télécharger uniquement les vidéos BigBlueButton du semestre en cours
python unchk_offline.py -u https://istne0fgp135.unchk.sn --semester current --recordings-only

# Activer le mode veille vidéo (vérifie toutes les 25 minutes tant que le PC reste allumé)
python unchk_offline.py -u https://istne0fgp135.unchk.sn --semester current --watch 25

# Passer le cookie via variable d'environnement
export MOODLE_SESSION="votre_cookie_ici"
python unchk_offline.py -u https://istne0fgp135.unchk.sn -c all
```

| Option | Description |
|---|---|
| `--gui` | Lance l'interface graphique web locale (`http://127.0.0.1:8765`) |
| `--cli` | Force le mode terminal animé (utile avec `unchk-offline.exe`) |
| `--port` | Port local pour `--gui` (défaut : `8765`) |
| `-u`, `--url` | URL HTTPS de ta plateforme Moodle UN-CHK |
| `-o`, `--output` | Dossier de destination (défaut : `./Cours_UNCHK`) |
| `-c`, `--courses` | Sélection : `all`, `1,3,5-10`, ou `/motcle` |
| `--semester` | Filtre semestre : `current` (en cours), `all` (tous), ou `S1`, `S2`... |
| `--recordings` | Télécharge aussi les vidéos BigBlueButton (`CM` et groupes) |
| `--recordings-only` | Télécharge uniquement les vidéos BigBlueButton sans les documents |
| `--no-chat` | Ne sauvegarde pas la transcription du chat (`.md`) à côté des vidéos |
| `--watch [MINUTES]` | Mode veille : scanne les nouvelles vidéos toutes les N minutes (défaut : `25`) |
| `-w`, `--workers` | Nombre de cours en parallèle (défaut : `4`, max `8` ou `2` avec vidéos) |
| `--list-only` | Affiche uniquement tes UE et cours sans télécharger |
| `--no-inline-images` | N'embarque pas les images en base64 dans les `.html` |
| `--no-anim` | Désactive les animations du terminal |

---

## Dépannage rapide

<details>
<summary>« 'python' n'est pas reconnu » sur Windows</summary>

Relance l'installeur Python pour cocher **Add python.exe to PATH**, essaie `py unchk_offline.py`, ou utilise l'Option 1 (`.exe`).
</details>

<details>
<summary>« Session invalide ou expirée »</summary>

Vérifie que tu as saisi l'URL HTTPS de ta plateforme Moodle (`https://xxxxx.unchk.sn`) et pas `ent.unchk.sn`. Actualise la page Mes cours dans ton navigateur puis recopie la valeur à jour de `MoodleSession`.
</details>

<details>
<summary>Certains cours (Altissia, Cisco NetAcad) ou sections sont vides</summary>

Les plateformes externes indépendantes de Moodle ont leur propre connexion : `unchk-offline` enregistre leur lien `.url` et tout ce qui est hébergé sur Moodle. Si une matière contient peu de fichiers, l'enseignant ne les a pas encore publiés : relance l'outil plus tard.
</details>

---

## Sécurité et mention légale

Tout s'exécute en local sur ta machine, sans serveur tiers. L'interface web écoute uniquement sur `127.0.0.1` avec vérification stricte des en-têtes `Host` et `Origin`, jeton anti-CSRF comparé en temps constant, politique CSP avec nonce par requête, limitation du nombre de tentatives de connexion et limite de taille des requêtes.

Les requêtes vers Moodle imposent HTTPS (TLS 1.2 minimum) et bloquent les redirections vers des adresses locales ou privées. Le cookie `MoodleSession` reste en mémoire uniquement et n'est jamais envoyé vers le serveur vidéo externe (`classevirtuelle.unchk.sn`), ni vers GitHub lors de la vérification optionnelle des mises à jour. Les fichiers `.html` sauvegardés hors-ligne sont nettoyés des balises `<script>` et protégés par une meta CSP restrictive, les fichiers `video.xml` sont analysés sans entités externes (anti-XXE), et le bouton de signalement masque automatiquement tout cookie ou chemin utilisateur. Ne partage jamais ton cookie et pense à te déconnecter puis reconnecter sur Moodle après usage.

Cet outil sert uniquement à un usage personnel et pédagogique. Les supports de cours, exercices et ressources restent la propriété intellectuelle de l'UN-CHK et de leurs auteurs : ne publie jamais les cours téléchargés sur Internet ou sur GitHub.

---

## Auteur

Développé par **Tarik Shiba**, étudiant en Cybersécurité (SIMAC, UN-CHK).

[![Portfolio](https://img.shields.io/badge/Portfolio-tarikshiba.github.io-0072BC?style=for-the-badge&logo=googlechrome&logoColor=white)](https://tarikshiba.github.io/)
[![GitHub](https://img.shields.io/badge/GitHub-Tarikshiba-181717?style=for-the-badge&logo=github&logoColor=white)](https://github.com/Tarikshiba)

---

## Contribuer et licence

Les suggestions, remontées de bugs et Pull Requests sont les bienvenues.
Distribué sous licence **MIT**, voir [LICENSE](LICENSE).
