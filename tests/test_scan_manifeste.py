"""Contrôle de cohérence de la copie de bl_core déposée pour les jobs.

Les jobs lisent un `bl_core/` copié à la main dans l'espace de travail. Une
mise à jour partielle (4 fichiers remplacés sur 18) a produit un
`AttributeError: module 'bl_core.extraction' has no attribute 'Referentiel'`
très loin de sa cause. `common.verifier_bl_core` transforme ce cas en une
erreur explicite au démarrage.

Ce manifeste est écrit à la main : il doit donc lui-même être vérifié. Un
symbole mal orthographié ferait échouer TOUS les déploiements, y compris les
bons — un garde-fou qui bloque le travail légitime est pire que pas de
garde-fou.
"""
import sys
import types
from pathlib import Path

import pytest

# Racine du projet, déduite de l'emplacement du test : les tests
# doivent tourner depuis n'importe quel clone, pas seulement le mien.
ROOT = Path(__file__).resolve().parent.parent


@pytest.fixture(scope="module")
def common():
    """Importe jobs/common.py en bouchonnant les dépendances Databricks,
    absentes de l'environnement de test."""
    # Seul le SDK Databricks est bouchonné : psycopg est réellement installé
    # et le remplacer casserait l'import de repository/rapports.
    for nom, attrs in (("databricks", {}),
                       ("databricks.sdk", {"WorkspaceClient": object})):
        if nom not in sys.modules:
            module = types.ModuleType(nom)
            for cle, val in attrs.items():
                setattr(module, cle, val)
            sys.modules[nom] = module
    sys.path.insert(0, str(ROOT / "jobs"))
    sys.path.insert(0, str(ROOT / "shared"))
    import common as module
    return module


def test_le_manifeste_ne_cite_que_des_symboles_existants(common):
    """Chaque symbole exigé doit exister pour de vrai dans bl_core."""
    import importlib

    introuvables = []
    for nom, symboles in common.SYMBOLES_REQUIS.items():
        module = importlib.import_module(f"bl_core.{nom}")
        introuvables += [f"{nom}.{s}" for s in symboles
                         if not hasattr(module, s)]
    assert not introuvables, (
        "Le manifeste exige des symboles absents de bl_core : "
        + ", ".join(introuvables))


def test_le_manifeste_couvre_ce_que_les_jobs_importent(common):
    """Tout module de bl_core importé par un job doit figurer au manifeste,
    sinon le contrôle laisserait passer une copie obsolète de ce fichier."""
    import ast

    importes = set()
    for chemin in (ROOT / "jobs").glob("*.py"):
        arbre = ast.parse(chemin.read_text())
        for noeud in ast.walk(arbre):
            if isinstance(noeud, ast.ImportFrom) and noeud.module == "bl_core":
                importes.update(a.name for a in noeud.names)
    oublies = importes - set(common.SYMBOLES_REQUIS)
    assert not oublies, f"Modules importés mais non contrôlés : {oublies}"


def test_le_controle_passe_sur_une_copie_saine(common):
    common.verifier_bl_core(*common.SYMBOLES_REQUIS)      # ne lève pas


def test_le_controle_signale_un_fichier_obsolete(common, monkeypatch):
    """Reproduit la panne réelle : extraction.py d'une version antérieure,
    sans `Referentiel`."""
    from bl_core import extraction

    monkeypatch.delattr(extraction, "Referentiel")
    with pytest.raises(RuntimeError) as capture:
        common.verifier_bl_core("extraction")
    message = str(capture.value)
    assert "extraction.py" in message and "Referentiel" in message
    # Le message doit dire QUOI FAIRE, pas seulement ce qui manque.
    assert "ENTIER" in message


def test_le_controle_signale_un_module_absent(common):
    """Fichier carrément manquant dans la copie."""
    common.SYMBOLES_REQUIS["module_fantome"] = ("peu_importe",)
    try:
        with pytest.raises(RuntimeError, match="import impossible"):
            common.verifier_bl_core("module_fantome")
    finally:
        del common.SYMBOLES_REQUIS["module_fantome"]


