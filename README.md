# skill-distiller — *auditable skill synthesis*

Créer un skill **maîtrisé** à partir de sources existantes — sans jamais
les copier — et le **faire évoluer** quand ses sources bougent.

## Présentation

`skill-distiller` formalise une méthode de **création de skills par
distillation de sources** : skills existants, documentations, articles.
On ne reprend jamais un skill étranger tel quel (boîte noire, langue,
conventions inconnues) : on le lit comme une **inspiration**, on en
extrait la substance, on arbitre entre les sources, on y ajoute ses
propres règles, et on rédige un skill nouveau et autonome.

**Distillation** au sens alchimique : affiner des sources brutes en un
produit nouveau et maîtrisé — et non extraction de skills depuis des
trajectoires d'exécution (*trajectory mining*). La définition complète et
le pourquoi de la méthode : [`docs/methode.md`](docs/methode.md).

Le sous-titre du produit dit son exigence : ***auditable skill
synthesis*** — chaque règle du skill produit est tracée, soit à une
source, soit à un choix explicite de l'utilisateur.

Le skill produit vit : les sources sont **figées** à la distillation
(copie conservée dans le lot), et quand elles bougent, la
**réintégration** refait le processus sur les seuls changements —
`skill_distiller_diff` en donne l'état. Voir [`SKILL.md`](SKILL.md)
(« Faire évoluer le skill ») et [`docs/methode.md`](docs/methode.md).

## Le workflow

Cinq étapes, artefacts dans `threads/<sujet>/` (jamais versionné,
répertoire surchargeable) :

| Étape | Artefact | Contenu |
|---|---|---|
| 1 | `00-fiche-sources.yaml` | les sources, leurs points à retenir, la langue cible |
| 2 | `01-synthese-brute.md` | l'extraction fidèle, reformulée, tracée aux sources |
| 3 | `02-reconciliation.md` / `03-synthese-reconciliee.md` | (si plusieurs sources) divergences, arbitrages |
| 4 | `04-amendements.md` | ajouts, amendements, cadre — les choix de l'utilisateur |
| 5 | `05-skill-final.md` | le skill rédigé, autonome et justifié |

Chaque étape est validée avec l'utilisateur avant la suivante. Le détail :
[`SKILL.md`](SKILL.md). Le déroulé pas à pas — appels et interventions
humaines, distillation initiale comme réintégration :
[`docs/sequences-de-travail.md`](docs/sequences-de-travail.md).

## Contenu du dépôt

```
skill-distiller/
├── README.md                  ce fichier
├── SKILL.md                   le workflow 5 étapes, générique, multi-agents
├── Dockerfile                 image de la CLI (Python 3, git, curl)
├── docker-compose.yml         service pour lancer la CLI sur un projet
│                              cible monté en volume, service MCP
├── .dockerignore
├── templates/                 modèles d'artefacts (étapes 1, 3, 4, 5)
├── bin/
│   └── skill-distiller        CLI Python 3 sans dépendance
│                              (init/check/diff/new, mcp)
├── tests/                     tests de la CLI et de la façade MCP
│                              (unittest, sans dépendance)
├── src/
│   ├── mcp_server.py          façade MCP : sert la CLI, le skill et
│   │                          les lots aux agents (stdio ou HTTP)
│   └── skill-repositories.yaml  registre de découverte de sources
├── examples/
│   └── tickets-gitlab/        cas réel complet (numérotation d'origine
│                              00→03, antérieure à la réconciliation)
├── conventions/
│   └── exemple-projet.md      greffon de conventions locales
└── docs/
    ├── methode.md             thèse → antithèse → synthèse, pourquoi
    │                          « distillation », place dans le paysage
    ├── sequences-de-travail.md  déroulé pas à pas : appels MCP et
    │                          interventions humaines (initiale, maj)
    ├── cli.md                 la CLI directe : commandes, options,
    │                          tests (voie de repli hors agent)
    ├── etat-de-l-art.md       SkillFusion, Skill-Synthesizer, SkillGen,
    │                          Frankenstein, AutoSkill, survey 2608.29596
    └── skill-repositories.md  documentation du registre de sources
```

