# Omega — Assistant vocal personnel (MVP)

Assistant vocal local (thème violet, style Jarvis) : voix -> Claude Code -> edge-tts.
Tu choisis à quel Claude tu parles : **PC** (Claude Code lancé sur ce PC) ou **VPS**
(Claude Code sur le VPS via SSH). Chaque cible garde sa propre conversation. La page
affiche ton abonnement Claude (Pro, Max...) pour la cible choisie.

## Mode Contrôle (3e cible)

- Les ordres courants (musique, pause, volume, ouvrir un dossier ou une app) s'exécutent
  instantanément sans Claude. La liste est dans `commands.json`, modifiable à chaud.
- Une phrase pas assez proche d'une commande (seuil strict) part à Claude Code PC briefé en
  chef d'orchestre. Sa consigne est dans `control_prompt.md` ; il demande « confirme » avant
  toute action destructive.
- « annule » inverse la dernière action média.
- `CONTROL_PERMISSION_MODE` dans `.env` : vide = même mode que la cible PC.

## Flux

1. Clic sur le bouton : la voix est transcrite par le navigateur (en ligne) ; Whisper
   local (`POST /stt`) sert de secours.
2. Le texte part vers la cible choisie (`POST /chat`, `target` = `pc` ou `vps`) : une
   session `claude -p --resume <session>` persistante par cible.
3. La réponse arrive en streaming et est lue à voix haute phrase par phrase
   (`POST /tts`, edge-tts).
4. Une fois la lecture terminée (ou en erreur), le texte transcrit et la réponse
   sont effacés de l'écran ; le front ne garde aucun historique.

## Prérequis

- Python 3.12 (Windows ou Linux)
- Un microphone et Chrome ou Edge (de préférence sur `http://127.0.0.1:8000`)
- Une clé SSH vers le VPS : `ssh 76.13.62.171` doit se connecter sans mot de passe
- Claude Code installé et connecté sur le VPS (binaire attendu :
  `/root/.local/bin/claude`)

## Installation (Windows, pas à pas)

1. Ouvrir un terminal (PowerShell) dans le dossier du projet.
2. Créer et activer l'environnement virtuel (si pas déjà fait) :
   ```powershell
   py -3.12 -m venv .venv
   .venv\Scripts\Activate.ps1
   ```
3. Installer les dépendances figées :
   ```powershell
   pip install -r requirements.txt
   ```
4. Copier le fichier d'exemple d'environnement puis le compléter :
   ```powershell
   copy .env.example .env
   notepad .env
   ```
5. Lancer le serveur :
   ```powershell
   uvicorn app:app --host 127.0.0.1 --port 8000
   ```
   Le modèle Whisper est pré-chargé en arrière-plan au démarrage (premier lancement :
   téléchargement du modèle `small`, ~500 Mo).
6. Ouvrir `http://127.0.0.1:8000/` dans le navigateur.

Si des accents s'affichent mal ou provoquent une erreur dans la console (encodage
cp1252), l'app force déjà l'UTF-8 ; en complément tu peux lancer `set PYTHONUTF8=1`
(PowerShell : `$env:PYTHONUTF8=1`) avant `uvicorn`.

## Configuration (`.env`)

| Variable | Rôle |
|---|---|
| `VPS_HOST` | Hôte SSH du VPS (ex. `76.13.62.171`) |
| `VPS_CLAUDE_BIN` | Chemin de Claude Code sur le VPS (ex. `/root/.local/bin/claude`) |
| `VPS_WORKDIR` | Dossier de travail de Claude sur le VPS |
| `VPS_PERMISSION_MODE` | Mode de permissions passé à Claude. Vide = réglages du VPS |
| `PC_CLAUDE_BIN` | Claude Code du PC. Vide = `claude` du PATH |
| `PC_WORKDIR` | Dossier de travail de Claude sur le PC (défaut : dossier utilisateur) |
| `PC_PERMISSION_MODE` | Mode de permissions côté PC. Vide = réglages du PC |
| `VOICE_PROMPT` | Consigne « réponds à l'oral » (`none` = désactivée) |
| `PLAN_CACHE_TTL` | Cache de l'abonnement affiché, en secondes (défaut 600) |
| `CLAUDE_REPLY_TIMEOUT` | Délai maximal d'attente d'une réponse, en secondes |

**Attention** : `VPS_PERMISSION_MODE=bypassPermissions` donne à la voix un accès
root total au VPS (toute phrase mal transcrite ou détournée peut exécuter des
commandes). À éviter sauf besoin explicite. Comme Claude tourne en root, Omega ajoute alors
`IS_SANDBOX=1` à la commande, sans quoi Claude Code refuse ce mode.

## Conversation continue

La conversation se poursuit d'un message à l'autre : l'identifiant de session
Claude est persisté dans `pc_session.json` et `vps_session.json`. Supprimer l'un
de ces fichiers démarre une nouvelle conversation pour la cible correspondante.

## Lancement Windows (start.bat)

Une fois l'installation terminée, double-cliquer sur `START.BAT` à la racine du
projet. Le script :