def test_les_jobs_trouvent_bl_core_dans_le_depot_sans_copie():
    """Un job lancé depuis le dépôt (dossier Git de l'espace de travail) doit
    trouver `shared/bl_core` tout seul : plus de copie à poser à côté des
    scripts, donc plus de mélange de versions après une mise à jour.

    Vérifié dans un sous-processus qui ne connaît QUE le dossier des scripts,
    comme une tâche de job réelle."""
    import subprocess

    code = (
        "import sys, types\n"
        "for nom in ('databricks', 'databricks.sdk'):\n"
        "    sys.modules[nom] = types.ModuleType(nom)\n"
        "sys.modules['databricks.sdk'].WorkspaceClient = object\n"
        f"sys.path.insert(0, {str(ROOT / 'jobs')!r})\n"
        "import common, bl_core\n"
        "print(bl_core.__file__)\n")
    resultat = subprocess.run([sys.executable, "-c", code], capture_output=True,
                              text=True, cwd="/", timeout=60,
                              env={"PATH": "/usr/bin:/bin", "BL_ENVIRONMENT": "local"})
    assert resultat.returncode == 0, resultat.stderr
    assert str(ROOT / "shared" / "bl_core") in resultat.stdout


NOTEBOOKS_JOBS = ("ingestion_scans", "traitement_scans", "sync_referentiels_erp",
                  "maintenance", "simulation_donnees")


def test_les_scripts_de_jobs_sont_des_notebooks_format_source():
    """Dans un dossier Git Databricks, un `.py` qui commence par
    `# Databricks notebook source` EST un notebook : la tâche « Notebook » le
    lance tel quel. Sans cet en-tête, il faudrait le convertir à la main dans
    l'espace de travail — une modification locale qui bloque le « pull »
    suivant. `common.py`, lui, doit rester un module importable."""
    for nom in NOTEBOOKS_JOBS:
        lignes = (ROOT / "jobs" / f"{nom}.py").read_text().splitlines()
        assert lignes[0] == "# Databricks notebook source", nom
        assert lignes[1].startswith("# MAGIC %pip install "), nom
        assert "# COMMAND ----------" in lignes[:6], nom
    assert not (ROOT / "jobs" / "common.py").read_text().startswith("# Databricks")
    # Tout script de jobs/ est soit un notebook déclaré, soit common.py.
    presents = {f.stem for f in (ROOT / "jobs").glob("*.py")}
    assert presents == set(NOTEBOOKS_JOBS) | {"common"}


def test_les_notebooks_installent_les_versions_de_l_application():
    """La cellule %pip des jobs et requirements.txt de l'application doivent
    épingler les MÊMES versions : jobs et application partagent `bl_core`."""
    epingles = {}
    for ligne in (ROOT / "src/app_administration/requirements.txt").read_text().splitlines():
        if "==" in ligne and not ligne.startswith("#"):
            nom, version = ligne.strip().split("==")
            epingles[nom] = version
    cellules = set()
    for nom in NOTEBOOKS_JOBS:
        cellule = (ROOT / "jobs" / f"{nom}.py").read_text().splitlines()[1]
        cellules.add(cellule)
        for paquet in cellule.split()[4:]:
            if "==" in paquet:
                nom_paquet, version = paquet.split("==")
                assert epingles[nom_paquet] == version, (nom, paquet)
    assert len(cellules) == 1, "les six notebooks doivent installer la même liste"
    cellule = cellules.pop()
    for requis in ("psycopg[binary]", "psycopg-pool", "pymupdf", "fpdf2"):
        assert f" {requis}==" in cellule, requis
    # Jamais streamlit ni databricks-sdk : le premier n'a rien à faire dans un
    # job, le second est fourni par l'environnement serverless.
    for nom in NOTEBOOKS_JOBS:
        cellule = (ROOT / "jobs" / f"{nom}.py").read_text().splitlines()[1]
        assert "streamlit" not in cellule and "databricks-sdk" not in cellule


def test_le_depot_passe_avant_une_ancienne_copie_de_bl_core(tmp_path):
    """Cas réel : une copie `jobs/bl_core/` d'une version antérieure est restée
    dans le dossier Git. Elle ne doit plus prendre le dessus sur
    `shared/bl_core` — sinon le job tourne avec un mélange de versions."""
    import shutil
    import subprocess

    (tmp_path / "jobs").mkdir()
    shutil.copy(ROOT / "jobs" / "common.py", tmp_path / "jobs" / "common.py")
    (tmp_path / "jobs" / "bl_core").mkdir()
    (tmp_path / "jobs" / "bl_core" / "__init__.py").write_text("ORIGINE = 'ancienne copie'\n")
    (tmp_path / "shared" / "bl_core").mkdir(parents=True)
    (tmp_path / "shared" / "bl_core" / "__init__.py").write_text("ORIGINE = 'depot'\n")
    code = (
        "import sys, types\n"
        "for nom in ('databricks', 'databricks.sdk'):\n"
        "    sys.modules[nom] = types.ModuleType(nom)\n"
        "sys.modules['databricks.sdk'].WorkspaceClient = object\n"
        f"sys.path.insert(0, {str(tmp_path / 'jobs')!r})\n"
        "import common, bl_core\n"
        "print(bl_core.ORIGINE)\n")
    resultat = subprocess.run([sys.executable, "-c", code], capture_output=True,
                              text=True, cwd="/", timeout=60,
                              env={"PATH": "/usr/bin:/bin", "BL_ENVIRONMENT": "local"})
    assert resultat.returncode == 0, resultat.stderr
    assert resultat.stdout.strip() == "depot"