**Hors versionné** (conservé sur disque, jamais commité) : `tmp/` (fichiers
d'échange), `.idea/`, `threads/` (catalogue central des lots de
distillation) et `agent/` (contexte et knowledge de l'agent).

## Utilisation nominale — conteneurisation Docker

L'usage nominal de l'outil passe par Docker : une image autonome
(**Python 3, git et curl** — git pour les opérations sur le projet cible
monté, curl pour le diagnostic réseau de `diff --fetch`) qui porte la CLI
et la façade MCP, sans rien installer sur l'hôte.

Construire l'image :

```
git clone git@github.com:s-lavielle/skill-distiller.git
cd skill-distiller
docker build -t skill-distiller .
```

Une image pré-construite est publiée sur GHCR (workflow
`.github/workflows/image.yml`, tags `latest` + version + SHA) :

```
docker pull ghcr.io/s-lavielle/skill-distiller:latest
```

**Modèle compose — conteneur longue durée** : le service reste en vie, la
CLI s'exécute par `exec` sans recréer de conteneur à chaque commande. Le
checkout de skill-distiller (le catalogue central des lots) est monté en
`/work`, répertoire de travail du conteneur — donc la racine attendue par
la CLI :

```
docker compose up -d
docker compose exec skill-distiller skill-distiller init <sujet>
docker compose exec skill-distiller skill-distiller check <sujet>
docker compose down
```

Pour monter un autre projet cible à la place, voir
[`docs/cli.md`](docs/cli.md#quel-r%C3%A9pertoire-est-mont%C3%A9).

**Usage ponctuel** (sans compose) : un conteneur par commande, détruit à
la fin :

```
docker run --rm -v /chemin/vers/projet-cible:/work skill-distiller diff <sujet> --fetch
```

Le compose porte aussi le service `skill-distiller-mcp`, la prise MCP
pour les agents : voir
[« Interfaçage avec l'agent client »](#interfa%C3%A7age-avec-lagent-client).

Les tests se lancent dans le conteneur :

```
docker compose exec skill-distiller python3 -m unittest discover -s /opt/skill-distiller/tests
```

## Interfaçage avec l'agent client

La façade MCP est la **prise standard** qui rend skill-distiller
branchable par n'importe quel agent compatible (Claude Code, VS Code,
Codex…). Elle définit comment le client s'interfaçe avec l'outil — et le
mode nominal est le **« pur MCP »** : l'agent fait tout le lot **sans
rien stocker chez lui**. L'agent n'a rien à installer non plus : les
skills nécessaires au processus de distillation — le workflow lui-même
(`SKILL.md` + `templates/`) comme les skills produits — sont distribués à
l'hôte par le MCP (ressources `skill://…`, digests à l'appui).

### Se connecter : deux transports

- **stdio** — l'agent lance la commande lui-même ; pas de serveur, pas de
  réseau. Côté client, on enregistre le serveur MCP — le format exact
  dépend de l'agent (`.mcp.json`, `claude_desktop_config.json`,
  `.vscode/mcp.json`…) :

  ```json
  {
    "mcpServers": {
      "skill-distiller": {
        "command": "docker",
        "args": ["run", "--rm", "-i",
                 "-v", "/chemin/vers/projet-cible:/work",
                 "ghcr.io/s-lavielle/skill-distiller:latest", "mcp"]
      }
    }
  }
  ```

  L'image sert d'entrypoint la CLI : les arguments `mcp` lancent la
  façade sur l'entrée standard (`-i` est requis : le protocole MCP passe
  par stdin). Sans Docker, la commande est
  `python3 <chemin>/bin/skill-distiller mcp`.

- **HTTP streamable** — pour les agents qui ne peuvent rien lancer. Le
  service `skill-distiller-mcp` du compose expose une URL joignable
  depuis un conteneur du même réseau :

  ```
  docker compose up -d skill-distiller-mcp
  # depuis le conteneur du projet cible :
  #   http://skill-distiller-mcp:8080/mcp
  ```

  ```json
  {
    "mcpServers": {
      "skill-distiller": {
        "url": "http://skill-distiller-mcp:8080/mcp",
        "headers": { "Authorization": "Bearer <jeton>" }
      }
    }
  }
  ```

  Le service partage `/work` (le projet cible) avec le reste du compose :
  ce que l'agent rend par le MCP est rangé chez skill-distiller, dans le
  lot.

### Ce que le client voit

Quatre familles, par le même connecteur :

- **outils de commande** : `skill_distiller_init`, `_check`, `_diff`,
  `_new`, `_sources` — mêmes sémantiques que les commandes CLI (chaque
  appel exécute la commande, pas de logique dupliquée) ;
- **outils de contenu** : `skill_distiller_state` (inventaire du lot —
  ou du catalogue de lots, sans sujet), `_read` (récupérer un artefact ou
  une source), `_write` (**rendre un résultat**) — le lot se consulte et
  se rend entièrement par le MCP ;
- **skill** : `SKILL.md` + `templates/` servis au format Agent Skills
  (extension MCP Skills, `skill://skill-distiller/…`), avec leurs
  digests SHA-256 — le workflow est distribué par l'outil lui-même,
  versionné avec lui ;
- **skills produits** : le `05-skill-final.md` de chaque lot rempli est
  servi comme skill (`skill://skill-distiller/<sujet>/SKILL.md`, digest
  et front-matter `name`/`description`), dernière version par défaut —
  le détenteur distribue les skills distillés, pas seulement son
  workflow. Un 05 encore au gabarit n'est pas servi ; les versions de
  réintégration restent lisibles dans le lot.

### Le flux nominal côté client

1. **Charger le skill** — les ressources `skill://skill-distiller/…`
   (SKILL.md + templates) : le skill du workflow est distribué par le
   MCP lui-même, il n'a pas été installé au préalable ;
