# Omega — assistant vocal personnel

Tu parles, Omega transcrit (navigateur, ou Whisper local en secours), envoie le texte à
Claude Code, puis lit la réponse à voix haute (edge-tts), phrase par phrase. Rien n'est
conservé à l'écran une fois la lecture finie.

## Lancement

- **Windows** : double-clic sur `START.BAT` (active `.venv`, ouvre une fenêtre Edge dédiée,
  démarre le serveur). Il exige un `.env` (copie de `.env.example`).
- **Une seule commande manuelle** : `python -m uvicorn omega.app:app --host 127.0.0.1 --port 8000`
  puis ouvrir `http://127.0.0.1:8000` dans Chrome ou Edge.
- Installation : `py -3.12 -m venv .venv`, puis `pip install -r requirements.txt`
  (`requirements.lock` = gel complet des versions).

## Les 3 cibles

| Cible | Ce qui répond | Condition |
|---|---|---|
| **PC** | Claude Code lancé sur ce PC (`claude -p --resume`) | `claude` dans le PATH ou `PC_CLAUDE_BIN` |
| **VPS** | Claude Code sur le VPS via SSH (clé sans mot de passe) | `VPS_HOST` renseigné |
| **Contrôle** | Ordres locaux instantanés (`omega/data/commands.json` : musique, volume, ouvrir un dossier...), sinon Claude Code PC briefé par `omega/data/control_prompt.md` ; « annule » inverse la dernière action média | Claude PC disponible |

Chaque cible garde sa propre conversation (`data/pc_session.json`, `data/vps_session.json`, ...) ;
supprimer le fichier repart de zéro. Une cible non configurée est grisée.

## Commandes vocales et raccourcis

- Bouton violet ou touche **Espace** : démarre l'écoute, l'envoi part quand tu te tais ;
  re-cliquer arrête, cliquer pendant la lecture la coupe.
- **Ctrl+Alt+V** : même action depuis n'importe quelle fenêtre (global, Windows, actif tant
  qu'Omega tourne) ; la dictée s'arrête seule après 3 s de silence.
- **Messages spontanés** : quand Claude parle sans que tu aies rien dit (fin d'un sous-agent
  en arrière-plan), la phrase arrive par `/spontaneous/wait` et est lue à voix haute.

## Configuration (`.env`, jamais commité)

| Variable | Rôle (défaut) |
|---|---|
| `VPS_HOST` | Hôte SSH du VPS ; vide = cible VPS désactivée |
| `VPS_CLAUDE_BIN` | Chemin de Claude sur le VPS (`/root/.local/bin/claude`) |
| `VPS_WORKDIR` | Dossier de travail sur le VPS (`/root`) |
| `VPS_PERMISSION_MODE` | Mode de permissions VPS ; vide = réglages du VPS |
| `PC_CLAUDE_BIN` | Claude du PC ; vide = `claude` du PATH |
| `PC_WORKDIR` | Dossier de travail sur le PC (dossier utilisateur) |
| `PC_PERMISSION_MODE` | Mode de permissions PC ; vide = réglages du PC |
| `CONTROL_PERMISSION_MODE` | Mode de permissions du mode Contrôle ; vide = celui de `PC_PERMISSION_MODE` |
| `VOICE_PROMPT` | Consigne « réponds à l'oral » (`none` = désactivée ; ancien nom `VPS_VOICE_PROMPT` accepté) |
| `CLAUDE_REPLY_TIMEOUT` | Délai d'inactivité max par tour, en s (300) |
| `PLAN_CACHE_TTL` | Cache de l'abonnement affiché, en s (600) |
| `WHISPER_MODEL_SIZE` / `WHISPER_DEVICE` / `WHISPER_COMPUTE_TYPE` | STT local (`small` / `cpu` / `int8`) |
| `TTS_VOICE` | Voix edge-tts (`fr-FR-DeniseNeural`) |
| `OMEGA_SECRET` | Token partagé page/backend ; vide = aléatoire à chaque démarrage |
| `OMEGA_ALLOWED_HOSTS` | Hôtes supplémentaires acceptés (accès LAN), séparés par des virgules |

Sécurité : `/chat`, `/stt`, `/tts` refusent (403) tout ce qui ne vient pas de la page
locale (Host, Origin et header `X-Omega-Token`). `bypassPermissions` côté VPS donne un accès
root à la voix : à éviter.

## Fichiers

```
omega/
  app.py              FastAPI : /stt /tts /chat /status /hotkey/wait /spontaneous/wait /agents/wait, garde anti-CSRF
  bridge.py           sessions Claude Code persistantes (PC, VPS via SSH, Contrôle), messages spontanés
  agents.py           registre des sous-agents de Claude (nom, état, durée), affiché dans le panneau « Sous-agents »
  control.py          mode Contrôle : correspondance floue des phrases, actions, « annule »
  hotkey.py           raccourci global Ctrl+Alt+V (Windows)
  stt.py / tts.py     faster-whisper / edge-tts
  config.py           chemins et variables d'environnement
  data/               commands.json (commandes locales du mode Contrôle, modifiable à chaud),
                      control_prompt.md (consigne du Claude « chef d'orchestre »)
  static/             index.html, style.css, app.js (interface)
tests/                test_control.py, test_spontaneous.py, test_agents.py
docs/                 README.md (index), mode-controle-design.md, archive/ (périmé)
data/                 généré à l'usage, ignoré par git (pc_session.json, vps_session.json, ...)
tmp/                  audio temporaire, ignoré par git
START.BAT             lanceur Windows
requirements.txt      dépendances directes ; requirements.lock = gel complet
  .env.example        modèle de configuration
```

## Tests

Depuis la racine, sans pytest : `.venv\Scripts\python.exe -m tests.test_control` et `.venv\Scripts\python.exe -m tests.test_spontaneous` (avec pytest : `pytest`, configuré par `pytest.ini`).