def test_plus_aucune_notification_teams():
    """Les notifications Teams ont été retirées de la solution. Aucun réglage
    ne doit y renvoyer : une variable `BL_TEAMS_*` restée dans `app.yaml`, ou
    un `valueFrom` vers une ressource que l'app n'a plus, bloque le démarrage
    ou le déploiement. Le dépôt étant public, on vérifie aussi qu'aucune URL
    signée de flux n'y traîne."""
    yaml_app = (ROOT / "src/app_administration/app.yaml").read_text()
    assert "TEAMS" not in yaml_app.upper()
    hors_commentaires = "\n".join(
        ligne for ligne in yaml_app.splitlines() if not ligne.lstrip().startswith("#"))
    assert "valueFrom" not in hors_commentaires, "l'app ne dépend plus d'aucun secret"
    for dossier in ("shared/bl_core", "src/app_administration/bl_core"):
        assert not (ROOT / dossier / "teams.py").exists()
        assert not (ROOT / dossier / "notifications.py").exists()
    for fichier in [*ROOT.glob("jobs/*.py"), *ROOT.glob("shared/bl_core/*.py"),
                    ROOT / "src/app_administration/app.py",
                    ROOT / "src/app_administration/app.yaml"]:
        texte = fichier.read_text()
        assert "BL_TEAMS" not in texte and "webhook" not in texte.lower(), fichier
        assert "powerplatform" not in texte and "sig=" not in texte, fichier


def test_tout_symbole_de_bl_core_utilise_existe_pour_de_vrai():
    """Garde-fou né d'un incident : en retirant une fonctionnalité, des
    fonctions voisines de `repository` avaient disparu (`quai_pla`…). Les tests
    d'écran ne l'ont pas vu, car ils remplacent `repository` par des doublures.

    Ici, aucun bouchon : on relève par analyse du code chaque `module.nom`
    utilisé par l'application, les jobs et `bl_core` lui-même, puis on vérifie
    dans un sous-processus vierge que le VRAI module possède ce nom."""
    import ast
    import json
    import subprocess

    modules = sorted(f.stem for f in (ROOT / "shared" / "bl_core").glob("*.py")
                     if f.stem != "__init__")
    sources = [ROOT / "src/app_administration/app.py",
               *sorted((ROOT / "jobs").glob("*.py")),
               *sorted((ROOT / "shared" / "bl_core").glob("*.py"))]
    utilises: dict[str, set] = {}
    for fichier in sources:
        arbre = ast.parse(fichier.read_text())
        lies = {}                     # nom local -> module réel (alias compris)
        for noeud in ast.walk(arbre):
            if isinstance(noeud, ast.ImportFrom) and (
                    noeud.module == "bl_core"
                    or (noeud.level == 1 and noeud.module is None)):
                lies.update({a.asname or a.name: a.name for a in noeud.names
                             if a.name in modules})
        # Un nom réaffecté localement (variable homonyme) n'est plus le module.
        for noeud in ast.walk(arbre):
            if isinstance(noeud, (ast.Assign, ast.AnnAssign, ast.AugAssign)):
                cibles = noeud.targets if isinstance(noeud, ast.Assign) else [noeud.target]
                for cible in cibles:
                    if isinstance(cible, ast.Name):
                        lies.pop(cible.id, None)
        for noeud in ast.walk(arbre):
            if (isinstance(noeud, ast.Attribute) and isinstance(noeud.value, ast.Name)
                    and noeud.value.id in lies):
                utilises.setdefault(lies[noeud.value.id], set()).add(
                    (noeud.attr, fichier.relative_to(ROOT).as_posix()))
    assert "repository" in utilises and len(utilises["repository"]) > 50

    demande = {m: sorted({nom for nom, _ in noms}) for m, noms in utilises.items()}
    code = (
        "import importlib, json, sys\n"
        f"sys.path.insert(0, {str(ROOT / 'shared')!r})\n"
        f"demande = json.loads({json.dumps(demande)!r})\n"
        "manquants = {}\n"
        "for module, noms in demande.items():\n"
        "    reel = importlib.import_module('bl_core.' + module)\n"
        "    absents = [n for n in noms if not hasattr(reel, n)]\n"
        "    if absents:\n"
        "        manquants[module] = absents\n"
        "print(json.dumps(manquants))\n")
    resultat = subprocess.run(
        [sys.executable, "-c", code], capture_output=True, text=True, timeout=120,
        env={"PATH": "/usr/bin:/bin", "HOME": "/tmp", "BL_ENVIRONMENT": "local",
             "BL_PG_SCHEMA": "bl_scan", "PGHOST": "localhost", "PGUSER": "test",
             "PGDATABASE": "test"})
    assert resultat.returncode == 0, resultat.stderr[-2000:]
    manquants = json.loads(resultat.stdout.strip().splitlines()[-1])
    detail = {m: [(n, sorted(f for nom, f in utilises[m] if nom == n)) for n in noms]
              for m, noms in manquants.items()}
    assert not manquants, f"Symboles utilisés mais absents de bl_core : {detail}"


