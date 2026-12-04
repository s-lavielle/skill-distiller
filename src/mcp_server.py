#!/usr/bin/env python3
"""Façade MCP de skill-distiller : sert la CLI et le skill aux agents.

Un agent connecté (Claude Code, VS Code, Codex…) voit :
- quatre outils — les commandes de la CLI (init/check/diff/new) ;
- le skill `skill-distiller` (SKILL.md + templates/), au format Agent
  Skills via l'extension MCP Skills (SEP-2640, `io.modelcontextprotocol/
  skills`), avec ses digests SHA-256.

Le but : que l'outil reste autonome (CLI utilisable à la main) tout en
étant branchable par n'importe quel agent — MCP est la prise standard.
La façade ne réimplémente rien : chaque outil exécute la commande de la
CLI (bin/skill-distiller), qui reste la source de vérité.

Sans dépendance (bibliothèque standard Python 3). Deux transports :

    skill-distiller mcp                      # stdio (l'agent lance la commande)
    skill-distiller mcp --http 0.0.0.0:8080  # HTTP streamable (URL)

Configuration par variables d'environnement — un orchestrateur pilote le
service sans connaître la CLI, quel que soit l'agent hôte :
- SKILL_DISTILLER_MCP_ADDR : adresse par défaut de --http (sinon stdio) ;
- SKILL_DISTILLER_MCP_TOKEN : jeton Bearer optionnel du transport HTTP.

GET /health répond 200 : sonde de disponibilité pour Docker HEALTHCHECK,
Kubernetes ou tout superviseur.

Garde-fous : pas d'outil de commande libre, paramètres validés (sujet en
slug, dir sur un seul segment), fichiers du skill servis depuis une liste
fermée (SKILL.md + templates/) — jamais d'arbitraire dans le chemin.
"""

import hashlib
import hmac
import json
import os
import re
import subprocess
import sys
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
BIN = ROOT / "bin" / "skill-distiller"
TEMPLATES_DIR = ROOT / "templates"
SKILL_MD = ROOT / "SKILL.md"

SERVER_NAME = "skill-distiller"
SERVER_VERSION = "0.1.0"  # version de la façade MCP (la CLI n'a pas de version)
SKILL_ROOT_URI = f"skill://{SERVER_NAME}"
SKILL_URI = f"{SKILL_ROOT_URI}/SKILL.md"

PROTOCOL_VERSION = "2026-07-28"
SUPPORTED_PROTOCOLS = ("2025-06-18", "2025-11-25", PROTOCOL_VERSION)

# CacheableResult (SEP-2640) : indice de fraîcheur pour les clients.
TTL_MS = 300000
CACHE_SCOPE = "public"

# Erreurs JSON-RPC.
PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603

# Validations des paramètres d'outils (mêmes formats que les alias hôtes).
SUJET_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
DIR_RE = re.compile(r"^[A-Za-z0-9._-]+$")
HTTP_RE = r"^(?:(?P<host>[^:]+):)?(?P<port>\d+)$"

MIME_TYPES = {
    ".md": "text/markdown",
    ".yaml": "text/yaml",
    ".yml": "text/yaml",
    ".py": "text/x-python",
}
DIRECTORY_MIME = "inode/directory"


