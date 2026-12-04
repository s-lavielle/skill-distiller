# La CLI skill-distiller

> Voie de **repli** : l'usage nominal passe par la conteneurisation
> Docker et l'interfaçage avec l'agent client (voir le
> [README](../README.md)). La CLI directe sert hors agent — diagnostic,
> scripts, usage ponctuel.

Cinq commandes de workflow et une commande de découverte, **Python 3
(≥ 3.9) sans dépendance** (bibliothèque standard seule), à lancer
**depuis la racine du projet cible** :

```
python3 <chemin>/bin/skill-distiller init <sujet>    # [--dir <racine>]
python3 <chemin>/bin/skill-distiller check <sujet>   # [--dir <racine>]
python3 <chemin>/bin/skill-distiller diff <sujet>    # [--fetch]
python3 <chemin>/bin/skill-distiller new <sujet>     # [--force]
python3 <chemin>/bin/skill-distiller sources         # [--theme <thème>]
```

(Le script porte un shebang : `./bin/skill-distiller …` marche aussi.)

- `init <sujet>` — crée `threads/<sujet>/` (racine surchargeable par
  `--dir`, ex. `--dir atelier`), pré-remplit les artefacts depuis
  `templates/`, crée le répertoire `sources/` des copies figées et ajoute
  la racine au `.gitignore` du projet cible ;
- `check <sujet>` — vérifie la traçabilité : étapes complètes (00/01/04/05,
  plus 02/03 si plusieurs sources), chaque point de la synthèse tracé à
  une source, amendements cohérents (cible/contenu/conséquence), skill
  final rempli — code de sortie non nul si erreur ;
- `diff <sujet>` — compare les sources figées (`sources/<id>/`) aux
  sources actuelles (ref locale, ou `sources-actuelles/<id>/` après
  rafraîchissement manuel, ou URL avec `--fetch`) et produit
  `reintegrations/<date>/01-etat-des-sources.md` avec les diffs : c'est la
  première étape de la réintégration ;
- `new <sujet>` — génère l'ossature du skill final depuis la synthèse
  amendée (déroulé dérivé des points tracés, note de sources depuis la
  fiche) ; `--force` pour régénérer un `05-skill-final.md` déjà rempli.
- `sources` — liste le registre de découverte
  ([`src/skill-repositories.yaml`](../src/skill-repositories.yaml)) : les
  dépôts de skills existants, leur portée et leur état de vérification ;
  `--theme` filtre par thème. Matière première de la sélection des
  sources (étape 1).

Une dernière commande, `mcp`, sert ces commandes, le skill et le
contenu des lots aux agents compatibles : voir le README,
[« Interfaçage avec l'agent client »](../README.md#interfa%C3%A7age-avec-lagent-client).

## Dans le conteneur

L'image embarque la CLI dans le `PATH` : mêmes commandes, sans Python
sur l'hôte —

```
docker compose exec skill-distiller skill-distiller <commande> <sujet>
docker run --rm -v <projet-cible>:/work skill-distiller <commande> <sujet>
```

### Quel répertoire est monté ?

Par défaut, le compose monte son **propre checkout de skill-distiller**
en `/work` : c'est l'usage nominal — le catalogue central des lots
(`threads/<sujet>/`) vit à cette racine.

Pour travailler sur **un autre projet cible** (son propre `threads/`),
deux voies :

- la variable `TARGET_PROJECT`, lue par le compose :

  ```
  TARGET_PROJECT=/chemin/vers/projet-cible docker compose up -d
  ```

  Non définie, elle laisse le montage par défaut ; un chemin relatif est
  résolu par rapport au répertoire du fichier compose, pas au répertoire
  courant du shell ;
- l'usage ponctuel `docker run -v …` ci-dessus, qui monte le répertoire
  de son choix sans rien configurer.

## Tests

Les tests de la CLI se lancent avec :

```
python3 -m unittest discover -s tests
```

et dans le conteneur :

```
docker compose exec skill-distiller python3 -m unittest discover -s /opt/skill-distiller/tests
```