def test_les_valeurs_locales_servent_de_defaut_aux_jobs(common, tmp_path, monkeypatch):
    """`jobs/parametres_locaux.json` (non versionné) fournit le défaut d'un
    paramètre : plus besoin de modifier le code d'un job pour y inscrire l'hôte
    Lakebase ou la boîte de scan. Le paramètre du job, s'il est renseigné,
    reste prioritaire."""
    fichier = tmp_path / "parametres_locaux.json"
    fichier.write_text('{"_note": "ignorée", "pg_host": "ep-essai.exemple", '
                       '"boite_scan": "scans@essai.invalid"}', encoding="utf-8")
    monkeypatch.setattr(common, "FICHIER_LOCAL", fichier)

    class Widgets:
        def __init__(self, saisis):
            self.valeurs, self.saisis = {}, saisis

        def text(self, nom, defaut):
            self.valeurs[nom] = self.saisis.get(nom, defaut)

        def get(self, nom):
            return self.valeurs[nom]

    specs = [("pg_host", ""), ("boite_scan", ""), ("pg_schema", "bl_scan")]
    dbutils = types.SimpleNamespace(widgets=Widgets({}))
    assert common.lire_parametres(dbutils, specs) == {
        "pg_host": "ep-essai.exemple", "boite_scan": "scans@essai.invalid",
        "pg_schema": "bl_scan"}
    # Un paramètre saisi dans le job l'emporte ; laissé vide, le fichier s'applique.
    dbutils = types.SimpleNamespace(widgets=Widgets({"pg_host": "ep-du-job", "boite_scan": ""}))
    lus = common.lire_parametres(dbutils, specs)
    assert lus["pg_host"] == "ep-du-job" and lus["boite_scan"] == "scans@essai.invalid"
    # Fichier absent ou illisible : aucun effet, aucune erreur.
    monkeypatch.setattr(common, "FICHIER_LOCAL", tmp_path / "absent.json")
    assert common.parametres_locaux() == {}
    fichier.write_text("pas du json")
    monkeypatch.setattr(common, "FICHIER_LOCAL", fichier)
    assert common.parametres_locaux() == {}


def test_le_fichier_de_valeurs_locales_n_est_pas_versionne():
    """Il contient ce qui est propre à un espace de travail : il ne doit ni
    partir dans le dépôt (public), ni entrer en conflit lors d'un « pull »."""
    assert "jobs/parametres_locaux.json" in (ROOT / ".gitignore").read_text()
    assert not (ROOT / "jobs" / "parametres_locaux.json").exists()
    exemple = (ROOT / "jobs" / "parametres_locaux.exemple.json").read_text()
    assert "emotors" not in exemple.lower() and "themachineye" not in exemple.lower()


def test_la_copie_de_bl_core_de_l_application_est_identique():
    """L'application embarque une copie de `shared/bl_core` (Databricks Apps ne
    déploie que son dossier). Elle doit être STRICTEMENT identique à la source,
    composants compris — sinon l'application et les jobs divergent."""
    import filecmp

    source = ROOT / "shared" / "bl_core"
    copie = ROOT / "src" / "app_administration" / "bl_core"

    def fichiers(racine):
        return sorted(f.relative_to(racine).as_posix() for f in racine.rglob("*")
                      if f.is_file() and "__pycache__" not in f.parts)

    assert fichiers(source) == fichiers(copie)
    differents = [nom for nom in fichiers(source)
                  if not filecmp.cmp(source / nom, copie / nom, shallow=False)]
    assert not differents, f"Copie divergente : {differents}"
    assert "composants/visionneuse/index.html" in fichiers(copie)