2. **`state`** — où en est le lot (ou le catalogue de lots, sans sujet) ;
3. **`read`** — récupérer artefacts et sources figées ;
4. **Travailler selon le workflow** — chaque étape validée avec
   l'utilisateur ([`SKILL.md`](SKILL.md)) ;
5. **`write`** — rendre chaque résultat **étiqueté** : l'agent ne choisit
   pas de chemin, il étiquette (`fiche`, `synthese-brute`, `reconciliation`,
   `synthese-reconciliee`, `amendements`, `skill-final`,
   `source:<id>/<fichier>`, `source-actuelle:<id>/<fichier>`,
   `cycle:<date>:<artefact>`) — et c'est skill-distiller qui le range au
   bon endroit du lot. Les équivalences vers les fichiers
   (`00-fiche-sources.yaml`, `sources/<id>/`, `reintegrations/<date>/`…)
   sont l'affaire de l'outil.

Rien n'est stocké côté agent : le lot est la mémoire de l'outil. Un agent
peut disparaître en cours de lot, une autre session reprend là où il s'est
arrêté (`state`, puis `read`). L'agent peut conserver des copies chez lui
s'il le souhaite, mais rien n'en dépend.

### Exploitation du service

Le service HTTP se pilote par l'environnement — un orchestrateur
quelconque n'a pas à connaître la CLI :

| Variable | Effet |
| --- | --- |
| `SKILL_DISTILLER_MCP_ADDR` | adresse par défaut de `--http` (ex. `0.0.0.0:8080`) — l'argument explicite reste prioritaire |
| `SKILL_DISTILLER_MCP_TOKEN` | jeton Bearer optionnel : avec la variable, toute requête `/mcp` sans `Authorization: Bearer <jeton>` est refusée (401) |

`GET /health` répond 200 : sonde de disponibilité pour Docker
`HEALTHCHECK`, Kubernetes ou tout superviseur. Elle reste accessible
sans jeton (elle ne révèle que l'existence du service).

⚠️ Sans `SKILL_DISTILLER_MCP_TOKEN`, l'endpoint n'embarque **pas**
d'authentification : restez sur un réseau de confiance (le réseau
interne du compose). Une exposition publique exige le jeton ci-dessus ou
une couche d'authentification en amont.

### Garde-fous

Sept outils fixes (jamais de commande libre), paramètres validés (sujet
en slug, `dir` sur un seul segment, `project` limité à un répertoire
existant), **écriture de contenu confinée au lot** (références validées,
aucun échappement de chemin, plafond de 512 KiB par contenu), ressources
du skill servies depuis une liste fermée. Le projet cible est celui monté
en `/work` (ou précisé par l'outil, paramètre `project`). Un code de
sortie non nul de la CLI est rendu en `isError` — par exemple `check`
avec des erreurs restantes.

## Installer le skill

Le format cible est le **SKILL.md standard multi-agents** : aucune
dépendance — ni OpenCode, ni boilersuit.

1. Utiliser le skill : installer `SKILL.md` (et ses `templates/`) dans le
   répertoire de skills de votre agent, ou le lire comme procédure et le
   faire suivre par l'agent de votre choix. En usage MCP, le skill est
   servi par l'outil lui-même (ressources `skill://skill-distiller/…`) :
   aucune installation n'est nécessaire.
2. Greffer les conventions du projet cible :
   [`conventions/exemple-projet.md`](conventions/exemple-projet.md) —
   langue, ton, répertoire de travail, traçabilité, structure du skill
   final.

## CLI — voie de repli

Hors agent, la même logique s'exécute en CLI directe (Python 3 ≥ 3.9,
sans dépendance) : cinq commandes de workflow (`init`, `check`, `diff`,
`new`, `sources`), lancées depuis la racine du projet cible — en local ou
dans le conteneur (`docker compose exec skill-distiller skill-distiller
<commande> <sujet>`). Détail des commandes, options et tests :
[`docs/cli.md`](docs/cli.md).

## Positionnement

- **Jamais de copie** : la valeur est dans la digestion, pas dans la
  réplication d'un skill étranger ;
- **Synthesis, pas composition** : on produit un nouvel artefact, on
  n'orchestre pas des skills à l'exécution (survey arXiv 2608.29596,
  §3.5) ;
- **Humain à chaque étape** : les arbitrages entre sources sont des
  décisions explicites, jamais des fusions silencieuses ;
- **Sources traquées** : registre de découverte
  [`src/skill-repositories.yaml`](src/skill-repositories.yaml)
  ([`docs/skill-repositories.md`](docs/skill-repositories.md)).

## Exemple

Un cas réel complet — créer un skill de création de tickets GitLab à
partir d'une demande : [`examples/tickets-gitlab/`](examples/tickets-gitlab/).

## État de l'art

SkillFusion, Skill-Synthesizer, SkillGen, Frankenstein, AutoSkill :
[`docs/etat-de-l-art.md`](docs/etat-de-l-art.md).