class RpcError(Exception):
    """Erreur JSON-RPC à renvoyer telle quelle au client."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code
        self.message = message


# ------------------------------------------------------------- le skill

def parse_frontmatter(text):
    """Front-matter du SKILL.md : paires `clé: valeur` (sous-ensemble plat).

    Le format Agent Skills n'exige que name et description, deux scalaires
    plats : ce lecteur suffit au skill servi. Un front-matter absent donne
    un dict vide (les valeurs par défaut comblent).
    """
    lines = text.split("\n")
    if not lines or lines[0].strip() != "---":
        return {}
    fields = {}
    for line in lines[1:]:
        if line.strip() == "---":
            break
        m = re.match(r"^([A-Za-z0-9_-]+):\s*(.*)$", line)
        if m:
            value = m.group(2).strip().strip('"').strip("'")
            fields[m.group(1)] = value
    return fields


def skill_file_map():
    """Fichiers du skill servi : chemin relatif → chemin absolu.

    Liste fermée : SKILL.md et templates/**, lus à la racine du dépôt —
    la source de vérité du skill, sans copie intermédiaire.
    """
    files = {"SKILL.md": SKILL_MD}
    if TEMPLATES_DIR.is_dir():
        for path in sorted(TEMPLATES_DIR.rglob("*")):
            if path.is_file():
                files[path.relative_to(ROOT).as_posix()] = path
    return files


LOTS_DIR = "threads"  # racine des lots (défaut du paramètre « dir » des outils)


def lot_skill_map():
    """Skills produits servis : « <sujet>/SKILL.md » → 05-skill-final.md du lot.

    Convention de service (note de concept 2026-12-04) : la dernière
    version est servie par défaut, les versions de réintégration restent
    lisibles dans le lot. Un skill n'est servi que s'il existe et n'est
    plus son gabarit — l'ossature de `new` n'est pas un skill. Le projet
    est le répertoire de travail du serveur (comme le défaut du paramètre
    « project » des outils).
    """
    files = {}
    root = Path.cwd() / LOTS_DIR
    if not root.is_dir():
        return files
    final_rel = ARTIFACT_REFS["skill-final"]
    for lot in sorted(root.iterdir()):
        if not lot.is_dir() or not SUJET_RE.match(lot.name):
            continue
        if _artifact_filled(lot, final_rel):
            files[f"{lot.name}/SKILL.md"] = lot / final_rel
    return files


def served_file_map():
    """Fichiers servis : le skill du workflow et les skills produits.

    La liste fermée du workflow prime sur un nom de lot homonyme (un sujet
    « templates » ne masque pas les gabarits) ; les URIs des lots sont
    générées par l'outil, jamais fournies par le client.
    """
    files = skill_file_map()
    for rel, path in lot_skill_map().items():
        files.setdefault(rel, path)
    return files


def file_uri(rel):
    return f"{SKILL_ROOT_URI}/{rel}"


def digest_and_size(path):
    """Digest `sha256:{hex}` et taille, sur les octets bruts (SEP-2640)."""
    data = path.read_bytes()
    return "sha256:" + hashlib.sha256(data).hexdigest(), len(data)


def mime_of(rel):
    suffix = Path(rel).suffix.lower()
    return MIME_TYPES.get(suffix, "text/plain")


def _entry(uri, md_path, files, default_name):
    """Entrée Skill (SEP-2640) : front-matter verbatim + manifeste complet."""
    frontmatter = parse_frontmatter(md_path.read_text(encoding="utf-8"))
    frontmatter.setdefault("name", default_name)
    frontmatter.setdefault("description", "")
    resources = []
    for rel, path in files.items():
        digest, size = digest_and_size(path)
        resources.append({"uri": file_uri(rel), "digest": digest, "size": size})
    return {"uri": uri, "frontmatter": frontmatter, "resources": resources}


def skill_entry():
    """Entrée du skill de workflow servi."""
    return _entry(SKILL_URI, SKILL_MD, skill_file_map(), SERVER_NAME)


def lot_skill_entries():
    """Entrées des skills produits : le 05 de chaque lot, dernière version.

    Le sujet sert de clé d'URI ; le `name` du front-matter reste l'identité
    du skill servi (convention de service, note de concept 2026-12-04).
    """
    entries = []
    for rel, path in lot_skill_map().items():
        entries.append(_entry(file_uri(rel), path, {rel: path},
                              rel.split("/", 1)[0]))
    return entries


def resolve_skill_uri(uri):
    """URI `skill://skill-distiller/<chemin>` → chemin relatif, sinon None.

    Confinement : seul un fichier de la liste fermée est servi ; tout
    échappement (`..`, chemin absolu, inconnu) est refusé en aval.
    """
    prefix = SKILL_ROOT_URI + "/"
    if not uri.startswith(prefix):
        return None
    rel = uri[len(prefix):]
    if not rel or rel.startswith("/") or ".." in rel.split("/"):
        return None
    return rel


# -------------------------------------------------------------- les outils

TOOL_COMMANDS = {
    "skill_distiller_init": ("init", []),
    "skill_distiller_check": ("check", []),
    "skill_distiller_diff": ("diff", ["fetch"]),
    "skill_distiller_new": ("new", ["force"]),
    "skill_distiller_sources": ("sources", []),
}

# Outils hors lot : pas de sujet, options textuelles passées à la CLI.
TOOL_NO_SUBJECT = {"skill_distiller_sources"}
TOOL_TEXT_OPTIONS = {"skill_distiller_sources": ("theme",)}

LOT_TOOLS = {
    "skill_distiller_state",
    "skill_distiller_read",
    "skill_distiller_write",
}

REF_DESCRIPTION = (
    "référence sémantique : fiche, synthese-brute, reconciliation, "
    "synthese-reconciliee, amendements, skill-final, "
    "source:<id>/<fichier>, source-actuelle:<id>/<fichier>, "
    "cycle:<date>:<artefact>, cycle:<date>/<fichier>"
)

_COMMON_PROPERTIES = {
    "sujet": {
        "type": "string",
        "description": "sujet du lot — slug (lettres, chiffres, points, tirets) : threads/<sujet>/",
    },
    "dir": {
        "type": "string",
        "description": "racine des artefacts, un seul segment (défaut : threads/)",
    },
    "project": {
        "type": "string",
        "description": "racine du projet cible (défaut : répertoire de travail du serveur)",
    },
}


def _tool(name, description, extra=None, required=("sujet",)):
    properties = dict(_COMMON_PROPERTIES)
    if extra:
        properties.update(extra)
    return {
        "name": name,
        "description": description,
        "inputSchema": {
            "type": "object",
            "properties": properties,
            "required": list(required),
        },
    }


TOOLS = [
    _tool(
        "skill_distiller_init",
        "Crée le lot threads/<sujet>/ du projet cible et pré-remplit les artefacts "
        "(équivalent de `skill-distiller init`). Le workflow à suivre ensuite est "
        "servi comme skill : skills/list.",
    ),
    _tool(
        "skill_distiller_check",
        "Vérifie le lot : traçabilité, étapes complètes, amendements cohérents "
        "(équivalent de `skill-distiller check`). Sortie non nulle s'il reste des "
        "erreurs — le rapport les liste.",
    ),
    _tool(
        "skill_distiller_diff",
        "Compare les copies figées des sources aux sources actuelles et produit le "
        "rapport d'état (équivalent de `skill-distiller diff`) : première étape de "
        "la réintégration.",
        extra={"fetch": {"type": "boolean",
                         "description": "télécharger les sources http(s) (défaut : non)"}},
    ),
    _tool(
        "skill_distiller_new",
        "Génère l'ossature du skill final depuis la synthèse amendée "
        "(équivalent de `skill-distiller new`).",
        extra={"force": {"type": "boolean",
                         "description": "écraser un 05-skill-final.md déjà rempli (défaut : non)"}},
    ),
    _tool(
        "skill_distiller_sources",
        "Registre de découverte de sources : dépôts de skills existants, matière "
        "première de l'étape 1 (fiche de sources). Filtre par thème optionnel "
        "(équivalent de `skill-distiller sources`).",
        extra={"theme": {"type": "string",
                         "description": "thème de recherche (portée, nom, description)"}},
        required=(),
    ),
    _tool(
        "skill_distiller_state",
        "Inventaire du lot : artefacts présents ou absents, sources figées, cycles de "
        "réintégration. À appeler en début de reprise pour savoir où en est le travail. "
        "Sans sujet : liste les lots de la racine (avancement par étape, sources figées, "
        "cycles) — pour naviguer sans connaître les noms d'avance.",
        required=(),
    ),
    _tool(
        "skill_distiller_read",
        "Rend le contenu d'un élément du lot (mode « pur MCP » : rien n'est stocké côté "
        "agent). " + REF_DESCRIPTION + ".",
        extra={"ref": {"type": "string", "description": REF_DESCRIPTION}},
    ),
    _tool(
        "skill_distiller_write",
        "Range un résultat dans le lot : l'agent donne l'étiquette du résultat "
        "(références de skill_distiller_read), c'est skill-distiller qui le place au bon "
        "endroit. Le lot doit exister (skill_distiller_init).",
        extra={
            "ref": {"type": "string", "description": REF_DESCRIPTION},
            "content": {"type": "string", "description": "contenu textuel du résultat"},
        },
    ),
]


def run_tool(name, args):
    """Exécute la commande CLI correspondante et rend son résultat.

    La CLI est appelée en sous-processus depuis la racine du projet cible :
    comportement identique à un usage terminal, zéro logique dupliquée.
    """
    subcommand, bool_flags = TOOL_COMMANDS[name]
    if not isinstance(args, dict):
        return _tool_error("arguments invalides : objet attendu")

    argv = [sys.executable, str(BIN), subcommand]

    if name in TOOL_NO_SUBJECT:
        for option in TOOL_TEXT_OPTIONS.get(name, ()):
            value = args.get(option)
            if value is None:
                continue
            if not isinstance(value, str):
                return _tool_error(
                    f"paramètre « {option} » invalide : texte attendu")
            argv += [f"--{option}", value]
    else:
        sujet = args.get("sujet")
        if not isinstance(sujet, str) or not SUJET_RE.match(sujet):
            return _tool_error(f"paramètre « sujet » invalide : {sujet!r} "
                               "(attendu : slug, ex. mon-sujet)")
        argv.append(sujet)
        dir_arg = args.get("dir")
        if dir_arg is not None:
            if not isinstance(dir_arg, str) or not DIR_RE.match(dir_arg):
                return _tool_error(f"paramètre « dir » invalide : {dir_arg!r} "
                                   "(attendu : un seul segment, ex. atelier)")
            argv += ["--dir", dir_arg]

    for flag in bool_flags:
        value = args.get(flag, False)
        if not isinstance(value, bool):
            return _tool_error(f"paramètre « {flag} » invalide : booléen attendu")
        if value:
            argv.append(f"--{flag}")

    project = args.get("project", str(Path.cwd()))
    if not isinstance(project, str):
        return _tool_error("paramètre « project » invalide : chemin attendu")
    project_path = Path(project)
    if not project_path.is_dir():
        return _tool_error(f"projet cible introuvable : {project}")

    try:
        proc = subprocess.run(
            argv, cwd=project_path, capture_output=True, text=True, timeout=300,
        )
    except subprocess.TimeoutExpired:
        return _tool_error(f"{subcommand} : délai dépassé (300 s)")
    except OSError as exc:
        return _tool_error(f"{subcommand} : exécution impossible ({exc})")

    text = proc.stdout.strip()
    if proc.stderr.strip():
        text = f"{text}\n{proc.stderr.strip()}".strip()
    if not text:
        text = f"{subcommand} : sortie vide (code {proc.returncode})"
    return {"content": [{"type": "text", "text": text}],
            "isError": proc.returncode != 0}


# --------------------------------------------------------------- le lot
#
# Les contenus du lot passent aussi par le MCP (mode « pur MCP ») :
# l'agent rend des résultats ÉTIQUETÉS et c'est l'outil qui les range —
# les références disent ce que c'est, jamais où le mettre. Le plan de
# rangement est celui de la CLI (cf. FILES dans bin/skill-distiller) ;
# la cohérence entre les deux est protégée par un test.

ARTIFACT_REFS = {
    "fiche": "00-fiche-sources.yaml",
    "synthese-brute": "01-synthese-brute.md",
    "reconciliation": "02-reconciliation.md",
    "synthese-reconciliee": "03-synthese-reconciliee.md",
    "amendements": "04-amendements.md",
    "skill-final": "05-skill-final.md",
}

# Gabarits pré-remplis par `init` (cf. TEMPLATE_FILES dans bin/skill-distiller) :
# un artefact identique à son gabarit existe, mais son étape n'est pas faite.
ARTIFACT_TEMPLATES = {
    "00-fiche-sources.yaml": "fiche-sources.yaml",
    "02-reconciliation.md": "reconciliation.md",
    "04-amendements.md": "amendements.md",
    "05-skill-final.md": "skill-final.md",
}

CYCLE_REFS = {
    "etat-des-sources": "01-etat-des-sources.md",
    "synthese-nouveautes": "02-synthese-nouveautes.md",
    "amendements": "03-amendements.md",
    "skill-final": "04-skill-final.md",
}

SEGMENT_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")
MAX_CONTENT = 512 * 1024  # plafond de taille d'un contenu lu ou rendu


def _safe_rel_path(path):
    """Chemin relatif à segments validés (pas de `..`, pas d'absolu) ;
    None sinon."""
    segments = path.split("/")
    if segments and all(SEGMENT_RE.match(s) for s in segments):
        return "/".join(segments)
    return None


def resolve_ref(ref):
    """Référence sémantique → chemin relatif dans le lot ; None si inconnue."""
    if not isinstance(ref, str):
        return None
    if ref in ARTIFACT_REFS:
        return ARTIFACT_REFS[ref]
    m = re.match(r"^source(-actuelle)?:([A-Za-z0-9][A-Za-z0-9._-]*)/(.+)$", ref)
    if m:
        rel = _safe_rel_path(m.group(3))
        base = "sources-actuelles" if m.group(1) else "sources"
        return f"{base}/{m.group(2)}/{rel}" if rel else None
    m = re.match(r"^cycle:([A-Za-z0-9][A-Za-z0-9._-]*):([A-Za-z0-9][A-Za-z0-9._-]*)$", ref)
    if m:
        rel = CYCLE_REFS.get(m.group(2))
        return f"reintegrations/{m.group(1)}/{rel}" if rel else None
    m = re.match(r"^cycle:([A-Za-z0-9][A-Za-z0-9._-]*)/(.+)$", ref)
    if m:
        rel = _safe_rel_path(m.group(2))
        return f"reintegrations/{m.group(1)}/{rel}" if rel else None
    return None


def _lots_base(args):
    """Racine des lots (project/dir) validée ; (racine, None) ou (None, erreur)."""
    dir_arg = args.get("dir", "threads")
    if not isinstance(dir_arg, str) or not DIR_RE.match(dir_arg):
        return None, _tool_error(f"paramètre « dir » invalide : {dir_arg!r} "
                                 "(attendu : un seul segment, ex. atelier)")
    project = args.get("project", str(Path.cwd()))
    if not isinstance(project, str):
        return None, _tool_error("paramètre « project » invalide : chemin attendu")
    project_path = Path(project)
    if not project_path.is_dir():
        return None, _tool_error(f"projet cible introuvable : {project}")
    return (project_path / dir_arg, None)


def _lot_root(args):
    """Racine du lot (project/dir/sujet) validée ; (racine, None) ou (None, erreur)."""
    sujet = args.get("sujet")
    if not isinstance(sujet, str) or not SUJET_RE.match(sujet):
        return None, _tool_error(f"paramètre « sujet » invalide : {sujet!r} "
                                 "(attendu : slug, ex. mon-sujet)")
    lots_root, error = _lots_base(args)
    if error:
        return None, error
    lot_root = lots_root / sujet
    if not lot_root.is_dir():
        return None, _tool_error(f"lot introuvable : {lot_root} — "
                                 "lancer d'abord skill_distiller_init")
    return (lot_root.resolve(), None)


def _lot_target(lot_root, ref):
    """Référence → chemin dans le lot, avec vérification d'appartenance."""
    rel = resolve_ref(ref)
    if rel is None:
        return None, None, _tool_error(
            f"référence inconnue : {ref!r} (attendu : {REF_DESCRIPTION})")
    target = lot_root / rel
    # Défense en profondeur : les segments sont déjà validés.
    if not target.resolve().is_relative_to(lot_root):
        return None, None, _tool_error(f"référence hors lot : {ref!r}")
    return target, rel, None


def run_lot_tool(name, args):
    """state / read / write : le contenu du lot, entièrement par MCP."""
    if not isinstance(args, dict):
        return _tool_error("arguments invalides : objet attendu")
    # state sans sujet : la navigation dans le catalogue, pas le détail d'un lot.
    if name == "skill_distiller_state" and not args.get("sujet"):
        return _lots_inventory(args)
    lot_root, error = _lot_root(args)
    if error:
        return error
    ref = args.get("ref")

    if name == "skill_distiller_state":
        return _tool_ok(_lot_state_text(lot_root))

    target, rel, error = _lot_target(lot_root, ref)
    if error:
        return error

    if name == "skill_distiller_read":
        if not target.is_file():
            return _tool_error(f"contenu introuvable : {ref}")
        size = target.stat().st_size
        if size > MAX_CONTENT:
            return _tool_error(f"{ref} trop volumineux ({size} o > {MAX_CONTENT} o)")
        return _tool_ok(target.read_text(encoding="utf-8", errors="replace"))

    # skill_distiller_write
    content = args.get("content")
    if not isinstance(content, str):
        return _tool_error("paramètre « content » invalide : texte attendu")
    size = len(content.encode("utf-8"))
    if size > MAX_CONTENT:
        return _tool_error(f"contenu trop volumineux ({size} o > {MAX_CONTENT} o)")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return _tool_ok(f"rangé {ref} → {rel} ({size} o)")


def _lot_state_text(lot_root):
    """Inventaire du lot : artefacts, sources, cycles — pour qu'un agent
    reprenne un travail sans rien savoir de l'état du disque."""
    lines = ["Artefacts :"]
    for ref, rel in ARTIFACT_REFS.items():
        path = lot_root / rel
        if path.is_file():
            gabarit = ", gabarit" if not _artifact_filled(lot_root, rel) else ""
            lines.append(f"  ✓ {rel} ({ref}, {path.stat().st_size} o{gabarit})")
        else:
            lines.append(f"  ✗ {rel} ({ref}, absent)")
    for base, label in (("sources", "Sources figées"),
                        ("sources-actuelles", "Sources actuelles"),
                        ("reintegrations", "Cycles de réintégration")):
        directory = lot_root / base
        entries = []
        if directory.is_dir():
            for child in sorted(directory.iterdir()):
                count = sum(1 for p in child.rglob("*") if p.is_file())
                entries.append(f"{child.name} ({count} fichier(s))")
        lines.append(f"{label} : " + (", ".join(entries) if entries else "—"))
    return "\n".join(lines)


def _count_dirs(directory):
    """Nombre de sous-répertoires ; 0 si le répertoire n'existe pas."""
    if not directory.is_dir():
        return 0
    return sum(1 for child in directory.iterdir() if child.is_dir())


def _artifact_filled(lot, rel):
    """Un artefact est « rempli » s'il existe et n'est plus son gabarit.

    `init` pré-remplit les artefacts depuis templates/ : la présence du
    fichier ne dit pas que l'étape est faite. Pas de gabarit (étapes 01 et
    03) : le fichier écrit est le travail.
    """
    path = lot / rel
    if not path.is_file():
        return False
    template = ARTIFACT_TEMPLATES.get(rel)
    if template is None or not (TEMPLATES_DIR / template).is_file():
        return True
    text = path.read_text(encoding="utf-8", errors="replace")
    gabarit = (TEMPLATES_DIR / template).read_text(encoding="utf-8")
    return text != gabarit.replace("<sujet>", lot.name)


def _lots_inventory(args):
    """Liste les lots de la racine : avancement par étape, sources figées,
    cycles — pour naviguer dans le catalogue sans connaître les noms."""
    lots_root, error = _lots_base(args)
    if error:
        return error
    lots = []
    if lots_root.is_dir():
        lots = [child for child in sorted(lots_root.iterdir())
                if child.is_dir() and not child.name.startswith(".")]
    if not lots:
        return _tool_ok(f"Aucun lot dans {lots_root} — "
                        "lancer skill_distiller_init pour en ouvrir un.")
    lines = [f"Lots de {lots_root} ({len(lots)}) :"]
    for lot in lots:
        steps = " ".join(
            f"{rel[:2]}{'✓' if _artifact_filled(lot, rel) else '✗'}"
            for rel in ARTIFACT_REFS.values())
        lines.append(
            f"  {lot.name} : {steps} — "
            f"sources figées : {_count_dirs(lot / 'sources')}, "
            f"cycles : {_count_dirs(lot / 'reintegrations')}")
    return _tool_ok("\n".join(lines))


def _tool_ok(text):
    return {"content": [{"type": "text", "text": text}], "isError": False}


def _tool_error(message):
    return {"content": [{"type": "text", "text": message}], "isError": True}


# ------------------------------------------------------------ le protocole

class McpProcessor:
    """Cœur JSON-RPC : indépendant du transport (stdio ou HTTP)."""

    def handle(self, message):
        """Traite un message ; None pour une notification (sans réponse)."""
        if not isinstance(message, dict) or message.get("jsonrpc") != "2.0":
            return _error_response(_id_of(message), INVALID_REQUEST,
                                   "requête JSON-RPC 2.0 attendue")
        msg_id = message.get("id")
        method = message.get("method")
        if not isinstance(method, str):
            return None  # réponse ou notification malformée : ignorer
        params = message.get("params") or {}
        if msg_id is None:
            return None  # notification (ex. notifications/initialized)
        try:
            result = self._dispatch(method, params)
        except RpcError as exc:
            return _error_response(msg_id, exc.code, exc.message)
        except Exception as exc:  # jamais laisser le serveur mourir
            return _error_response(msg_id, INTERNAL_ERROR,
                                   f"{type(exc).__name__}: {exc}")
        return {"jsonrpc": "2.0", "id": msg_id, "result": result}

    def _dispatch(self, method, params):
        if method == "initialize":
            return self._initialize(params)
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"resultType": "complete", "tools": TOOLS,
                    "ttlMs": TTL_MS, "cacheScope": CACHE_SCOPE}
        if method == "tools/call":
            return self._tools_call(params)
        if method == "skills/list":
            return {"resultType": "complete",
                    "skills": [skill_entry()] + lot_skill_entries(),
                    "ttlMs": TTL_MS, "cacheScope": CACHE_SCOPE}
        if method == "skills/get":
            return self._skills_get(params)
        if method == "resources/list":
            return self._resources_list()
        if method == "resources/read":
            return self._resources_read(params)
        if method == "resources/directory/read":
            return self._directory_read(params)
        raise RpcError(METHOD_NOT_FOUND, f"méthode inconnue : {method}")

    def _initialize(self, params):
        requested = params.get("protocolVersion")
        version = requested if requested in SUPPORTED_PROTOCOLS else PROTOCOL_VERSION
        return {
            "protocolVersion": version,
            "capabilities": {
                "tools": {},
                "resources": {},
                "extensions": {
                    "io.modelcontextprotocol/skills": {"directoryRead": True},
                },
            },
            "serverInfo": {"name": SERVER_NAME, "version": SERVER_VERSION},
            "instructions": (
                "skill-distiller : création de skills par distillation de sources. "
                "Le workflow complet (5 étapes, validations humaines) est servi comme "
                "skill (skills/list, skill://skill-distiller/SKILL.md) ; lisez-le avant "
                "d'agir. Les skills produits par les lots sont servis de même "
                "(skills/list, skill://skill-distiller/<sujet>/SKILL.md). Les commandes "
                "sont les outils skill_distiller_init/check/"
                "diff/new ; les contenus du lot se consultent avec "
                "skill_distiller_state/read et se RENDENT avec skill_distiller_write "
                "(références sémantiques : fiche, synthese-brute, source:<id>/…, "
                "cycle:<date>:…) — c'est skill-distiller qui range. Mode « pur MCP » : "
                "rien n'est stocké côté agent, le lot est la mémoire de l'outil."
            ),
        }

    def _tools_call(self, params):
        name = params.get("name")
        args = params.get("arguments") or {}
        if name in TOOL_COMMANDS:
            return run_tool(name, args)
        if name in LOT_TOOLS:
            return run_lot_tool(name, args)
        raise RpcError(INVALID_PARAMS, f"outil inconnu : {name}")

    def _skills_get(self, params):
        uri = params.get("uri")
        skill = skill_entry() if uri == SKILL_URI else next(
            (entry for entry in lot_skill_entries() if entry["uri"] == uri), None)
        if skill is None:
            raise RpcError(INVALID_PARAMS, f"aucun skill servi à {uri}")
        return {"resultType": "complete", "skill": skill,
                "ttlMs": TTL_MS, "cacheScope": CACHE_SCOPE}

    def _resources_list(self):
        """Ressources servies (clients sans extension Skills : lecture simple)."""
        entries = [skill_entry()] + lot_skill_entries()
        by_uri = {item["uri"]: item for entry in entries
                  for item in entry["resources"]}
        descriptions = {entry["uri"]: entry["frontmatter"].get("description", "")
                        for entry in entries}
        resources = []
        for rel in served_file_map():
            uri = file_uri(rel)
            item = {"uri": uri, "mimeType": mime_of(rel),
                    "name": SERVER_NAME if rel == "SKILL.md" else rel,
                    "size": by_uri[uri]["size"]}
            if descriptions.get(uri):
                item["description"] = descriptions[uri]
            resources.append(item)
        return {"resultType": "complete", "resources": resources,
                "ttlMs": TTL_MS, "cacheScope": CACHE_SCOPE}

    def _resources_read(self, params):
        uri = params.get("uri")
        rel = resolve_skill_uri(uri) if isinstance(uri, str) else None
        files = served_file_map()
        if rel not in files:
            raise RpcError(INVALID_PARAMS, f"aucune ressource servie à {uri}")
        text = files[rel].read_text(encoding="utf-8", errors="replace")
        return {"resultType": "complete",
                "contents": [{"uri": uri, "mimeType": mime_of(rel), "text": text}],
                "ttlMs": TTL_MS, "cacheScope": CACHE_SCOPE}

    def _directory_read(self, params):
        uri = params.get("uri")
        files = served_file_map()
        rel_dir = "" if uri == SKILL_ROOT_URI else (
            resolve_skill_uri(uri) if isinstance(uri, str) else None)
        # Refusé si inconnu, ou si c'est un fichier plutôt qu'un répertoire.
        if rel_dir is None or (rel_dir != "" and (
                rel_dir in files
                or not any(r.startswith(rel_dir + "/") for r in files))):
            raise RpcError(INVALID_PARAMS,
                           f"{uri} n'est pas une ressource répertoire")
        # Enfants directs : fichiers servis + sous-répertoires dérivés.
        children = {}
        for rel in files:
            if rel_dir == "":
                rest = rel
            elif rel.startswith(rel_dir + "/"):
                rest = rel[len(rel_dir) + 1:]
            else:
                continue
            first, _, tail = rest.partition("/")
            child_uri = file_uri(f"{rel_dir}/{first}".lstrip("/"))
            if first not in children:
                children[first] = {"uri": child_uri, "name": first,
                                   "mimeType": DIRECTORY_MIME if tail else mime_of(rel)}
        return {"resultType": "complete",
                "resources": sorted(children.values(), key=lambda r: r["name"]),
                "ttlMs": TTL_MS, "cacheScope": CACHE_SCOPE}


def _id_of(message):
    return message.get("id") if isinstance(message, dict) else None


def _error_response(msg_id, code, message):
    return {"jsonrpc": "2.0", "id": msg_id,
            "error": {"code": code, "message": message}}


# ------------------------------------------------------------ les transports

def run_stdio(processor):
    """Transport stdio : un message JSON par ligne, réponse sur stdout."""
    for line in sys.stdin:
        line = line.strip()
        if not line:
            continue
        try:
            message = json.loads(line)
        except json.JSONDecodeError as exc:
            response = _error_response(None, PARSE_ERROR, f"JSON invalide : {exc}")
        else:
            response = processor.handle(message)
        if response is not None:
            sys.stdout.write(json.dumps(response, ensure_ascii=False) + "\n")
            sys.stdout.flush()


class McpHttpServer(ThreadingHTTPServer):
    """Serveur HTTP streamable : le point d'entrée /mcp, sessions légères."""

    daemon_threads = True

    def __init__(self, address, processor, token=None):
        super().__init__(address, McpHttpHandler)
        self.processor = processor
        self.sessions = set()
        # Jeton Bearer optionnel (SKILL_DISTILLER_MCP_TOKEN) ; None = ouvert.
        self.token = token


class McpHttpHandler(BaseHTTPRequestHandler):
    """Transport HTTP streamable (simplifié) : POST = requête JSON-RPC.

    Réponses JSON directes (pas de flux SSE) ; GET est refusé (405) car le
    serveur n'initie jamais de messages. Une session est créée à
    l'initialisation (en-tête Mcp-Session-Id) ; les requêtes sans session
    sont tolérées pour rester compatible avec les clients simples.
    """

    server_version = "skill-distiller-mcp"

    def do_POST(self):
        if self.path.rstrip("/") != "/mcp":
            self.send_error(404)
            return
        if not self._authorized():
            return
        session = self.headers.get("Mcp-Session-Id")
        if session and session not in self.server.sessions:
            self.send_error(404, "session inconnue")
            return
        length = int(self.headers.get("Content-Length") or 0)
        body = self.rfile.read(length)
        try:
            message = json.loads(body)
        except json.JSONDecodeError as exc:
            self._send_json(_error_response(None, PARSE_ERROR,
                                            f"JSON invalide : {exc}"), 400)
            return
        response = self.server.processor.handle(message)
        if response is None:
            self.send_response(202)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        headers = {}
        if isinstance(message, dict) and message.get("method") == "initialize":
            session = uuid.uuid4().hex
            self.server.sessions.add(session)
            headers["Mcp-Session-Id"] = session
        elif session:
            headers["Mcp-Session-Id"] = session
        self._send_json(response, 200, headers)

    def do_GET(self):
        # Sonde de disponibilité : volontairement hors jeton, elle ne
        # révèle que l'existence du service (200/401 dit déjà la même chose).
        if self.path.rstrip("/") == "/health":
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()
            return
        self.send_error(405, "pas de flux serveur (POST uniquement)")

    def do_DELETE(self):
        if not self._authorized():
            return
        session = self.headers.get("Mcp-Session-Id")
        if session in self.server.sessions:
            self.server.sessions.discard(session)
            self.send_response(200)
            self.send_header("Content-Length", "0")
            self.end_headers()
        else:
            self.send_error(405, "sessions non gérées côté client")

    def _authorized(self):
        """Contrôle du jeton Bearer si SKILL_DISTILLER_MCP_TOKEN est posé.

        Sans la variable : aucun contrôle (comportement d'origine, réseau
        de confiance). Avec : toute requête sans en-tête
        `Authorization: Bearer <jeton>` est refusée en 401. Comparaison en
        temps constant (hmac.compare_digest) : pas de fuite par timing.
        """
        expected = self.server.token
        if not expected:
            return True
        got = self.headers.get("Authorization", "")
        prefix = "Bearer "
        if got.startswith(prefix) and hmac.compare_digest(
                got[len(prefix):].strip(), expected):
            return True
        self.send_error(401, "jeton attendu (Authorization: Bearer ...)")
        return False

    def _send_json(self, payload, status, headers=None):
        data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(data)))
        for key, value in (headers or {}).items():
            self.send_header(key, value)
        self.end_headers()
        self.wfile.write(data)

    def log_message(self, fmt, *args):
        """Journal silencieux : stdout = protocole, stderr = rien d'utile ici."""
        pass


def run_http(processor, spec, token=None):
    """Démarre le serveur HTTP sur HOST:PORT (host défaut : 127.0.0.1)."""
    m = re.match(HTTP_RE, spec)
    if not m:
        raise RpcError(INVALID_PARAMS,
                       f"adresse HTTP invalide : {spec!r} (attendu HOST:PORT)")
    host = m.group("host") or "127.0.0.1"
    port = int(m.group("port"))
    if not 1 <= port <= 65535:
        raise RpcError(INVALID_PARAMS, f"port invalide : {port}")
    server = McpHttpServer((host, port), processor, token=token)
    shown_host = "localhost" if host in ("0.0.0.0", "127.0.0.1") else host
    print(f"MCP HTTP sur http://{shown_host}:{server.server_address[1]}/mcp"
          + (" (jeton Bearer exigé)" if token else ""))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


def http_addr(cli_value=None):
    """Adresse HTTP effective : argument CLI, sinon env, sinon None (stdio).

    Repli 12-factor isolé en fonction testable : un orchestrateur pilote
    le transport par l'environnement sans connaître la CLI.
    """
    return cli_value or os.environ.get("SKILL_DISTILLER_MCP_ADDR") or None


def serve(http=None):
    """Point d'entrée appelé par la CLI : stdio par défaut, HTTP avec --http.

    Repli d'adresse : sans --http mais avec SKILL_DISTILLER_MCP_ADDR, le
    transport HTTP démarre sur cette adresse (config 12-factor : un
    orchestrateur pilote le service par l'environnement, sans connaître
    la CLI). L'argument explicite reste prioritaire.
    """
    http = http_addr(http)
    token = os.environ.get("SKILL_DISTILLER_MCP_TOKEN") or None
    processor = McpProcessor()
    if http is not None:
        run_http(processor, http, token=token)
    else:
        run_stdio(processor)


if __name__ == "__main__":
    serve(sys.argv[1] if len(sys.argv) > 1 else None)
