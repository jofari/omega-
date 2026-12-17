# Mode « Contrôle » d'Omega — design

## Intention
Rendre Omega pratique au quotidien : un 3e choix de cible, **Contrôle**, qui fait d'Omega un
« Jarvis » du PC. Les ordres courants (musique, volume, ouvrir un dossier ou une app) s'exécutent
instantanément sans Claude ; tout le reste part à un Claude Code PC briefé en chef d'orchestre
(projets, VPS, sous-agents, sessions).

## Approche retenue (A)
- A (retenue) : raccourcis locaux instantanés + repli Claude orchestrateur.
- B (écartée) : tout via Claude — 3 à 8 s même pour « pause ».
- C (écartée) : routeur Ollama local — dépendance lourde, chemin de JARVIS 2.0 abandonné.

## Anti-goal principal : une erreur de reconnaissance ne doit jamais faire de dégât
1. Normalisation (minuscules, accents retirés, ponctuation, mots parasites « omega », « jarvis »,
   « s'il te plaît »…) puis similarité `difflib` sur la phrase entière.
2. Seuil strict (0,85) ET marge entre les deux meilleures commandes différentes (0,05) ; sinon la
   phrase part à Claude (plus lent mais juste). Jamais d'exécution « au mieux ».
3. Retour visible et parlé : « « phrase entendue » → Musique ».
4. Raccourcis limités à des actions sans risque : touches média, volume, ouvrir URL http(s),
   ouvrir un dossier/fichier existant, lancer une app. Rien de destructif.
5. « annule » inverse la dernière action média (volume +/−, pause, suivant/précédent).
6. Côté Claude : la consigne orchestrateur impose une confirmation vocale (« confirme ») avant
   toute action destructive ou irréversible. Garde-fou de consigne, pas une garantie technique :
   le mode de permission reste réglable (`CONTROL_PERMISSION_MODE`).

## Pièces
| Fichier | Rôle |
|---|---|
| `omega/data/commands.json` | Liste éditable phrase(s) → action. Rechargée à chaud (mtime). |
| `omega/control.py` | `match(text) -> Match | None`, `async execute(match) -> str` (phrase à dire). |
| `omega/data/control_prompt.md` | Consigne « chef d'orchestre » ajoutée au prompt système du Claude Contrôle. |
| `omega/config.py` | `COMMANDS_FILE`, `CONTROL_PROMPT_FILE`, `CONTROL_PERMISSION_MODE`. |
| `omega/bridge.py` | 3e bridge `control` (Claude Code PC, session `data/control_session.json`). |
| `omega/app.py` | `target=control` : raccourci si match, sinon flux Claude Contrôle. Événement NDJSON `action`. |
| `omega/static/*` | 3e bouton « Contrôle », affichage de l'action reconnue. |

## Décisions prises par Claude (Jonas n'a pas tranché)
- Musique : touches média Windows (marche avec n'importe quel lecteur : YouTube, Spotify web…) ;
  « lance la musique » ouvre une URL configurable (YouTube Music par défaut).
- Aucune dépendance nouvelle (difflib, ctypes, os.startfile : stdlib).