1. se place dans son propre dossier (fonctionne depuis n'importe quel lecteur) ;
2. force `PYTHONUTF8=1` pour éviter les problèmes d'accents dans la console ;
3. vérifie que `.env` existe, sinon affiche un avertissement et s'arrête ;
4. active `.venv\Scripts\activate.bat` s'il existe (sinon utilise le Python du PATH) ;
5. ouvre Omega dans une fenêtre Edge sans onglets de 1280×720 (après 3 s ; taille réglable en haut du script avec `OMEGA_WIDTH` et `OMEGA_HEIGHT`) ;
6. lance `python -m uvicorn app:app --host 127.0.0.1 --port 8000`.

`Ctrl+C` dans la fenêtre arrête le serveur. Le script ne crée ni ne modifie aucun
fichier.

## Installation (Linux / dev)

```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env
uvicorn app:app --host 127.0.0.1 --port 8000
```

## Utilisation

Ouvrir `http://127.0.0.1:8000` dans **Chrome ou Edge** (reconnaissance vocale en ligne,
bien plus précise que Whisper).

1. Un clic sur le bouton violet (ou la touche Espace) démarre l'écoute ; l'envoi part
   tout seul quand tu t'arrêtes de parler. Le texte reconnu s'affiche en direct.
   Re-cliquer pendant l'écoute l'arrête (et envoie ce qui a été dit).
   **Ctrl+Alt+V** fait la même chose depuis n'importe quelle fenêtre (raccourci global,
   actif tant qu'Omega tourne) ; la dictée s'arrête aussi seule après 3 s de silence.
2. La réponse de Claude est lue phrase par phrase, dès que la première phrase arrive
   (la suivante est synthétisée pendant la lecture de la précédente). Cliquer pendant
   la lecture la coupe et relance l'écoute.
3. Le sélecteur **PC | VPS** choisit le Claude à qui parler (choix mémorisé). Le
   point vert indique que la session de la cible est ouverte ; le badge en haut à
   droite donne l'abonnement de la cible. Une fois la lecture finie, l'échange est
   effacé de l'écran.

### Reconnaissance vocale

- **Navigateur (Chrome / Edge)** : Web Speech API. **L'audio part chez Google (Chrome)
  ou Microsoft (Edge)** pour être transcrit.
- **Whisper local (secours)** : utilisé si le navigateur n'a pas la Web Speech API
  (ex. Firefox). Un clic lance l'enregistrement, qui s'arrête après ~1,2 s de silence
  (plafond 30 s), puis `POST /stt`.

### Style oral des réponses

Pour que Claude réponde court et à l'oral,
règle `VPS_VOICE_PROMPT` dans `.env`.

## Dégradation sans configuration

- Une cible non configurée (pas de `VPS_HOST`, ou `claude` introuvable sur le PC)
  est grisée dans le sélecteur et `/chat` renvoie une erreur JSON explicite.
- L'abonnement est lu par `claude auth status` (en local, ou en SSH pour le VPS),
  hors de l'event loop et en cache (`PLAN_CACHE_TTL`).

## Sécurité (accès local uniquement)

Claude exécute de vraies actions sur le PC et le VPS, donc `/chat`, `/stt` et `/tts`
refusent (403) toute requête qui ne vient pas de la page Omega elle-même :

- le header `Host` doit être local (`127.0.0.1`, `localhost`, `::1`), ce qui bloque le
  DNS rebinding ; pour un accès depuis une autre machine du LAN, ajoute son adresse
  dans `OMEGA_ALLOWED_HOSTS` ;
- l'`Origin` (ou le `Referer`) du navigateur doit être local : une page web tierce
  ouverte dans le même navigateur est rejetée ;
- un token partagé, injecté dans la page par le backend et renvoyé par `app.js` dans
  le header `X-Omega-Token`, est obligatoire. Par défaut il change à chaque
  démarrage (recharge la page après un redémarrage) ; fixe `OMEGA_SECRET` dans
  `.env` pour un token stable.

Le `.env` est exclu de git par le `.gitignore`.

## Structure

```
omega/
  app.py              FastAPI : routes /stt /tts /chat /status + fichiers statiques,
                      garde anti-CSRF, warm-up Whisper, abonnement en cache
  bridge.py           sessions Claude Code persistantes : cible PC (local) et VPS (SSH)
  static/index.html   UI plein écran : sphère de particules, cibles PC/VPS, horloge, état
  static/style.css
  static/app.js       clic unique, Web Speech API (+ secours WAV/silence), /chat en
                      streaming NDJSON, file de lecture TTS, états, effacement
  stt.py              faster-whisper, transcrire un fichier audio (thread)
  tts.py              edge-tts, synthétiser une réponse (streaming)
  config.py           chemins, chargement .env (jamais de crash sur config incomplète)
  requirements.txt    dépendances figées (pip freeze)
  .env.example        variables à renseigner
  *_session.json      id de session Claude par cible (créés à l'usage)
```

## Lancement exact (rappel)

```bash
uvicorn app:app --host 127.0.0.1 --port 8000
```
