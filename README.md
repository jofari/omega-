# Omega — Assistant vocal personnel (MVP)

Assistant vocal local (thème violet, style Jarvis) qui relie une boucle voix
(Whisper local -> Claude Code sur ton VPS via SSH -> edge-tts) et un cockpit
affichant l'état réel de la conversation et des métriques disponibles.

## Flux

1. Clic sur le bouton : la voix est transcrite par le navigateur (en ligne) ; Whisper
   local (`POST /stt`) sert de secours.
2. Le texte part en SSH vers le VPS (`POST /chat`) : un appel
   `claude -p --resume <session>` par message.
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
   téléchargement du modèle `small`, ~500 Mo) ; le cockpit affiche « chargement » puis « prêt ».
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
| `CLAUDE_REPLY_TIMEOUT` | Délai maximal d'attente d'une réponse, en secondes |

**Attention** : `VPS_PERMISSION_MODE=bypassPermissions` donne à la voix un accès
root total au VPS (toute phrase mal transcrite ou détournée peut exécuter des
commandes). À éviter sauf besoin explicite.

## Conversation continue

La conversation se poursuit d'un message à l'autre : l'identifiant de session
Claude est persisté dans `vps_session.json`. Supprimer ce fichier démarre une
nouvelle conversation. Le cockpit affiche l'identifiant court de la session et
le coût du dernier échange quand il est connu.

## Lancement Windows (start.bat)

Une fois l'installation terminée, double-cliquer sur `START.BAT` à la racine du
projet. Le script :

1. se place dans son propre dossier (fonctionne depuis n'importe quel lecteur) ;
2. force `PYTHONUTF8=1` pour éviter les problèmes d'accents dans la console ;
3. vérifie que `.env` existe, sinon affiche un avertissement et s'arrête ;
4. active `.venv\Scripts\activate.bat` s'il existe (sinon utilise le Python du PATH) ;
5. ouvre le navigateur par défaut sur `http://127.0.0.1:8000` (après 3 s) ;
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
2. La réponse de Claude est lue phrase par phrase, dès que la première phrase arrive
   (la suivante est synthétisée pendant la lecture de la précédente). Cliquer pendant
   la lecture la coupe et relance l'écoute.
3. L'indicateur d'état en haut à droite montre l'étape (j'écoute / je transcris /
   en réflexion (Claude VPS) / je réponds). Une fois la lecture finie, l'échange
   est effacé de l'écran.
4. Le panneau « Cockpit » affiche le moteur de reconnaissance actif, l'état du VPS,
   la session, le coût du dernier échange, la file d'attente, l'état de Whisper
   et les métriques disponibles (Claude Code, OpenRouter).

### Reconnaissance vocale

- **Navigateur (Chrome / Edge)** : Web Speech API. **L'audio part chez Google (Chrome)
  ou Microsoft (Edge)** pour être transcrit. Cockpit : « navigateur (en ligne) ».
- **Whisper local (secours)** : utilisé si le navigateur n'a pas la Web Speech API
  (ex. Firefox). Un clic lance l'enregistrement, qui s'arrête après ~1,2 s de silence
  (plafond 30 s), puis `POST /stt`. Cockpit : « Whisper local (secours) ».

### Style oral des réponses

Pour que Claude réponde court et à l'oral,
règle `VPS_VOICE_PROMPT` dans `.env`.

## Dégradation sans configuration

- Si le VPS n'est pas configuré, l'app démarre normalement, le cockpit affiche
  « non configuré » et `/chat` renvoie une erreur JSON explicite.
- Si `OPENROUTER_API_KEY` est absent, le cockpit affiche « à configurer » pour
  cette métrique (jamais un chiffre inventé).
- Les métriques de `/status` sont calculées hors de l'event loop et mises en cache
  (`STATUS_CACHE_TTL`, 30 s) ; une métrique en échec est affichée en erreur sans
  faire tomber les autres.

## Sécurité (accès local uniquement)

Claude exécute de vraies actions sur le VPS, donc `/chat`, `/stt` et `/tts`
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
                      garde anti-CSRF, warm-up Whisper, cache des métriques
  static/index.html   UI violette Omega
  static/style.css
  static/app.js       clic unique, Web Speech API (+ secours WAV/silence), /chat en
                      streaming NDJSON, file de lecture TTS, états, effacement
  stt.py              faster-whisper, transcrire un fichier audio (thread)
  tts.py              edge-tts, synthétiser une réponse (streaming)
  config.py           chemins, chargement .env (jamais de crash sur config incomplète)
  requirements.txt    dépendances figées (pip freeze)
  .env.example        variables à renseigner
  vps_session.json    id de session Claude (créé à l'usage)
```

## Lancement exact (rappel)

```bash
uvicorn app:app --host 127.0.0.1 --port 8000
```
