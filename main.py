from fastapi import FastAPI, HTTPException, Header
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import HTMLResponse
from pydantic import BaseModel
from sqlalchemy import create_engine, Column, String, Integer, Float, Boolean, DateTime, Text
from sqlalchemy.ext.declarative import declarative_base
from sqlalchemy.orm import sessionmaker
import anthropic
import asyncio
import os
import json
import traceback
import time
import uuid
import resend
from collections import defaultdict
from datetime import datetime
import re

app = FastAPI()


async def claude_sans_bloquer(**parametres):
    """Appel à Claude qui ne bloque pas le serveur, avec le client SYNCHRONE
    exécuté dans un fil à part.

    Le client asynchrone du SDK (`AsyncAnthropic`) échoue sur Railway avec
    « Connection error » alors que le client synchrone, utilisé par
    /analyze et les autres routes, fonctionne. `asyncio.to_thread` donne
    le même bénéfice — un ticket de caisse en cours ne fait plus attendre
    les suggestions des autres — sans changer de client.
    """
    client = anthropic.Anthropic(api_key=os.environ.get("ANTHROPIC_API_KEY"))
    parametres.setdefault("thinking", SANS_REFLEXION)
    return await asyncio.to_thread(lambda: client.messages.create(**parametres))


app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# MARK: — Modèles Claude
#
# Le modèle principal (analyse photo, menus, scores, génériques, courses)
# est une variable d'environnement : quand Anthropic retire un modèle
# (claude-sonnet-4-5 l'a été le 30 novembre 2026, et toutes ces routes
# répondaient 502 « model not found »), on le change dans Railway →
# Variables sans redéployer le code. Le modèle rapide des suggestions a
# sa propre variable, MODELE_SUGGESTIONS, plus bas.
MODELE_PRINCIPAL = os.environ.get("MODELE_PRINCIPAL", "claude-sonnet-5")

# Sonnet 5 « réfléchit » par défaut avant de répondre, et cette réflexion
# consomme le budget de sortie : sur un plan d'entraînement, 16 000 jetons
# partaient en réflexion et la réponse arrivait vide (stop_reason
# max_tokens, aucun bloc texte). Nos prompts demandent du JSON direct :
# on désactive la réflexion partout, comme avec Sonnet 4.5.
SANS_REFLEXION = {"type": "disabled"}

DATABASE_URL = os.environ.get("DATABASE_URL", "")
if DATABASE_URL.startswith("postgres://"):
    DATABASE_URL = DATABASE_URL.replace("postgres://", "postgresql+psycopg://", 1)
elif DATABASE_URL.startswith("postgresql://"):
    DATABASE_URL = DATABASE_URL.replace("postgresql://", "postgresql+psycopg://", 1)

engine = create_engine(DATABASE_URL) if DATABASE_URL else None
Base = declarative_base()

class PlatPartage(Base):
    __tablename__ = "plats_partages"
    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    nom = Column(String, nullable=False, unique=True)
    calories = Column(Integer, default=0)
    proteines_g = Column(Integer, default=0)
    glucides_g = Column(Integer, default=0)
    lipides_g = Column(Integer, default=0)
    score = Column(Integer, default=0)
    verdict = Column(String, default="")
    commentaire = Column(Text, default="")
    nutrients = Column(Text, default="[]")
    conseils = Column(Text, default="[]")
    valide = Column(Boolean, default=True)
    date_creation = Column(DateTime, default=datetime.utcnow)
    nombre_utilisations = Column(Integer, default=1)
    # Pour la PORTION décrite par les macros, comme elles. Nullables :
    # inconnu ≠ 0. Complétés par /admin/completer-aliments.
    sucres_g = Column(Integer, nullable=True)
    ag_satures_g = Column(Integer, nullable=True)
    fibres_g = Column(Integer, nullable=True)

class CorrectionPending(Base):
    __tablename__ = "corrections_pending"
    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    plat_id = Column(String, nullable=True)
    nom_original = Column(String, nullable=False)
    nom_corrige = Column(String, nullable=False)
    calories_corrige = Column(Integer, default=0)
    proteines_corrige = Column(Integer, default=0)
    glucides_corrige = Column(Integer, default=0)
    lipides_corrige = Column(Integer, default=0)
    # Nullables : une correction peut ne porter que sur les macros.
    sucres_corrige = Column(Integer, nullable=True)
    ag_satures_corrige = Column(Integer, nullable=True)
    fibres_corrige = Column(Integer, nullable=True)
    user_id = Column(String, nullable=False)
    statut = Column(String, default="pending")
    date_soumission = Column(DateTime, default=datetime.utcnow)

if engine:
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)

# MARK: — Email (Resend)
resend.api_key = os.environ.get("RESEND_API_KEY", "")
ADMIN_EMAIL = os.environ.get("ADMIN_EMAIL", "")

def envoyer_email_correction(correction_id: str, nom_original: str, nom_corrige: str, user_id: str):
    if not resend.api_key or not ADMIN_EMAIL:
        print("⚠️ Email non configuré")
        return
    
    lien_valider = f"https://web-production-c1f45.up.railway.app/admin/valider/{correction_id}"
    lien_rejeter = f"https://web-production-c1f45.up.railway.app/admin/rejeter/{correction_id}"
    
    try:
        resend.Emails.send({
            "from": "nutriscan@resend.dev",
            "to": ADMIN_EMAIL,
            "subject": f"NutriScan — Correction à valider : {nom_original}",
            "html": f"""
            <h2>Nouvelle correction soumise</h2>
            <p><strong>Utilisateur :</strong> {user_id[:8]}...</p>
            <p><strong>Nom original :</strong> {nom_original}</p>
            <p><strong>Nom corrigé :</strong> {nom_corrige}</p>
            <br>
            <a href="{lien_valider}" style="background:#22c55e;color:white;padding:12px 24px;border-radius:6px;text-decoration:none;margin-right:12px">
                ✅ Valider
            </a>
            <a href="{lien_rejeter}" style="background:#ef4444;color:white;padding:12px 24px;border-radius:6px;text-decoration:none">
                ❌ Rejeter
            </a>
            """
        })
        print(f"📧 Email envoyé pour correction {correction_id}")
    except Exception as e:
        print(f"❌ Erreur email: {e}")


# MARK: — Quotas
MAX_ANALYSES_PAR_JOUR = 100
user_analyses = defaultdict(list)

def verifier_quota(user_id: str) -> dict:
    now = time.time()
    hier = now - 86400
    user_analyses[user_id] = [t for t in user_analyses[user_id] if t > hier]
    appels = len(user_analyses[user_id])
    return {
        "autorise": appels < MAX_ANALYSES_PAR_JOUR,
        "appels_aujourd_hui": appels,
        "restants": max(0, MAX_ANALYSES_PAR_JOUR - appels),
        "maximum": MAX_ANALYSES_PAR_JOUR
    }

def enregistrer_appel(user_id: str):
    user_analyses[user_id].append(time.time())


# MARK: — Langue de l'utilisateur
#
# L'app envoie `langue` (« fr », « en », parfois « en-US ») dans les
# requêtes dont la réponse contient du texte lu par l'utilisateur :
# noms de plats, descriptions, verdicts, conseils, raisons d'achat,
# étapes de recette. Ces textes sont rédigés dans sa langue.
#
# Ce qui ne change JAMAIS de langue, quelle que soit la demande :
#   • les clés JSON ;
#   • les NOMS D'INGRÉDIENTS des analyses et des suggestions de repas,
#     nommés à la façon de la table Ciqual de l'Anses — l'app les
#     résout localement dans ciqual.sqlite, un nom anglais échouerait ;
#   • les codes stockés (« entree », « Lundi », catégories de frigo).
LANGUES = {"fr": "français", "en": "anglais"}


def _langue(code: str | None) -> str:
    """« fr » ou « en » (défaut fr) depuis ce qu'envoie l'app."""
    c = (code or "fr").strip().lower()[:2]
    return c if c in LANGUES else "fr"


def consigne_langue(langue: str, champs: str) -> str:
    """Paragraphe à insérer dans un prompt. Vide en français : les prompts
    sont écrits en français et Claude répond naturellement en français."""
    langue = _langue(langue)
    if langue == "fr":
        return ""
    return f"""
LANGUE : l'utilisateur lit l'application en {LANGUES[langue]}. Rédige en
{LANGUES[langue]} {champs}. Les clés JSON restent telles quelles."""


# MARK: — Modèles Pydantic
class AnalyzeRequest(BaseModel):
    image_base64: str
    age: int
    gender: str
    weight: int
    goal: str
    poids_plat: int
    nom_plat: str | None = None
    user_id: str = "anonymous"
    langue: str = "fr"

class SuggestionsRequest(BaseModel):
    prompt: str

class NextMealRequest(BaseModel):
    nom_repas: str
    score: int
    nutrients: list
    aliments_frigo: list[str] = []
    langue: str = "fr"

class ScanInventoryRequest(BaseModel):
    image_base64: str
    langue: str = "fr"

class RecipeRequest(BaseModel):
    aliments: list[str]
    aliment_principal: str | None = None
    langue: str = "fr"

class CorrectionRequest(BaseModel):
    nom_original: str
    nom_corrige: str
    calories: int
    proteines_g: int
    glucides_g: int
    lipides_g: int
    user_id: str
    # Facultatifs : absents quand l'utilisateur ne les connaît pas.
    sucres_g: int | None = None
    ag_satures_g: int | None = None
    fibres_g: int | None = None

class ScanMenuRequest(BaseModel):
    image_base64: str
    semaine: str
    langue: str = "fr"

class ScanPlanRequest(BaseModel):
    """Un plan d'entraînement à structurer : le texte extrait d'un PDF ou
    collé, et/ou des pages photographiées (base64 JPEG). `annee` aide à
    dater un plan qui n'écrit que « Mardi 10/11 »."""
    texte: str = ""
    images_base64: list[str] = []
    annee: int = 0
    langue: str = "fr"

class AnalysePlatCantineRequest(BaseModel):
    nom_plat: str
    type_plat: str
    langue: str = "fr"

class ScanReceiptRequest(BaseModel):
    prompt: str
    langue: str = "fr"


# MARK: — Normalisation numérique
def _to_int(valeur, defaut=0):
    """Convertit n'importe quoi en int : 72.5 -> 72, "650" -> 650, None -> defaut."""
    try:
        if valeur is None:
            return defaut
        if isinstance(valeur, bool):
            return defaut
        if isinstance(valeur, (int, float)):
            return int(round(float(valeur)))
        texte = str(valeur).strip().replace(",", ".")
        texte = re.sub(r"[^0-9.\-]", "", texte)
        return int(round(float(texte))) if texte not in ("", "-", ".") else defaut
    except Exception:
        return defaut


def _to_int_ou_none(valeur):
    """Comme _to_int, mais None reste None.

    Pour les nutriments secondaires (sucres, saturés, fibres), l'absence
    de donnée et le zéro sont deux informations différentes : une viande
    a 0 g de sucre, une fiche incomplète n'en sait rien. Swift lit un
    null JSON comme nil et affiche « non renseigné », là où un 0 serait
    pris pour une mesure.
    """
    if valeur is None or isinstance(valeur, bool):
        return None
    texte = str(valeur).strip()
    if texte == "" or texte.lower() in ("null", "none", "nan", "?", "-"):
        return None
    return _to_int(valeur, defaut=None)


def normaliser_resultat(result: dict) -> dict:
    """Garantit que tous les champs numériques sont des entiers (Swift attend des Int)."""
    if not isinstance(result, dict):
        return result

    result["score"] = _to_int(result.get("score"))
    result["nom"] = str(result.get("nom", "")).strip()
    result["description"] = str(result.get("description", "")).strip()
    result["verdict"] = str(result.get("verdict", "")).strip()
    result["commentaire"] = str(result.get("commentaire", "")).strip()

    macros = result.get("macros") or {}
    result["macros"] = {
        "calories": _to_int(macros.get("calories")),
        "proteines_g": _to_int(macros.get("proteines_g")),
        "glucides_g": _to_int(macros.get("glucides_g")),
        "lipides_g": _to_int(macros.get("lipides_g")),
        # Secondaires : null si Claude ne les a pas donnés.
        "sucres_g": _to_int_ou_none(macros.get("sucres_g")),
        "ag_satures_g": _to_int_ou_none(macros.get("ag_satures_g")),
        "fibres_g": _to_int_ou_none(macros.get("fibres_g")),
    }

    nutrients = result.get("nutrients") or []
    result["nutrients"] = [
        {
            "nom": str(n.get("nom", "")).strip(),
            "pct": _to_int(n.get("pct")),
            "niveau": str(n.get("niveau", "medium")).strip(),
        }
        for n in nutrients
        if isinstance(n, dict)
    ]

    conseils = result.get("conseils") or []
    result["conseils"] = [str(c).strip() for c in conseils if str(c).strip()]

    # Décomposition en ingrédients : mêmes contraintes de type que le reste,
    # et on écarte les lignes sans nom ou sans masse, inexploitables côté app.
    ingredients = result.get("ingredients") or []
    result["ingredients"] = [
        {
            "nom": str(i.get("nom", "")).strip(),
            # Libellé lisible dans la langue de l'utilisateur ; en français
            # (ou si Claude l'a omis) c'est le nom lui-même.
            "libelle": str(i.get("libelle") or i.get("nom", "")).strip(),
            "grammes": _to_int(i.get("grammes")),
            "calories": _to_int(i.get("calories")),
            "proteines_g": _to_int(i.get("proteines_g")),
            "glucides_g": _to_int(i.get("glucides_g")),
            "lipides_g": _to_int(i.get("lipides_g")),
            "sucres_g": _to_int_ou_none(i.get("sucres_g")),
            "ag_satures_g": _to_int_ou_none(i.get("ag_satures_g")),
            "fibres_g": _to_int_ou_none(i.get("fibres_g")),
        }
        for i in ingredients
        if isinstance(i, dict) and str(i.get("nom", "")).strip()
        and _to_int(i.get("grammes")) > 0
    ]

    return result


# MARK: — Helpers base partagée
def chercher_plat_partage(nom: str):
    if not engine:
        return None
    session = Session()
    try:
        nom_lower = nom.lower().strip()
        plats = session.query(PlatPartage).filter(PlatPartage.valide == True).all()
        
        def mots_significatifs(texte):
            mots = texte.lower().strip().split()
            return set(m[:-1] if m.endswith("s") and len(m) > 3 else m for m in mots if len(m) > 2)
        
        mots_recherche = mots_significatifs(nom_lower)
        
        for plat in plats:
            mots_plat = mots_significatifs(plat.nom)
            intersection = mots_plat.intersection(mots_recherche)
            union = min(len(mots_plat), len(mots_recherche))
            if union > 0 and len(intersection) / union >= 0.6:
                plat.nombre_utilisations += 1
                session.commit()
                print(f"✅ Trouvé dans base partagée : '{plat.nom}' pour '{nom}'")
                return plat
        return None
    except Exception as e:
        print(f"Erreur recherche plat: {e}")
        return None
    finally:
        session.close()

def sauvegarder_plat_partage(result: dict):
    if not engine:
        return
    session = Session()
    try:
        nom = result.get("nom", "")
        plats = session.query(PlatPartage).filter(PlatPartage.valide == True).all()
        
        def mots(texte):
            m = texte.lower().strip().split()
            return set(w[:-1] if w.endswith("s") and len(w) > 3 else w for w in m if len(w) > 2)
        
        mots_nom = mots(nom)
        plat_existant = None
        for p in plats:
            inter = mots(p.nom).intersection(mots_nom)
            uni = min(len(mots(p.nom)), len(mots_nom))
            if uni > 0 and len(inter) / uni >= 0.6:
                plat_existant = p
                break
        
        if plat_existant:
            macros = result.get("macros", {})
            plat_existant.calories = macros.get("calories", plat_existant.calories)
            plat_existant.proteines_g = macros.get("proteines_g", plat_existant.proteines_g)
            plat_existant.glucides_g = macros.get("glucides_g", plat_existant.glucides_g)
            plat_existant.lipides_g = macros.get("lipides_g", plat_existant.lipides_g)
            plat_existant.score = result.get("score", plat_existant.score)
            # Jamais une valeur connue remplacée par une inconnue.
            if macros.get("sucres_g") is not None: plat_existant.sucres_g = macros["sucres_g"]
            if macros.get("ag_satures_g") is not None: plat_existant.ag_satures_g = macros["ag_satures_g"]
            if macros.get("fibres_g") is not None: plat_existant.fibres_g = macros["fibres_g"]
            plat_existant.nombre_utilisations += 1
            session.commit()
            print(f"🔄 Plat mis à jour dans base partagée : {nom}")
        else:
            macros = result.get("macros", {})
            nouveau = PlatPartage(
                id=str(uuid.uuid4()),
                nom=nom,
                calories=macros.get("calories", 0),
                proteines_g=macros.get("proteines_g", 0),
                glucides_g=macros.get("glucides_g", 0),
                lipides_g=macros.get("lipides_g", 0),
                sucres_g=macros.get("sucres_g"),
                ag_satures_g=macros.get("ag_satures_g"),
                fibres_g=macros.get("fibres_g"),
                score=result.get("score", 0),
                verdict=result.get("verdict", ""),
                commentaire=result.get("commentaire", ""),
                nutrients=json.dumps(result.get("nutrients", [])),
                conseils=json.dumps(result.get("conseils", [])),
                valide=True
            )
            session.add(nouveau)
            session.commit()
            print(f"💾 Nouveau plat dans base partagée : {nom}")
    except Exception as e:
        print(f"Erreur sauvegarde plat: {e}")
        session.rollback()
    finally:
        session.close()


# MARK: — Parsing robuste des réponses Claude
def texte_reponse(response) -> str:
    """Le texte d'une réponse Claude : premier bloc de type « text »."""
    try:
        for bloc in (response.content or []):
            if getattr(bloc, "type", "") == "text" and getattr(bloc, "text", ""):
                return bloc.text
    except Exception:
        pass
    return ""


def parser_json_claude(response, defaut=None, contexte=""):
    """Extrait un JSON d'une réponse Claude, même tronquée ou entourée de markdown.

    Renvoie `defaut` (ou {}) si rien d'exploitable n'est trouvé.
    """
    defaut = {} if defaut is None else defaut

    # Le texte est dans le PREMIER BLOC DE TYPE « text », pas forcément le
    # premier bloc : les modèles récents peuvent en placer d'autres avant
    # (réflexion, outils). Lire content[0].text à l'aveugle donnait
    # « Réponse vide » sur une réponse parfaitement valide.
    raw = ""
    try:
        for bloc in (response.content or []):
            if getattr(bloc, "type", "") == "text" and getattr(bloc, "text", ""):
                raw = bloc.text
                break
    except Exception:
        raw = ""
    if not raw:
        types = [getattr(b, "type", "?") for b in (getattr(response, "content", None) or [])]
        print(f"[{contexte}] ❌ Réponse vide — stop_reason={getattr(response, 'stop_reason', None)}, blocs={types}")
        return defaut

    tronque = getattr(response, "stop_reason", None) == "max_tokens"
    if tronque:
        print(f"[{contexte}] ⚠️ Réponse tronquée par max_tokens ({len(raw)} chars)")

    clean = raw.replace("```json", "").replace("```", "").strip()

    # Guillemets typographiques éventuels
    clean = clean.replace("\u201c", '"').replace("\u201d", '"')

    # Objet {...} ou tableau [...] : on prend ce qui commence en premier
    debut_obj = clean.find("{")
    debut_arr = clean.find("[")
    if debut_obj == -1 and debut_arr == -1:
        print(f"[{contexte}] ❌ Aucun JSON détecté")
        return defaut

    if debut_arr != -1 and (debut_obj == -1 or debut_arr < debut_obj):
        ouvrant, fermant = "[", "]"
        debut = debut_arr
    else:
        ouvrant, fermant = "{", "}"
        debut = debut_obj

    clean = clean[debut:]
    fin = clean.rfind(fermant)
    if fin != -1:
        clean = clean[:fin + 1]

    try:
        return json.loads(clean)
    except json.JSONDecodeError as e:
        print(f"[{contexte}] ⚠️ Parse échoué ({e}) — réparation…")

    # Réparation 1 : virgules traînantes
    try:
        return json.loads(re.sub(r",(\s*[}\]])", r"\1", clean))
    except json.JSONDecodeError:
        pass

    # Réparation 2 : ne garder que les objets complets (cas de troncature)
    objets = re.findall(r"\{[^{}]*\}", clean)
    if objets:
        try:
            liste = json.loads("[" + ",".join(objets) + "]")
            print(f"[{contexte}] ✅ Réparé : {len(objets)} objet(s) récupéré(s)")
            if ouvrant == "[":
                return liste
            # On tente de replacer la liste sous sa clé d'origine
            cle = re.search(r'"(\w+)"\s*:\s*\[', clean)
            if cle:
                return {cle.group(1): liste}
            return liste
        except json.JSONDecodeError:
            pass

    print(f"[{contexte}] ❌ Réparation impossible")
    return defaut


# MARK: — Endpoints
@app.get("/")
def root():
    return {"message": "NutriScan API v1", "status": "running"}
from datetime import date as _date, timedelta as _timedelta
from fastapi import Query
 
 
class ClassementSemaine(Base):
    __tablename__ = "classement_assiduite"
    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    user_id = Column(String, nullable=False, index=True)      # appareil anonyme
    profil_id = Column(String, nullable=False, index=True)    # UUID du profil
    pseudo = Column(String, default="")
    semaine = Column(String, nullable=False, index=True)      # lundi, "2026-09-21"
    points = Column(Integer, default=0)
    repas = Column(Integer, default=0)
    jours_complets = Column(Integer, default=0)
    semaine_complete = Column(Boolean, default=False)
    maj = Column(DateTime, default=datetime.utcnow)
 
 
# create_all est idempotent : rappel ici pour que la table existe quel
# que soit l'endroit où ce bloc est collé.
if engine:
    Base.metadata.create_all(engine)
 
 
class ScoreSemaineEntrant(BaseModel):
    profil_id: str
    pseudo: str = ""
    semaine: str
    points: int = 0
    repas: int = 0
    jours_complets: int = 0
    semaine_complete: bool = False
 
 
class PublierClassementRequest(BaseModel):
    user_id: str
    semaines: list[ScoreSemaineEntrant]
 
 
def _lundi(d: _date) -> _date:
    return d - _timedelta(days=d.weekday())
 
 
def _semaine_valide(texte: str) -> bool:
    try:
        d = _date.fromisoformat(texte)
    except ValueError:
        return False
    # Un lundi, pas dans le futur
    return d.weekday() == 0 and d <= _lundi(_date.today())
 
 
@app.post("/classement/publier")
def publier_classement(req: PublierClassementRequest):
    """Enregistre ou met à jour les bilans hebdomadaires d'un appareil."""
    if not engine:
        raise HTTPException(status_code=503, detail="Base de données non disponible")
    if not req.user_id or len(req.semaines) > 60:
        raise HTTPException(status_code=400, detail="Requête invalide")
 
    db = Session()
    enregistres = 0
    try:
        for s in req.semaines:
            if not _semaine_valide(s.semaine):
                continue
            # Bornes de bon sens : 4 repas × 7 jours × 10 + 7 × 15 + 50
            points = max(0, min(int(s.points), 500))
            repas = max(0, min(int(s.repas), 60))
            jours = max(0, min(int(s.jours_complets), 7))
            pseudo = (s.pseudo or "").strip()[:24]
 
            ligne = db.query(ClassementSemaine).filter(
                ClassementSemaine.user_id == req.user_id,
                ClassementSemaine.profil_id == s.profil_id,
                ClassementSemaine.semaine == s.semaine,
            ).first()
 
            if ligne is None:
                ligne = ClassementSemaine(
                    user_id=req.user_id,
                    profil_id=s.profil_id,
                    semaine=s.semaine,
                )
                db.add(ligne)
 
            ligne.pseudo = pseudo
            ligne.points = points
            ligne.repas = repas
            ligne.jours_complets = jours
            ligne.semaine_complete = bool(s.semaine_complete) and jours == 7
            ligne.maj = datetime.utcnow()
            enregistres += 1
 
        db.commit()
        return {"enregistres": enregistres}
    except Exception as e:
        db.rollback()
        print(f"[classement] ERREUR publication : {e}")
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        db.close()
 
 
@app.get("/classement")
def classement(
    periode: str = Query("semaine"),
    user_id: str = Query(""),
    limit: int = Query(50, ge=1, le=200),
):
    """Palmarès de tous les utilisateurs sur la période.
 
    periode : "semaine" (semaine civile en cours), "mois" (semaines dont
    le lundi tombe dans le mois en cours), "total" (tout l'historique).
    """
    if not engine:
        raise HTTPException(status_code=503, detail="Base de données non disponible")
 
    aujourd_hui = _date.today()
    if periode == "semaine":
        debut = _lundi(aujourd_hui).isoformat()
    elif periode == "mois":
        debut = aujourd_hui.replace(day=1).isoformat()
    else:
        periode = "total"
        debut = None
 
    db = Session()
    try:
        requete = db.query(ClassementSemaine)
        if debut:
            requete = requete.filter(ClassementSemaine.semaine >= debut)
        lignes = requete.all()
    finally:
        db.close()
 
    # Agrégation par (appareil, profil)
    cumul: dict[tuple[str, str], dict] = {}
    for l in lignes:
        cle = (l.user_id, l.profil_id)
        c = cumul.setdefault(cle, {
            "user_id": l.user_id,
            "profil_id": l.profil_id,
            "pseudo": l.pseudo or "",
            "points": 0,
            "repas": 0,
            "jours_complets": 0,
            "semaines_completes": 0,
            "_maj": l.maj,
        })
        c["points"] += l.points or 0
        c["repas"] += l.repas or 0
        c["jours_complets"] += l.jours_complets or 0
        c["semaines_completes"] += 1 if l.semaine_complete else 0
        # Le pseudo le plus récent l'emporte
        if l.maj and c["_maj"] and l.maj >= c["_maj"]:
            c["pseudo"] = l.pseudo or ""
            c["_maj"] = l.maj
 
    tableau = sorted(
        cumul.values(),
        key=lambda c: (-c["points"], -c["jours_complets"], c["pseudo"].lower()),
    )
    for rang, c in enumerate(tableau, start=1):
        c["rang"] = rang
        c.pop("_maj", None)
 
    return {
        "periode": periode,
        "participants": len(tableau),
        "classement": tableau[:limit],
        "moi": [c for c in tableau if user_id and c["user_id"] == user_id],
    }
 

# =====================================================================
# Sucres, saturés, fibres : estimation en lot, et complétion de l'existant
#
# Une seule fonction d'estimation, utilisée par trois chemins :
#   • POST /estimer-secondaires      — l'app complète ses plats perso
#   • POST /admin/completer-aliments — l'administrateur complète les
#     tables partagées (aliments_generiques pour 100 g, plats_partages
#     pour la portion)
# Jusqu'à 30 aliments par appel Claude : un prompt, une réponse JSON,
# des valeurs cohérentes entre elles.
# =====================================================================

class AlimentAEstimer(BaseModel):
    nom: str
    calories: int = 0
    proteines_g: int = 0
    glucides_g: int = 0
    lipides_g: int = 0
    # Masse à laquelle les macros correspondent. 0 = inconnue : les
    # valeurs rendues portent alors « sur la portion décrite ».
    poids_g: int = 100


class EstimerSecondairesRequest(BaseModel):
    aliments: list[AlimentAEstimer]


def estimer_secondaires(aliments: list[dict]) -> list[dict | None]:
    """Pour chaque aliment, {sucres_g, ag_satures_g, fibres_g} entiers,
    pour la masse `poids_g` indiquée — ou None si Claude n'a rien rendu
    d'exploitable pour cet indice."""
    if not aliments:
        return []
    lignes = []
    for i, a in enumerate(aliments):
        masse = f"pour {a['poids_g']} g" if a.get("poids_g") else "pour la portion décrite"
        lignes.append(f"{i}. {a['nom']} — {masse} : {a.get('calories', 0)} kcal, "
                      f"{a.get('proteines_g', 0)} g protéines, {a.get('glucides_g', 0)} g glucides, "
                      f"{a.get('lipides_g', 0)} g lipides")
    prompt = f"""Pour chacun des aliments ou plats ci-dessous, estime les SUCRES TOTAUX,
les ACIDES GRAS SATURÉS et les FIBRES, en grammes, POUR LA MASSE INDIQUÉE
(pas pour 100 g, sauf si la masse indiquée est 100 g).

Les macros fournies sont celles de cette masse : tes valeurs doivent
rester cohérentes avec elles (sucres ≤ glucides, saturés ≤ lipides).
Appuie-toi sur la table Ciqual de l'Anses, ou sur les valeurs du
fabricant pour un produit de marque.

{chr(10).join(lignes)}

Réponds UNIQUEMENT en JSON valide (sans backticks, sans markdown), une
entrée par indice, dans l'ordre :
{{"resultats": [{{"i": 0, "sucres_g": 4, "ag_satures_g": 2, "fibres_g": 3}}, ...]}}

Donne un nombre pour chaque aliment, 0 quand il n'en contient pas (une
viande n'a pas de sucre). Ne saute aucun indice."""
    client = anthropic.Anthropic(api_key=os.environ.get("ANTHROPIC_API_KEY"))
    response = client.messages.create(thinking=SANS_REFLEXION, 
        model="claude-haiku-4-5-20251001",
        max_tokens=2500,
        messages=[{"role": "user", "content": prompt}],
    )
    brut = parser_json_claude(response, defaut={}, contexte="estimer-secondaires")
    par_indice: dict[int, dict] = {}
    for r in (brut.get("resultats") or []):
        if not isinstance(r, dict):
            continue
        i = _to_int(r.get("i"), defaut=-1)
        if 0 <= i < len(aliments):
            a = aliments[i]
            par_indice[i] = {
                "sucres_g": max(0, min(_to_int(r.get("sucres_g")), max(0, a.get("glucides_g", 0)) or 9999)),
                "ag_satures_g": max(0, min(_to_int(r.get("ag_satures_g")), max(0, a.get("lipides_g", 0)) or 9999)),
                "fibres_g": max(0, _to_int(r.get("fibres_g"))),
            }
    return [par_indice.get(i) for i in range(len(aliments))]


@app.post("/estimer-secondaires")
async def estimer_secondaires_route(req: EstimerSecondairesRequest):
    """L'app envoie ses plats sans détail, par paquets de 30 au plus."""
    aliments = [a.model_dump() for a in req.aliments][:30]
    if not aliments:
        return {"resultats": []}
    try:
        resultats = estimer_secondaires(aliments)
    except Exception as e:
        print(f"[estimer-secondaires] Claude indisponible : {e}")
        raise HTTPException(status_code=502, detail="Estimation indisponible")
    print(f"[estimer-secondaires] {sum(r is not None for r in resultats)}/{len(aliments)} estimé(s)")
    return {"resultats": resultats}


@app.post("/admin/completer-aliments")
async def completer_aliments(x_admin_secret: str = Header(default=""),
                             limite: int = 300):
    """Complète sucres/saturés/fibres partout où ils manquent, dans les
    deux tables partagées. Idempotent : ne touche que les lignes à NULL.
    `limite` borne le nombre de lignes traitées par appel."""
    attendu = os.environ.get("ADMIN_SECRET", "")
    if not attendu or x_admin_secret != attendu:
        raise HTTPException(status_code=403, detail="Accès refusé")
    if not engine:
        raise HTTPException(status_code=503, detail="Base indisponible")

    db = Session()
    bilan = {"aliments_generiques": 0, "plats_partages": 0, "echecs": 0}
    try:
        # 1. Aliments génériques : valeurs pour 100 g.
        lignes = db.query(AlimentGenerique).filter(
            AlimentGenerique.sucres_g.is_(None)).limit(limite).all()
        for debut in range(0, len(lignes), 30):
            paquet = lignes[debut:debut + 30]
            entrees = [{"nom": l.nom, "calories": l.calories or 0,
                        "proteines_g": l.proteines_g or 0, "glucides_g": l.glucides_g or 0,
                        "lipides_g": l.lipides_g or 0, "poids_g": 100} for l in paquet]
            try:
                resultats = estimer_secondaires(entrees)
            except Exception as e:
                print(f"[completer-aliments] paquet générique en échec : {e}")
                bilan["echecs"] += len(paquet)
                continue
            for l, r in zip(paquet, resultats):
                if r is None:
                    bilan["echecs"] += 1
                    continue
                l.sucres_g = r["sucres_g"]
                l.ag_satures_g = r["ag_satures_g"]
                # Les fibres existaient déjà : on ne remplace qu'un 0 douteux.
                if not l.fibres_g:
                    l.fibres_g = r["fibres_g"]
                bilan["aliments_generiques"] += 1
            db.commit()

        # 2. Plats partagés : valeurs pour la portion décrite.
        plats = db.query(PlatPartage).filter(
            PlatPartage.sucres_g.is_(None), PlatPartage.calories > 0).limit(limite).all()
        for debut in range(0, len(plats), 30):
            paquet = plats[debut:debut + 30]
            entrees = [{"nom": p.nom, "calories": p.calories or 0,
                        "proteines_g": p.proteines_g or 0, "glucides_g": p.glucides_g or 0,
                        "lipides_g": p.lipides_g or 0, "poids_g": 0} for p in paquet]
            try:
                resultats = estimer_secondaires(entrees)
            except Exception as e:
                print(f"[completer-aliments] paquet plats en échec : {e}")
                bilan["echecs"] += len(paquet)
                continue
            for p, r in zip(paquet, resultats):
                if r is None:
                    bilan["echecs"] += 1
                    continue
                p.sucres_g, p.ag_satures_g, p.fibres_g = r["sucres_g"], r["ag_satures_g"], r["fibres_g"]
                bilan["plats_partages"] += 1
            db.commit()
    except Exception as e:
        db.rollback()
        print(f"[completer-aliments] ERREUR : {type(e).__name__}: {e}")
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Complétion échouée : {type(e).__name__}")
    finally:
        db.close()

    print(f"[completer-aliments] {bilan}")
    return bilan



# =====================================================================
# Export / import en masse, pour corriger la base dans un tableur
#
# Aller-retour : GET /admin/exporter-aliments renvoie un CSV, on le
# corrige dans Numbers ou Excel, POST /admin/importer-plats (ou
# /admin/importer-aliments pour les génériques) le réécrit. Les deux
# routes partagent le format : UNE LIGNE PAR ALIMENT, valeurs PAR
# PORTION, avec la masse de la portion. C'est ainsi que les chaînes et
# les étiquettes publient leurs chiffres — on corrige ce qu'on lit.
# Script côté Mac : corriger_plats.py.
# =====================================================================

import csv as _csv
import io as _io
from fastapi.responses import PlainTextResponse as _PlainTextResponse

COLONNES_EXPORT = ["nom", "portion_g", "portion_libelle", "calories", "proteines_g",
                   "glucides_g", "lipides_g", "sucres_g", "ag_satures_g", "fibres_g", "score"]


def _vide_si_none(v):
    return "" if v is None else v


# =====================================================================
# Produits partagés et portions Ciqual communes
#
# produits_partages : une fiche par code-barres, recopiée de l'étiquette
# par un utilisateur (création ou correction dans l'app). Factuelle,
# donc partagée sans validation ; l'administrateur corrige ou retire
# une fiche depuis l'app. Au scan, l'app la consulte AVANT Open Food
# Facts (voir OpenFoodFacts.swift).
#
# portions_ciqual : les portions usuelles corrigées par l'administrateur
# pour les aliments Anses, téléchargées par chaque app au lancement.
# =====================================================================

class ProduitPartage(Base):
    __tablename__ = "produits_partages"
    code_barres = Column(String, primary_key=True)
    nom = Column(String, nullable=False)
    marque = Column(String, default="")
    quantite = Column(String, default="")
    categorie = Column(String, default="Autre")
    # Pour 100 g (ou 100 ml si boisson)
    energie_kcal = Column(Float, default=0)
    proteines_g = Column(Float, default=0)
    glucides_g = Column(Float, default=0)
    lipides_g = Column(Float, default=0)
    sucres_g = Column(Float, nullable=True)
    ag_satures_g = Column(Float, nullable=True)
    fibres_g = Column(Float, nullable=True)
    boisson = Column(Boolean, default=False)
    valide = Column(Boolean, default=True)
    user_id = Column(String, default="")
    nombre_utilisations = Column(Integer, default=1)
    date_maj = Column(DateTime, default=datetime.utcnow)
    # D'où vient la fiche : « utilisateur » (saisie ou corrigée par
    # quelqu'un), « admin » (import), « off » (Open Food Facts en direct,
    # automatique, jamais relue par un humain). L'humain prime : une
    # fiche « off » est remplacée par la première saisie humaine.
    source = Column(String, default="utilisateur")


class CodeInconnu(Base):
    """Un code-barres que personne — base commune, Open Food Facts — ne
    connaît. Compté à chaque échec de scan : c'est la liste des produits
    qu'il faut saisir, dans l'ordre où les utilisateurs les rencontrent.
    Aucune donnée personnelle : le code, un compteur, deux dates."""
    __tablename__ = "codes_inconnus"
    code_barres = Column(String, primary_key=True)
    nombre = Column(Integer, default=1)
    premiere_date = Column(DateTime, default=datetime.utcnow)
    derniere_date = Column(DateTime, default=datetime.utcnow)
    # Vrai dès qu'une fiche existe (saisie, ou trouvée sur OFF plus tard).
    resolu = Column(Boolean, default=False)


class PortionCiqual(Base):
    __tablename__ = "portions_ciqual"
    source_code = Column(String, primary_key=True)
    grammes = Column(Float, nullable=False)
    libelle = Column(String, default="")
    date_maj = Column(DateTime, default=datetime.utcnow)


if engine:
    Base.metadata.create_all(engine)


class ProduitPartageRequete(BaseModel):
    code_barres: str
    nom: str
    marque: str = ""
    quantite: str = ""
    categorie: str = "Autre"
    energie_kcal: float = 0
    proteines_g: float = 0
    glucides_g: float = 0
    lipides_g: float = 0
    sucres_g: float | None = None
    ag_satures_g: float | None = None
    fibres_g: float | None = None
    boisson: bool = False
    user_id: str = ""
    valide: bool = True


class LotProduitsRequete(BaseModel):
    produits: list[ProduitPartageRequete]


def _code_barres_valide(code: str) -> bool:
    """Un vrai code-barres : 8 à 14 chiffres. Les clés « nom-… » des
    génériques et « perso-… » ne sont pas partagées ici."""
    return code.isdigit() and 8 <= len(code) <= 14


def _produit_vers_dict(p: ProduitPartage) -> dict:
    return {"code_barres": p.code_barres, "nom": p.nom, "marque": p.marque or "",
            "quantite": p.quantite or "", "categorie": p.categorie or "Autre",
            "energie_kcal": p.energie_kcal, "proteines_g": p.proteines_g,
            "glucides_g": p.glucides_g, "lipides_g": p.lipides_g,
            "sucres_g": p.sucres_g, "ag_satures_g": p.ag_satures_g, "fibres_g": p.fibres_g,
            "boisson": bool(p.boisson), "utilisations": p.nombre_utilisations,
            "source": p.source or "utilisateur",
            "date_maj": p.date_maj.isoformat() if p.date_maj else None}


def _enregistrer_produits(db, produits: list, admin: bool = False) -> tuple[int, int]:
    """Upsert par code-barres. Sans droits admin, une fiche existante
    n'est écrasée que par des valeurs plus complètes (sucres, saturés ou
    fibres renseignés là où ils manquaient) ou par son auteur."""
    enregistres, ignores = 0, 0
    for p in produits:
        code = p.code_barres.strip()
        if not _code_barres_valide(code) or len(p.nom.strip()) < 2 or p.energie_kcal <= 0:
            ignores += 1
            continue
        existant = db.query(ProduitPartage).filter(ProduitPartage.code_barres == code).first()
        if existant and not admin and existant.user_id and existant.user_id != p.user_id:
            apporte = any(getattr(existant, c) is None and getattr(p, c) is not None
                          for c in ("sucres_g", "ag_satures_g", "fibres_g"))
            if not apporte:
                existant.nombre_utilisations += 1
                ignores += 1
                continue
        ligne = existant or ProduitPartage(code_barres=code, user_id=p.user_id)
        ligne.nom = p.nom.strip()
        ligne.marque = p.marque.strip()
        ligne.quantite = p.quantite.strip()
        ligne.categorie = p.categorie.strip() or "Autre"
        ligne.energie_kcal = p.energie_kcal
        ligne.proteines_g = p.proteines_g
        ligne.glucides_g = p.glucides_g
        ligne.lipides_g = p.lipides_g
        # Une valeur connue n'est jamais remplacée par « inconnu ».
        if p.sucres_g is not None: ligne.sucres_g = p.sucres_g
        if p.ag_satures_g is not None: ligne.ag_satures_g = p.ag_satures_g
        if p.fibres_g is not None: ligne.fibres_g = p.fibres_g
        ligne.boisson = p.boisson
        if admin:
            ligne.valide = p.valide
        ligne.source = "admin" if admin else "utilisateur"
        ligne.date_maj = datetime.utcnow()
        if not existant:
            db.add(ligne)
        enregistres += 1
        _marquer_code_resolu(db, code)
    return enregistres, ignores


def _marquer_code_resolu(db, code: str):
    """Le code a désormais une fiche : il sort de la liste des manquants."""
    try:
        inconnu = db.query(CodeInconnu).filter(CodeInconnu.code_barres == code).first()
        if inconnu and not inconnu.resolu:
            inconnu.resolu = True
    except Exception as e:
        print(f"[codes-inconnus] marquage impossible : {e}")


def _noter_code_inconnu(db, code: str):
    """Un scan a échoué partout : on compte, sans rien d'autre."""
    try:
        inconnu = db.query(CodeInconnu).filter(CodeInconnu.code_barres == code).first()
        if inconnu:
            inconnu.nombre += 1
            inconnu.derniere_date = datetime.utcnow()
            inconnu.resolu = False
        else:
            db.add(CodeInconnu(code_barres=code))
        db.commit()
    except Exception as e:
        db.rollback()
        print(f"[codes-inconnus] enregistrement impossible : {e}")


# MARK: — Open Food Facts en direct

# OFF demande un contact dans le User-Agent : il vient de la variable
# d'environnement OFF_CONTACT (Railway → Variables), jamais du code.
OFF_USER_AGENT = f"Couleur/1.0 ({os.environ.get('OFF_CONTACT', 'contact: voir fiche App Store')})"
OFF_DELAI_S = 4.0
# Une fiche automatique est redemandée à OFF passé ce délai : recettes
# reformulées, portions changées. Une fiche humaine n'est jamais touchée.
OFF_FRAICHEUR_JOURS = 180


def _off_nombre(nutriments: dict, *cles):
    for c in cles:
        v = nutriments.get(c)
        if isinstance(v, (int, float)):
            return float(v)
    return None


async def _fiche_off_en_direct(code: str):
    """Interroge Open Food Facts pour un code et renvoie un ProduitPartage
    (non ajouté) si la fiche est COMPLÈTE et COHÉRENTE — ou None.

    Complète : énergie et les quatre macros pour 100 g. Cohérente :
    4·P + 4·G + 9·L ne s'écarte pas de plus de 35 % des kcal (alcool et
    polyols expliquent l'écart toléré). Une fiche OFF incomplète est
    pire qu'une absence : elle bloquerait la saisie manuelle.
    """
    try:
        import httpx  # dépendance du SDK anthropic, toujours présente
        url = (f"https://world.openfoodfacts.org/api/v2/product/{code}"
               "?fields=product_name,product_name_fr,brands,quantity,nutriments,categories_tags")
        async with httpx.AsyncClient(timeout=OFF_DELAI_S,
                                     headers={"User-Agent": OFF_USER_AGENT}) as client:
            r = await client.get(url)
        if r.status_code != 200:
            return None
        j = r.json()
        if j.get("status") != 1 or not isinstance(j.get("product"), dict):
            return None
        prod = j["product"]
        n = prod.get("nutriments") or {}
        kcal = _off_nombre(n, "energy-kcal_100g")
        if kcal is None:
            kj = _off_nombre(n, "energy-kj_100g", "energy_100g")
            kcal = kj / 4.184 if kj else None
        prot = _off_nombre(n, "proteins_100g")
        gluc = _off_nombre(n, "carbohydrates_100g")
        lip = _off_nombre(n, "fat_100g")
        if kcal is None or kcal <= 0 or None in (prot, gluc, lip):
            return None
        if kcal > 950 or prot > 100 or gluc > 100 or lip > 100:
            return None
        attendu = 4 * prot + 4 * gluc + 9 * lip
        if attendu > 0 and abs(attendu - kcal) > 0.35 * max(kcal, 20):
            print(f"[off-direct] {code} rejeté : {kcal:.0f} kcal pour P{prot} G{gluc} L{lip}")
            return None
        nom = (prod.get("product_name_fr") or prod.get("product_name") or "").strip()
        if len(nom) < 2:
            return None
        quantite = (prod.get("quantity") or "").strip()
        categories = prod.get("categories_tags") or []
        boisson = any("beverage" in c or "boisson" in c for c in categories) \
            or bool(re.search(r"\b(ml|cl|l)\b", quantite.lower()))
        fiche = ProduitPartage(
            code_barres=code, nom=nom[:120],
            marque=(prod.get("brands") or "").split(",")[0].strip()[:60],
            quantite=quantite[:40],
            categorie="Boissons" if boisson else "Autre",
            energie_kcal=round(kcal, 1), proteines_g=round(prot, 1),
            glucides_g=round(gluc, 1), lipides_g=round(lip, 1),
            sucres_g=_off_nombre(n, "sugars_100g"),
            ag_satures_g=_off_nombre(n, "saturated-fat_100g"),
            fibres_g=_off_nombre(n, "fiber_100g"),
            boisson=boisson, valide=True, user_id="", source="off",
            nombre_utilisations=1, date_maj=datetime.utcnow())
        return fiche
    except Exception as e:
        print(f"[off-direct] {code} : {type(e).__name__}: {e}")
        return None


@app.post("/produit-partage")
async def partager_produit(req: ProduitPartageRequete):
    """Un utilisateur crée ou corrige un produit : la fiche rejoint la
    base commune."""
    if not engine:
        raise HTTPException(status_code=503, detail="Base indisponible")
    db = Session()
    try:
        n, ignores = _enregistrer_produits(db, [req])
        db.commit()
        return {"enregistres": n, "ignores": ignores}
    except Exception as e:
        db.rollback()
        print(f"[produit-partage] ERREUR : {type(e).__name__}: {e}")
        raise HTTPException(status_code=500, detail="Partage impossible")
    finally:
        db.close()


@app.post("/produit-partage/lot")
async def partager_produits_lot(req: LotProduitsRequete):
    """Envoi groupé : un utilisateur partage d'un coup ses produits
    déjà saisis (bouton dans Administration → Produits)."""
    if not engine:
        raise HTTPException(status_code=503, detail="Base indisponible")
    db = Session()
    try:
        n, ignores = _enregistrer_produits(db, req.produits[:500])
        db.commit()
        print(f"[produit-partage] lot : {n} enregistré(s), {ignores} ignoré(s)")
        return {"enregistres": n, "ignores": ignores}
    except Exception as e:
        db.rollback()
        print(f"[produit-partage] ERREUR lot : {type(e).__name__}: {e}")
        raise HTTPException(status_code=500, detail="Partage impossible")
    finally:
        db.close()


@app.get("/produit/{code_barres}")
async def produit_partage(code_barres: str):
    """La fiche commune d'un code-barres, ou 404. Consultée par l'app
    avant son extrait Open Food Facts embarqué.

    Trois temps :
      1. la base commune (fiche humaine, ou fiche OFF déjà rapatriée) ;
      2. sinon Open Food Facts EN DIRECT : si la fiche est complète et
         cohérente, elle est enregistrée (source « off ») et servie —
         le produit scanné une fois par quelqu'un existe pour tous ;
      3. sinon le code est compté dans `codes_inconnus`, et 404 : l'app
         passe à son extrait local puis à la saisie manuelle.
    Une fiche « off » de plus de six mois est redemandée au passage.
    """
    if not engine:
        raise HTTPException(status_code=503, detail="Base indisponible")
    code = code_barres.strip()
    db = Session()
    try:
        p = db.query(ProduitPartage).filter(ProduitPartage.code_barres == code,
                                            ProduitPartage.valide == True).first()
        if p and p.source == "off" and p.date_maj and \
                (datetime.utcnow() - p.date_maj).days > OFF_FRAICHEUR_JOURS:
            fraiche = await _fiche_off_en_direct(code)
            if fraiche:
                for c in ("nom", "marque", "quantite", "categorie", "energie_kcal", "proteines_g",
                          "glucides_g", "lipides_g", "sucres_g", "ag_satures_g", "fibres_g", "boisson"):
                    setattr(p, c, getattr(fraiche, c))
                p.date_maj = datetime.utcnow()
                print(f"[off-direct] {code} rafraîchi : {p.nom}")
        if not p:
            if not _code_barres_valide(code):
                raise HTTPException(status_code=404, detail="Code invalide")
            p = await _fiche_off_en_direct(code)
            if p:
                # Une fiche dévalidée par l'administrateur ne revient pas
                # par la porte de derrière.
                existante = db.query(ProduitPartage).filter(ProduitPartage.code_barres == code).first()
                if existante:
                    raise HTTPException(status_code=404, detail="Produit retiré")
                db.add(p)
                _marquer_code_resolu(db, code)
                print(f"[off-direct] {code} rapatrié : {p.nom} ({p.marque}), {p.energie_kcal:.0f} kcal")
            else:
                _noter_code_inconnu(db, code)
                raise HTTPException(status_code=404, detail="Produit inconnu")
        else:
            p.nombre_utilisations += 1
        db.commit()
        return _produit_vers_dict(p)
    except HTTPException:
        raise
    except Exception as e:
        db.rollback()
        print(f"[produit] {code} : {type(e).__name__}: {e}")
        raise HTTPException(status_code=500, detail="Erreur serveur")
    finally:
        db.close()


@app.get("/admin/codes-inconnus")
async def codes_inconnus_json(inclure_resolus: bool = False, limite: int = 500,
                              x_admin_secret: str = Header(default="")):
    """Les codes-barres que personne ne connaît, les plus demandés d'abord."""
    attendu = os.environ.get("ADMIN_SECRET", "")
    if not attendu or x_admin_secret != attendu:
        raise HTTPException(status_code=403, detail="Accès refusé")
    if not engine:
        raise HTTPException(status_code=503, detail="Base indisponible")
    db = Session()
    try:
        q = db.query(CodeInconnu)
        if not inclure_resolus:
            q = q.filter(CodeInconnu.resolu == False)
        lignes = q.order_by(CodeInconnu.nombre.desc(), CodeInconnu.derniere_date.desc()).limit(limite).all()
        return {"codes": [{"code_barres": c.code_barres, "nombre": c.nombre, "resolu": bool(c.resolu),
                           "premiere_date": c.premiere_date.isoformat() if c.premiere_date else None,
                           "derniere_date": c.derniere_date.isoformat() if c.derniere_date else None}
                          for c in lignes]}
    finally:
        db.close()


@app.get("/admin/codes-inconnus/page", response_class=HTMLResponse)
async def codes_inconnus_page(cle: str = ""):
    """La même liste, lisible dans un navigateur, avec pour chaque code un
    lien vers sa page Open Food Facts et un bouton « Réessayer OFF »."""
    attendu = os.environ.get("ADMIN_SECRET", "")
    if not attendu or cle != attendu:
        return HTMLResponse("<h1>Accès refusé</h1>", status_code=403)
    if not engine:
        return HTMLResponse("<h1>Base de données non disponible</h1>")
    import html as _html
    e = _html.escape
    db = Session()
    try:
        lignes = db.query(CodeInconnu).filter(CodeInconnu.resolu == False) \
                   .order_by(CodeInconnu.nombre.desc(), CodeInconnu.derniere_date.desc()).limit(300).all()
        resolus = db.query(CodeInconnu).filter(CodeInconnu.resolu == True).count()
        rows = "".join(
            f"<tr><td><code>{e(c.code_barres)}</code></td><td style='text-align:right'>{c.nombre}</td>"
            f"<td>{c.premiere_date.strftime('%d/%m') if c.premiere_date else ''}</td>"
            f"<td>{c.derniere_date.strftime('%d/%m') if c.derniere_date else ''}</td>"
            f"<td><a href='https://fr.openfoodfacts.org/produit/{e(c.code_barres)}' target='_blank'>OFF</a> · "
            f"<a href='/admin/codes-inconnus/reessayer/{e(c.code_barres)}?cle={e(cle)}'>Réessayer</a></td></tr>"
            for c in lignes)
        return HTMLResponse(f"""<!doctype html><html lang="fr"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>Codes inconnus</title>
<style>body{{font-family:-apple-system,sans-serif;margin:24px;max-width:720px}}table{{border-collapse:collapse;width:100%}}
td,th{{padding:6px 8px;border-bottom:1px solid #ddd;text-align:left}}</style></head><body>
<h1>Codes-barres inconnus</h1>
<p>{len(lignes)} en attente · {resolus} résolus depuis. Les plus scannés d'abord : ce sont les produits à saisir en priorité
(scan dans l'app → « Saisir l'étiquette »), ou à retrouver sur Open Food Facts quand la fiche y a été complétée depuis.</p>
<table><tr><th>Code</th><th>Scans</th><th>Premier</th><th>Dernier</th><th></th></tr>{rows or "<tr><td colspan=5>Aucun.</td></tr>"}</table>
</body></html>""")
    finally:
        db.close()


@app.get("/admin/codes-inconnus/reessayer/{code_barres}", response_class=HTMLResponse)
async def codes_inconnus_reessayer(code_barres: str, cle: str = ""):
    """Redemande la fiche à Open Food Facts ; si elle est devenue
    complète, elle entre dans la base commune et le code est résolu."""
    attendu = os.environ.get("ADMIN_SECRET", "")
    if not attendu or cle != attendu:
        return HTMLResponse("<h1>Accès refusé</h1>", status_code=403)
    if not engine:
        return HTMLResponse("<h1>Base de données non disponible</h1>")
    code = code_barres.strip()
    db = Session()
    try:
        if db.query(ProduitPartage).filter(ProduitPartage.code_barres == code).first():
            _marquer_code_resolu(db, code)
            db.commit()
            message = "Une fiche existe déjà pour ce code : marqué résolu."
        else:
            p = await _fiche_off_en_direct(code)
            if p:
                db.add(p)
                _marquer_code_resolu(db, code)
                db.commit()
                message = f"Fiche rapatriée : {p.nom} ({p.marque}), {p.energie_kcal:.0f} kcal / 100 g."
            else:
                message = "Open Food Facts ne connaît pas ce produit, ou sa fiche est incomplète."
        retour = f"/admin/codes-inconnus/page?cle={cle}"
        return HTMLResponse(f"<!doctype html><meta charset='utf-8'><body style='font-family:-apple-system,sans-serif;margin:24px'>"
                            f"<p>{message}</p><p><a href='{retour}'>← Retour à la liste</a></p></body>")
    finally:
        db.close()


@app.get("/produits-partages")
async def produits_partages_tous():
    """Toute la base commune des produits (fiches valides), pour que
    chaque app la fouille EN LOCAL par le nom et la marque — jusqu'ici,
    un produit partagé n'était atteignable qu'en scannant son code-barres.
    Public, comme /produit/{code_barres} et /aliments-generiques : des
    valeurs nutritionnelles, pas des données personnelles. Téléchargé au
    plus une fois par heure par chaque app."""
    if not engine:
        return {"produits": [], "total": 0}
    db = Session()
    try:
        lignes = db.query(ProduitPartage).filter(ProduitPartage.valide == True) \
                   .order_by(ProduitPartage.nom).all()
        return {"total": len(lignes), "produits": [_produit_vers_dict(p) for p in lignes]}
    finally:
        db.close()


@app.post("/admin/importer-produits")
async def importer_produits(req: LotProduitsRequete, x_admin_secret: str = Header(default="")):
    """Correction administrateur : écrase, et `valide: false` retire une
    fiche de la base commune."""
    attendu = os.environ.get("ADMIN_SECRET", "")
    if not attendu or x_admin_secret != attendu:
        raise HTTPException(status_code=403, detail="Accès refusé")
    if not engine:
        raise HTTPException(status_code=503, detail="Base indisponible")
    db = Session()
    try:
        n, ignores = _enregistrer_produits(db, req.produits, admin=True)
        db.commit()
        return {"enregistres": n, "ignores": ignores}
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Import échoué : {type(e).__name__}")
    finally:
        db.close()


class PortionCiqualRequete(BaseModel):
    source_code: str
    grammes: float
    libelle: str = ""


class LotPortionsRequete(BaseModel):
    portions: list[PortionCiqualRequete]


@app.get("/portions-ciqual")
async def portions_ciqual():
    """Toutes les portions corrigées, pour que chaque app les applique
    à sa base Ciqual embarquée."""
    if not engine:
        return {"portions": []}
    db = Session()
    try:
        return {"portions": [{"source_code": p.source_code, "grammes": p.grammes, "libelle": p.libelle or ""}
                             for p in db.query(PortionCiqual).all()]}
    finally:
        db.close()


@app.post("/admin/portions-ciqual")
async def definir_portions_ciqual(req: LotPortionsRequete, x_admin_secret: str = Header(default="")):
    """Upsert ; grammes à 0 supprime la portion."""
    attendu = os.environ.get("ADMIN_SECRET", "")
    if not attendu or x_admin_secret != attendu:
        raise HTTPException(status_code=403, detail="Accès refusé")
    if not engine:
        raise HTTPException(status_code=503, detail="Base indisponible")
    db = Session()
    try:
        n = 0
        for p in req.portions:
            code = p.source_code.strip()
            if not code:
                continue
            existant = db.query(PortionCiqual).filter(PortionCiqual.source_code == code).first()
            if p.grammes <= 0:
                if existant:
                    db.delete(existant)
                    n += 1
                continue
            ligne = existant or PortionCiqual(source_code=code)
            ligne.grammes = p.grammes
            ligne.libelle = p.libelle.strip()
            ligne.date_maj = datetime.utcnow()
            if not existant:
                db.add(ligne)
            n += 1
        db.commit()
        return {"enregistrees": n}
    except Exception as e:
        db.rollback()
        raise HTTPException(status_code=500, detail=f"Échec : {type(e).__name__}")
    finally:
        db.close()

@app.get("/admin/liste-aliments")
async def liste_aliments(table: str = "generiques", limite: int = 5000, q: str = "",
                         x_admin_secret: str = Header(default="")):
    """Même contenu que l'export CSV, en JSON, pour l'écran Administration
    de l'app. Génériques : valeurs POUR 100 g + portion usuelle. Plats :
    valeurs de la portion analysée.

    `limite` est passée de 500 à 5 000 : triée par nom, la liste coupait
    tout ce qui venait après la 500e entrée (« radish » n'apparaissait
    jamais). `q` filtre par nom côté serveur, sans tenir compte de la casse.
    """
    attendu = os.environ.get("ADMIN_SECRET", "")
    if not attendu or x_admin_secret != attendu:
        raise HTTPException(status_code=403, detail="Accès refusé")
    if not engine:
        raise HTTPException(status_code=503, detail="Base indisponible")
    db = Session()
    try:
        filtre = f"%{q.strip()}%" if q.strip() else None
        if table == "produits":
            req_ = db.query(ProduitPartage)
            if filtre:
                req_ = req_.filter(ProduitPartage.nom.ilike(filtre))
            lignes = req_.order_by(ProduitPartage.nom).limit(limite).all()
            return {"table": "produits", "aliments": [dict(_produit_vers_dict(p), valide=bool(p.valide))
                                                      for p in lignes]}
        if table == "plats":
            lignes = db.query(PlatPartage).filter(PlatPartage.valide == True).order_by(PlatPartage.nom).limit(limite).all()
            return {"table": "plats", "aliments": [{
                "nom": p.nom, "calories": p.calories, "proteines_g": p.proteines_g,
                "glucides_g": p.glucides_g, "lipides_g": p.lipides_g,
                "sucres_g": p.sucres_g, "ag_satures_g": p.ag_satures_g, "fibres_g": p.fibres_g,
                "score": p.score, "utilisations": p.nombre_utilisations} for p in lignes]}
        req_ = db.query(AlimentGenerique)
        if filtre:
            req_ = req_.filter(AlimentGenerique.nom.ilike(filtre))
        lignes = req_.order_by(AlimentGenerique.nom).limit(limite).all()
        return {"table": "generiques", "aliments": [{
            "nom": a.nom, "calories": a.calories, "proteines_g": a.proteines_g,
            "glucides_g": a.glucides_g, "lipides_g": a.lipides_g,
            "sucres_g": a.sucres_g, "ag_satures_g": a.ag_satures_g, "fibres_g": a.fibres_g,
            "portion_g": a.portion_g, "portion_libelle": a.portion_libelle or "",
            "utilisations": a.nombre_demandes} for a in lignes]}
    finally:
        db.close()

@app.get("/admin/exporter-aliments")
async def exporter_aliments(table: str = "generiques",
                            x_admin_secret: str = Header(default="")):
    """CSV de la table demandée : `generiques` (aliments par nom) ou
    `plats` (plats photo partagés). Même colonnes dans les deux cas."""
    attendu = os.environ.get("ADMIN_SECRET", "")
    if not attendu or x_admin_secret != attendu:
        raise HTTPException(status_code=403, detail="Accès refusé")
    if not engine:
        raise HTTPException(status_code=503, detail="Base indisponible")

    tampon = _io.StringIO()
    w = _csv.writer(tampon)
    w.writerow(COLONNES_EXPORT)
    db = Session()
    try:
        if table == "plats":
            for p in db.query(PlatPartage).filter(PlatPartage.valide == True).order_by(PlatPartage.nom).all():
                # Pas de masse connue pour un plat photo : portion_g = 0,
                # les valeurs sont celles de la portion analysée.
                w.writerow([p.nom, 0, "", p.calories, p.proteines_g, p.glucides_g, p.lipides_g,
                            _vide_si_none(p.sucres_g), _vide_si_none(p.ag_satures_g),
                            _vide_si_none(p.fibres_g), p.score])
        else:
            for a in db.query(AlimentGenerique).order_by(AlimentGenerique.nom).all():
                # Stocké pour 100 g ; exporté pour la portion, comme à l'import.
                portion = a.portion_g if (a.portion_g or 0) > 0 else 100
                f = portion / 100.0
                def r(v):
                    return "" if v is None else round(v * f)
                w.writerow([a.nom, portion, a.portion_libelle or "", r(a.calories), r(a.proteines_g),
                            r(a.glucides_g), r(a.lipides_g), r(a.sucres_g), r(a.ag_satures_g),
                            r(a.fibres_g), ""])
    finally:
        db.close()
    return _PlainTextResponse(tampon.getvalue(), media_type="text/csv; charset=utf-8")


class PlatImport(BaseModel):
    nom: str
    calories: int
    proteines_g: int = 0
    glucides_g: int = 0
    lipides_g: int = 0
    sucres_g: int | None = None
    ag_satures_g: int | None = None
    fibres_g: int | None = None
    score: int | None = None


class ImportPlatsRequest(BaseModel):
    plats: list[PlatImport]


@app.post("/admin/importer-plats")
async def importer_plats(req: ImportPlatsRequest,
                         x_admin_secret: str = Header(default="")):
    """Réécrit des plats partagés, identifiés par leur nom EXACT. Un nom
    inconnu est ignoré (et compté) : cette route corrige, elle ne crée
    pas — un plat photo sans analyse n'aurait ni verdict ni conseils."""
    attendu = os.environ.get("ADMIN_SECRET", "")
    if not attendu or x_admin_secret != attendu:
        raise HTTPException(status_code=403, detail="Accès refusé")
    if not engine:
        raise HTTPException(status_code=503, detail="Base indisponible")

    db = Session()
    corriges, inconnus = 0, []
    try:
        for p in req.plats:
            plat = db.query(PlatPartage).filter(PlatPartage.nom == p.nom.strip()).first()
            if not plat:
                inconnus.append(p.nom)
                continue
            plat.calories = p.calories
            plat.proteines_g = p.proteines_g
            plat.glucides_g = p.glucides_g
            plat.lipides_g = p.lipides_g
            if p.sucres_g is not None: plat.sucres_g = p.sucres_g
            if p.ag_satures_g is not None: plat.ag_satures_g = p.ag_satures_g
            if p.fibres_g is not None: plat.fibres_g = p.fibres_g
            if p.score is not None: plat.score = max(0, min(100, p.score))
            corriges += 1
        db.commit()
    except Exception as e:
        db.rollback()
        print(f"[importer-plats] ERREUR : {type(e).__name__}: {e}")
        raise HTTPException(status_code=500, detail=f"Import échoué : {type(e).__name__}")
    finally:
        db.close()
    print(f"[importer-plats] {corriges} corrigé(s), {len(inconnus)} inconnu(s)")
    return {"corriges": corriges, "inconnus": inconnus[:50]}


@app.get("/health")
def health():
    return {"status": "healthy", "service": "nutriscan", "version": "1.0.0"}


# ---------------------------------------------------------------------
# Pages publiques : politique de confidentialité et assistance, en
# français et en anglais. URL demandées par App Store Connect.
#   /privacy   /privacy/en   (alias : /confidentialite)
#   /support   /support/en   (alias : /assistance)
# L'adresse de contact vient de l'environnement (CONTACT_EMAIL), avec
# l'adresse historique par défaut.
# ---------------------------------------------------------------------

CONTACT_EMAIL = os.environ.get("CONTACT_EMAIL", "haegel.s@hotmail.fr")
DATE_POLITIQUE = {"fr": "12 décembre 2026", "en": "12 December 2026"}

_STYLE_PAGE = """
  body{font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif;
       max-width:720px;margin:0 auto;padding:32px 20px;line-height:1.65;color:#1c1c1e}
  h1{font-size:1.7rem;margin-bottom:.1em}
  .sous{color:#6b7280;margin-top:0}
  h2{font-size:1.15rem;margin-top:2em;color:#166534}
  .q{font-weight:600;margin-bottom:.2em;margin-top:1.2em}
  .contact{background:#f0fdf4;border:1px solid #bbf7d0;border-radius:10px;
           padding:18px 20px;margin:2em 0}
  .langue{float:right;font-size:.9rem}
  ul{padding-left:1.2em} li{margin-bottom:.4em}
  code{background:#f3f4f6;padding:2px 5px;border-radius:4px;font-size:.9em}
  a{color:#166534}
  footer{margin-top:3em;padding-top:1em;border-top:1px solid #e5e7eb;
         color:#6b7280;font-size:.9rem}
"""


def _enveloppe(lang: str, titre: str, corps: str, autre_langue_url: str) -> str:
    autre = "English" if lang == "fr" else "Français"
    pied = ("Couleur Nutrition — application indépendante" if lang == "fr"
            else "Couleur Nutrition — an independent app")
    return f"""<!DOCTYPE html>
<html lang="{lang}">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{titre}</title>
<style>{_STYLE_PAGE}</style>
</head>
<body>
<a class="langue" href="{autre_langue_url}">{autre}</a>
{corps}
<footer>{pied}</footer>
</body>
</html>"""


def _page_privacy(lang: str) -> str:
    mail = CONTACT_EMAIL
    if lang == "fr":
        corps = f"""
<h1>Politique de confidentialité</h1>
<p class="sous">Couleur Nutrition (anciennement NutriScan) — dernière mise à jour : {DATE_POLITIQUE['fr']}</p>

<p>Couleur Nutrition estime la valeur nutritionnelle de vos repas, adapte vos
objectifs à vos séances de sport et vous aide à tenir un engagement. Cette
page décrit les données traitées et leur destination. En résumé : vos
données personnelles restent sur votre iPhone ; seuls les éléments
nécessaires à une analyse sont envoyés, sans identifiant personnel, et ne
sont pas conservés.</p>

<h2>Données conservées sur votre appareil</h2>
<p>Les informations suivantes sont stockées localement sur votre iPhone et
ne sont transmises à aucun serveur :</p>
<ul>
  <li>Les profils familiaux : prénom, âge, poids, taille, sexe, objectif, photo</li>
  <li>L'historique des repas, les portions attribuées à chaque profil, les pesées</li>
  <li>L'engagement : objectif, poids visé, phrase, échéances sportives</li>
  <li>Les séances d'entraînement importées du calendrier ou d'un plan</li>
  <li>L'inventaire du réfrigérateur, les listes de courses et les menus de cantine</li>
  <li>Votre base de plats personnelle et vos produits saisis</li>
</ul>
<p>La suppression de l'application efface définitivement ces données.
Aucune sauvegarde n'en est conservée de notre côté. Si vous avez activé
iCloud pour l'app, Apple en assure la sauvegarde selon ses propres
conditions.</p>

<h2>Données transmises lors d'une analyse</h2>
<p>Quand vous analysez un repas, sont envoyés à notre serveur puis à
l'API Claude d'Anthropic, qui produit l'analyse :</p>
<ul>
  <li>La photo du repas</li>
  <li>L'âge, le poids, le sexe et l'objectif nutritionnel du profil actif</li>
  <li>Le poids estimé du plat et, le cas échéant, le nom que vous avez saisi</li>
  <li>La langue de l'application</li>
  <li>Un identifiant anonyme, tiré au hasard à l'installation, qui sert à
      limiter le nombre d'analyses quotidiennes — il ne permet pas de vous
      identifier</li>
</ul>
<p>La photo n'est pas conservée. Les mêmes principes s'appliquent aux
autres fonctions qui font appel à l'IA : l'estimation d'un aliment inconnu
(son nom est envoyé), la lecture d'une étiquette nutritionnelle ou d'un
ticket de caisse (l'image ou le PDF est envoyé, puis supprimé), la lecture
d'un plan d'entraînement (le texte ou les pages du plan sont envoyés, puis
supprimés) et les suggestions de repas (la liste des aliments de votre
frigo, l'objectif du profil et les apports du jour sont envoyés, sans nom
ni identifiant). Anthropic traite ces données pour produire la réponse ;
consultez sa politique sur <code>anthropic.com/privacy</code>.</p>

<h2>Codes-barres</h2>
<p>Quand vous scannez un code-barres, celui-ci est envoyé au service
Open Food Facts pour identifier le produit. Aucune donnée de profil ne
l'accompagne.</p>

<h2>Base de plats partagée</h2>
<p>Les résultats d'analyse (nom du plat, calories, macronutriments, score)
sont enregistrés dans une base commune à tous les utilisateurs, afin
d'éviter de réanalyser un plat déjà connu. Cette base ne contient
<strong>ni photo, ni donnée de profil, ni identifiant</strong> — uniquement
des informations nutritionnelles sur des plats. Si vous corrigez les
valeurs d'un plat, la correction (nom du plat, valeurs corrigées,
identifiant anonyme) est transmise à l'administrateur pour validation.</p>

<h2>App Santé (HealthKit)</h2>
<p>Avec votre autorisation explicite, l'app lit deux données de l'app
Santé d'Apple : <strong>les calories dépensées lors de vos activités</strong>,
affichées face à vos apports, et <strong>votre poids</strong>, pour alimenter
l'historique des pesées et la prévision de poids.</p>
<ul>
  <li>Ces données ne sont <strong>transmises à personne</strong> : ni à notre
      serveur, ni à Anthropic, ni à aucun tiers</li>
  <li>L'app <strong>n'écrit rien</strong> dans Santé</li>
  <li>Vous pouvez retirer cette autorisation à tout moment :
      Réglages → Confidentialité et sécurité → Santé</li>
</ul>
<p>Refuser cet accès n'empêche aucune autre fonction de l'application.</p>

<h2>Calendrier</h2>
<p>Avec votre autorisation, l'app lit les événements des calendriers que
vous choisissez, pour y repérer vos séances d'entraînement et les importer.
Si vous importez un plan d'entraînement, elle peut écrire les séances dans
un calendrier dédié, « Couleur — Entraînements », et les y supprimer à
votre demande. Les événements lus restent sur votre appareil et ne sont
transmis à aucun serveur. L'autorisation se retire dans Réglages →
Confidentialité et sécurité → Calendriers.</p>

<h2>Classement</h2>
<p>Lorsque la fonction de classement est activée et que vous choisissez
d'y participer, seuls un pseudonyme et un total de points sont publiés.
Aucune donnée de repas, de poids ou de profil ne l'accompagne.</p>

<h2>Sources de données nutritionnelles</h2>
<ul>
  <li><strong>Table Ciqual</strong> de l'Anses — composition nutritionnelle
      des aliments génériques, embarquée dans l'application</li>
  <li><strong>Open Food Facts</strong> — produits emballés, sous licence
      <em>Open Database License</em> (ODbL). Conformément à cette licence,
      la base dérivée utilisée par l'application est disponible sous ODbL
      sur simple demande à l'adresse de contact ci-dessous.</li>
</ul>

<h2>Ce que nous ne faisons pas</h2>
<ul>
  <li>Aucune publicité, aucun traceur publicitaire</li>
  <li>Aucune revente ni partage commercial de données, y compris celles
      issues de l'app Santé ou du Calendrier</li>
  <li>Aucun compte utilisateur, aucun mot de passe collecté</li>
  <li>Aucune géolocalisation</li>
</ul>

<h2>Conservation</h2>
<p>Les données de profil et l'historique demeurent sur votre appareil aussi
longtemps que l'application y est installée. Les informations
nutritionnelles de la base partagée sont conservées sans limite de durée,
n'étant rattachées à aucune personne.</p>

<h2>Vos droits</h2>
<p>Conformément au Règlement général sur la protection des données (RGPD),
vous disposez d'un droit d'accès, de rectification, d'effacement et
d'opposition. Les données locales s'effacent depuis l'application ou en la
désinstallant. Pour toute autre demande, écrivez-nous.</p>

<h2>Enfants</h2>
<p>L'application permet de créer des profils pour des enfants, gérés par un
adulte. Les données de ces profils restent sur l'appareil et ne sont
transmises que dans le cadre décrit plus haut.</p>

<h2>Modifications</h2>
<p>Cette politique peut évoluer. La date en tête de page indique la
dernière révision.</p>

<h2>Contact</h2>
<p>Pour toute question relative à vos données : <a href="mailto:{mail}">{mail}</a></p>
"""
        return _enveloppe("fr", "Couleur Nutrition — Politique de confidentialité", corps, "/privacy/en")

    corps = f"""
<h1>Privacy Policy</h1>
<p class="sous">Couleur Nutrition (formerly NutriScan) — last updated: {DATE_POLITIQUE['en']}</p>

<p>Couleur Nutrition estimates the nutritional value of your meals, adapts
your targets to your training sessions and helps you keep a commitment.
This page describes which data is processed and where it goes. In short:
your personal data stays on your iPhone; only what an analysis needs is
sent, without any personal identifier, and it is not kept.</p>

<h2>Data kept on your device</h2>
<p>The following information is stored locally on your iPhone and is never
sent to any server:</p>
<ul>
  <li>Family profiles: first name, age, weight, height, sex, goal, photo</li>
  <li>Meal history, portions assigned to each profile, weigh-ins</li>
  <li>Your commitment: goal, target weight, sentence, race dates</li>
  <li>Training sessions imported from your calendar or a plan</li>
  <li>Fridge inventory, shopping lists and school-canteen menus</li>
  <li>Your personal dishes and the products you entered</li>
</ul>
<p>Deleting the app permanently erases this data. We keep no backup. If
you enabled iCloud for the app, Apple backs it up under its own terms.</p>

<h2>Data sent during an analysis</h2>
<p>When you analyse a meal, the following is sent to our server and then
to Anthropic's Claude API, which produces the analysis:</p>
<ul>
  <li>The photo of the meal</li>
  <li>The age, weight, sex and nutritional goal of the active profile</li>
  <li>The estimated weight of the dish and, if you typed one, its name</li>
  <li>The app language</li>
  <li>An anonymous identifier, drawn at random when the app is installed,
      used to cap the number of daily analyses — it cannot identify you</li>
</ul>
<p>The photo is not kept. The same principles apply to the other
AI-assisted features: estimating an unknown food (its name is sent),
reading a nutrition label or a receipt (the image or PDF is sent, then
deleted), reading a training plan (the plan's text or pages are sent, then
deleted) and meal suggestions (the list of foods in your fridge, the
profile's goal and the day's intake are sent, with no name or identifier).
Anthropic processes this data to produce the answer; see its policy at
<code>anthropic.com/privacy</code>.</p>

<h2>Barcodes</h2>
<p>When you scan a barcode, it is sent to the Open Food Facts service to
identify the product. No profile data goes with it.</p>

<h2>Shared dish database</h2>
<p>Analysis results (dish name, calories, macronutrients, score) are stored
in a database shared by all users, so that a known dish is not analysed
again. It contains <strong>no photo, no profile data and no
identifier</strong> — only nutritional information about dishes. If you
correct a dish's values, the correction (dish name, corrected values,
anonymous identifier) is sent to the administrator for review.</p>

<h2>Health app (HealthKit)</h2>
<p>With your explicit permission, the app reads two items from Apple's
Health app: <strong>the calories burned during your activities</strong>,
shown against your intake, and <strong>your body weight</strong>, to feed
your weigh-in history and the weight forecast.</p>
<ul>
  <li>This data is <strong>sent to no one</strong>: not to our server, not to
      Anthropic, not to any third party</li>
  <li>The app <strong>writes nothing</strong> to Health</li>
  <li>You can revoke this permission at any time:
      Settings → Privacy &amp; Security → Health</li>
</ul>
<p>Declining this access does not prevent any other feature from working.</p>

<h2>Calendar</h2>
<p>With your permission, the app reads the events of the calendars you
choose, to find your training sessions and import them. If you import a
training plan, it can write the sessions to a dedicated calendar,
"Couleur — Entraînements", and delete them there on request. The events
read stay on your device and are not sent to any server. The permission
can be revoked in Settings → Privacy &amp; Security → Calendars.</p>

<h2>Leaderboard</h2>
<p>When the leaderboard feature is enabled and you choose to take part,
only a nickname and a points total are published. No meal, weight or
profile data goes with them.</p>

<h2>Nutritional data sources</h2>
<ul>
  <li><strong>The Ciqual table</strong> from Anses (French food safety agency)
      — nutritional composition of generic foods, bundled in the app</li>
  <li><strong>Open Food Facts</strong> — packaged products, under the
      <em>Open Database License</em> (ODbL). As the licence requires, the
      derived database used by the app is available under ODbL on request
      at the contact address below.</li>
</ul>

<h2>What we do not do</h2>
<ul>
  <li>No advertising, no ad trackers</li>
  <li>No sale or commercial sharing of data, including Health or Calendar data</li>
  <li>No user account, no password collected</li>
  <li>No geolocation</li>
</ul>

<h2>Retention</h2>
<p>Profile data and history stay on your device for as long as the app is
installed. Nutritional information in the shared database is kept
indefinitely, as it is tied to no person.</p>

<h2>Your rights</h2>
<p>Under the General Data Protection Regulation (GDPR), you have the right
to access, rectify, erase and object. Local data is erased from the app or
by uninstalling it. For any other request, write to us.</p>

<h2>Children</h2>
<p>The app lets an adult create and manage profiles for children. These
profiles' data stays on the device and is only sent as described above.</p>

<h2>Changes</h2>
<p>This policy may change. The date at the top of the page shows the last
revision.</p>

<h2>Contact</h2>
<p>For any question about your data: <a href="mailto:{mail}">{mail}</a></p>
"""
    return _enveloppe("en", "Couleur Nutrition — Privacy Policy", corps, "/privacy")


def _page_support(lang: str) -> str:
    mail = CONTACT_EMAIL
    if lang == "fr":
        corps = f"""
<h1>Assistance</h1>
<p class="sous">Couleur Nutrition — aide et contact</p>

<div class="contact">
  <strong>Une question, un problème, une idée ?</strong><br>
  Écrivez à <a href="mailto:{mail}">{mail}</a><br>
  <span style="color:#6b7280;font-size:.9rem">Réponse sous quelques jours. Précisez votre modèle d'iPhone et la version d'iOS.</span>
</div>

<h2>Questions fréquentes</h2>

<p class="q">Comment analyser un repas ?</p>
<p>Dans l'onglet Analyser, appuyez sur le « + » du repas concerné, puis
Photo. Prenez une photo ou choisissez-en une dans la galerie, ajustez le
poids estimé du plat et lancez l'analyse. Chaque ingrédient reconnu
devient une ligne du repas en cours, dont vous réglez la quantité avant de
valider.</p>

<p class="q">Les calories de l'analyse et celles du repas diffèrent</p>
<p>L'analyse donne d'abord une estimation globale ; le repas en cours
recalcule ensuite chaque ingrédient avec la table Ciqual, à la quantité
affichée. C'est ce dernier total qui est enregistré. Si un ingrédient
vous semble sous-estimé (un pavé de saumon à 65 g, par exemple), montez
sa quantité : le total suit.</p>

<p class="q">D'où viennent les valeurs nutritionnelles ?</p>
<p>De la table Ciqual de l'Anses pour les aliments génériques et
d'Open Food Facts pour les produits emballés. Une baguette orange à côté
d'un aliment signale une valeur estimée plutôt que mesurée.</p>

<p class="q">Comment importer mes séances de sport ?</p>
<p>Dans Calendrier, l'icône du coureur ouvre l'import : choisissez les
calendriers à lire, puis cochez les séances de la semaine. Le type de
séance (légère, intense, sortie longue, course) et la durée se corrigent
d'un appui. Un plan d'entraînement (PDF, photos ou texte) s'importe par
le même menu et peut être écrit dans un calendrier Apple dédié.</p>

<p class="q">Pourquoi mes objectifs changent-ils certains jours ?</p>
<p>Un jour de séance, les glucides et les protéines sont ajustés au type
de séance, sans changer le total de calories ; la mention « Objectifs
adaptés » l'indique. Le jour d'une course et, pour un semi ou un marathon,
les jours de recharge qui le précèdent, le total remonte au maintien. Ce
suivi se désactive dans les réglages.</p>

<p class="q">Les calories d'exercice me semblent fausses</p>
<p>Elles viennent de l'app Santé d'Apple (calories actives de la journée,
toutes activités confondues). Si vous ne souhaitez pas les déduire,
désactivez « Exercice dans le budget » dans Ma Famille.</p>

<p class="q">Comment partager un plat entre plusieurs personnes ?</p>
<p>Dans le calendrier, appuyez sur un repas et indiquez la quantité
consommée par chaque membre. Les calories sont réparties
proportionnellement et apparaissent dans le calendrier de chacun.</p>

<p class="q">Comment ajouter un membre de la famille ?</p>
<p>Appuyez sur le nom en haut de l'onglet Analyser : vous pouvez y créer,
modifier ou supprimer des profils.</p>

<p class="q">Comment scanner un ticket de caisse ou une étiquette ?</p>
<p>Dans Frigo, choisissez l'import d'un ticket (photo ou PDF) : les
produits alimentaires rejoignent l'inventaire. Pour un produit à
code-barres sans valeurs, « Compléter l'étiquette » permet de la
photographier.</p>

<p class="q">L'analyse échoue ou renvoie une erreur</p>
<p>L'analyse nécessite Internet. Le nombre d'analyses est limité chaque
jour ; le compteur restant s'affiche sous la photo. Si le problème
persiste, envoyez-nous l'heure et le message affiché.</p>

<p class="q">Puis-je supprimer mes données ?</p>
<p>La corbeille du calendrier efface l'historique d'un jour ; désinstaller
l'application supprime définitivement toutes les données locales. Rien
n'est conservé sur nos serveurs qui permette de vous identifier.</p>

<h2>Signaler une erreur nutritionnelle</h2>
<p>Si les valeurs d'un plat vous semblent inexactes, utilisez « Corriger ce
plat » sous le résultat. Les corrections sont examinées avant d'être
appliquées pour tous.</p>

<h2>Confidentialité</h2>
<p>Consultez la <a href="/privacy">politique de confidentialité</a>.</p>
"""
        return _enveloppe("fr", "Couleur Nutrition — Assistance", corps, "/support/en")

    corps = f"""
<h1>Support</h1>
<p class="sous">Couleur Nutrition — help and contact</p>

<div class="contact">
  <strong>A question, a problem, an idea?</strong><br>
  Write to <a href="mailto:{mail}">{mail}</a><br>
  <span style="color:#6b7280;font-size:.9rem">We reply within a few days. Please mention your iPhone model and iOS version.</span>
</div>

<h2>Frequently asked questions</h2>

<p class="q">How do I analyse a meal?</p>
<p>In the Analyse tab, tap the "+" of the meal, then Photo. Take a photo
or pick one from your library, adjust the estimated weight of the dish
and run the analysis. Every recognised ingredient becomes a line of the
current meal; set its quantity, then confirm.</p>

<p class="q">The analysis calories differ from the meal's</p>
<p>The analysis first gives an overall estimate; the current meal then
recomputes each ingredient from the Ciqual table at the quantity shown.
That last total is what gets saved. If an ingredient looks underestimated
(a 65 g salmon fillet, say), raise its quantity: the total follows.</p>

<p class="q">Where do the nutritional values come from?</p>
<p>From the Anses Ciqual table for generic foods and from Open Food Facts
for packaged products. An orange wand next to a food marks an estimated
rather than measured value.</p>

<p class="q">How do I import my training sessions?</p>
<p>In Calendar, the runner icon opens the import: choose the calendars to
read, then tick the week's sessions. The session type (easy, hard, long
run, race) and duration can be corrected with a tap. A training plan
(PDF, photos or text) is imported from the same menu and can be written
to a dedicated Apple calendar.</p>

<p class="q">Why do my targets change on some days?</p>
<p>On a training day, carbs and protein are adjusted to the session type
without changing the calorie total; the "Adapted targets" line says so.
On race day and, for a half or a marathon, the loading days before it,
the total rises to maintenance. This can be switched off in settings.</p>

<p class="q">The exercise calories look wrong</p>
<p>They come from Apple's Health app (the day's active calories, all
activities included). If you would rather not deduct them, turn off
"Exercise in budget" in My Family.</p>

<p class="q">How do I share a dish between several people?</p>
<p>In the calendar, tap a meal and enter the amount each member ate.
Calories are split proportionally and appear in everyone's calendar.</p>

<p class="q">How do I add a family member?</p>
<p>Tap the name at the top of the Analyse tab to create, edit or delete
profiles.</p>

<p class="q">How do I scan a receipt or a label?</p>
<p>In Fridge, choose the receipt import (photo or PDF): food products join
the inventory. For a barcode product without values, "Complete the label"
lets you photograph it.</p>

<p class="q">The analysis fails or shows an error</p>
<p>Analysis needs an Internet connection. The number of analyses is capped
each day; the remaining count is shown under the photo. If the problem
persists, send us the time and the message displayed.</p>

<p class="q">Can I delete my data?</p>
<p>The calendar's bin erases a day's history; uninstalling the app
permanently deletes all local data. Nothing that could identify you is
kept on our servers.</p>

<h2>Reporting a nutritional error</h2>
<p>If a dish's values look wrong, use "Correct this dish" under the result.
Corrections are reviewed before being applied for everyone.</p>

<h2>Privacy</h2>
<p>See the <a href="/privacy/en">privacy policy</a>.</p>
"""
    return _enveloppe("en", "Couleur Nutrition — Support", corps, "/support")


@app.get("/privacy", response_class=HTMLResponse)
@app.get("/confidentialite", response_class=HTMLResponse)
def privacy(lang: str = "fr"):
    """Politique de confidentialité — URL requise par App Store Connect."""
    return HTMLResponse(_page_privacy("en" if lang == "en" else "fr"))


@app.get("/privacy/en", response_class=HTMLResponse)
def privacy_en():
    return HTMLResponse(_page_privacy("en"))


@app.get("/support", response_class=HTMLResponse)
@app.get("/assistance", response_class=HTMLResponse)
def support(lang: str = "fr"):
    """Page d'assistance — URL requise par App Store Connect."""
    return HTMLResponse(_page_support("en" if lang == "en" else "fr"))


@app.get("/support/en", response_class=HTMLResponse)
def support_en():
    return HTMLResponse(_page_support("en"))


def coherence_macros_ingredients(result: dict) -> dict:
    """Les macros du plat = la somme de celles de ses ingrédients.

    Claude estime le plat d'un côté et ses ingrédients de l'autre, et les
    deux ne tombent jamais exactement juste (330 kcal pour le plat, 300
    pour la somme des lignes). L'app recalcule de toute façon chaque
    ligne avec Ciqual ; mais le plat « scellé » (sans ingrédient résolu),
    la base partagée et le repli hors ligne, eux, utilisent « macros ».
    On aligne donc « macros » sur la somme des ingrédients, et on garde
    l'estimation globale de Claude dans « macros_estimation » pour que
    l'app puisse signaler un écart suspect (ingrédient oublié)."""
    ingr = result.get("ingredients") or []
    if not ingr:
        return result
    cles = ("calories", "proteines_g", "glucides_g", "lipides_g",
            "sucres_g", "ag_satures_g", "fibres_g")
    macros = dict(result.get("macros") or {})
    result["macros_estimation"] = {k: macros.get(k) for k in cles}
    for k in cles:
        valeurs = [i.get(k) for i in ingr]
        if any(v is None for v in valeurs):
            continue                      # une ligne sans valeur : on garde l'estimation
        somme = sum(float(v) for v in valeurs)
        macros[k] = int(round(somme)) if k == "calories" else round(somme, 1)
    avant = (result.get("macros") or {}).get("calories")
    if avant and macros.get("calories"):
        ecart = abs(macros["calories"] - avant) / avant
        if ecart > 0.2:
            print(f"[analyze] ⚠️ plat estimé {avant} kcal, somme des ingrédients {macros['calories']} kcal ({ecart:.0%})")
    result["macros"] = macros
    return result


@app.post("/analyze")
async def analyze(req: AnalyzeRequest):
    try:
        quota = verifier_quota(req.user_id)
        if not quota["autorise"]:
            raise HTTPException(status_code=429, detail={"message": "Quota journalier atteint", "restants": 0, "maximum": quota["maximum"]})
        client = anthropic.Anthropic(api_key=os.environ.get("ANTHROPIC_API_KEY"))
        indication_plat = ""
        if req.nom_plat:
            indication_plat = f"\nL'application a identifié ce plat comme étant : {req.nom_plat}. Utilise ce nom si tu es d'accord, sinon corrige-le.\n"
        langue = _langue(req.langue)
        consigne = consigne_langue(langue,
            "« nom », « description », « verdict », « commentaire », « conseils » et le "
            "« nom » de chaque entrée de « nutrients ». EXCEPTION : le « nom » de chaque "
            "entrée de « ingredients » reste en FRANÇAIS, à la façon de Ciqual (voir plus bas) ; "
            "ajoute à chaque ingrédient un champ « libelle » : le même ingrédient, "
            f"nommé simplement en {LANGUES[langue]}, pour l'affichage (ex. « Banana »).")
        prompt = f"""Tu es un expert en nutrition. Analyse la photo de ce repas et réponds UNIQUEMENT en JSON valide (sans backticks, sans markdown).
Profil : {req.gender}, {req.age} ans, {req.weight} kg, objectif: {req.goal}.
Poids total du plat servi sur la photo : {req.poids_plat} grammes.
{indication_plat}{consigne}
Retourne exactement ce format JSON :
{{"nom": "Nom du plat identifié", "description": "Description courte (1-2 phrases)", "score": 72, "verdict": "Titre du bilan", "commentaire": "Commentaire personnalisé (2-3 phrases)", "macros": {{"calories": 650, "proteines_g": 35, "glucides_g": 70, "lipides_g": 22, "sucres_g": 6, "ag_satures_g": 5, "fibres_g": 7}}, "ingredients": [{{"nom": "Riz blanc cuit", "grammes": 150, "calories": 195, "proteines_g": 4, "glucides_g": 42, "lipides_g": 1, "sucres_g": 0, "ag_satures_g": 0, "fibres_g": 1}}, {{"nom": "Poulet, blanc, cuit", "grammes": 120, "calories": 180, "proteines_g": 36, "glucides_g": 0, "lipides_g": 4, "sucres_g": 0, "ag_satures_g": 1, "fibres_g": 0}}], "nutrients": [{{"nom": "Protéines", "pct": 65, "niveau": "medium"}}, {{"nom": "Glucides", "pct": 85, "niveau": "good"}}, {{"nom": "Lipides", "pct": 45, "niveau": "low"}}, {{"nom": "Fibres", "pct": 30, "niveau": "low"}}, {{"nom": "Vitamines", "pct": 70, "niveau": "medium"}}, {{"nom": "Minéraux", "pct": 55, "niveau": "medium"}}], "conseils": ["Conseil 1", "Conseil 2", "Conseil 3"]}}

RÈGLES POUR « ingredients » :
- Décompose le plat en 2 à 8 ingrédients principaux, du plus lourd au plus léger.
- Nomme chaque ingrédient comme le ferait la table Ciqual de l'Anses :
  en français, générique, sans marque, avec l'état de cuisson quand il
  compte. « Riz blanc cuit », pas « Riz Uncle Ben's ». « Poulet, blanc,
  cuit », pas « escalope ». Ces noms servent à retrouver l'aliment dans
  une base de données : un nom de marque ou familier échouera.
- Les grammages doivent totaliser environ {req.poids_plat} g, mais ce sont
  surtout les PROPORTIONS entre ingrédients qui comptent : l'application
  les remettra à l'échelle du poids réel indiqué par l'utilisateur.
- Donne aussi les macros de chaque ingrédient POUR LE GRAMMAGE indiqué.
  Elles servent de valeur de repli quand l'ingrédient reste introuvable
  dans la base.
- « macros » doit être EXACTEMENT la somme des macros des ingrédients :
  calcule d'abord chaque ingrédient, puis additionne. Si le plat contient
  de l'huile, du beurre, une sauce ou du sucre, ce sont des ingrédients à
  part entière : ne les fonds pas dans les autres, sinon le total ne
  colle pas.

RÈGLES POUR « sucres_g », « ag_satures_g », « fibres_g » (dans « macros » ET
dans chaque ingrédient) :
- sucres_g = sucres totaux (dont ceux des fruits et du lait), en grammes.
- ag_satures_g = acides gras saturés, en grammes.
- fibres_g = fibres alimentaires, en grammes.
- Ce sont des valeurs de la table Ciqual de l'Anses : donne-les pour
  chaque ingrédient, 0 quand l'aliment n'en contient pas (une viande n'a
  pas de sucre). Ne mets null que si tu ne peux vraiment pas estimer.

Les valeurs macros doivent correspondre au poids total de {req.poids_plat}g."""
        response = client.messages.create(thinking=SANS_REFLEXION, model=MODELE_PRINCIPAL, max_tokens=3000, messages=[{"role": "user", "content": [{"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": req.image_base64}}, {"type": "text", "text": prompt}]}])
        enregistrer_appel(req.user_id)
        result = parser_json_claude(response, defaut={}, contexte="analyze")
        if not result:
            raise HTTPException(status_code=502, detail="Réponse IA illisible, réessayez")
        result = normaliser_resultat(result)   # ✅ force les entiers pour Swift

        # Trace de la décomposition : c'est le seul moyen de vérifier que
        # Claude nomme les ingrédients comme la table Ciqual, condition
        # pour que la résolution locale fonctionne côté app.
        ingr = result.get("ingredients") or []
        if ingr:
            total = sum(i["grammes"] for i in ingr)
            print(f"[analyze] {len(ingr)} ingrédient(s), {total} g au total :")
            for i in ingr:
                print(f"[analyze]   {i['grammes']:>4} g  {i['nom']}")
            result = coherence_macros_ingredients(result)
        else:
            print("[analyze] ⚠️ aucun ingrédient dans la réponse")

        # La base des plats partagés est indexée par NOM français : un
        # plat analysé en anglais n'y a pas sa place (il ne serait jamais
        # retrouvé, et polluerait les corrections de l'administrateur).
        if langue == "fr":
            sauvegarder_plat_partage(result)
        result["quota"] = {"restants": MAX_ANALYSES_PAR_JOUR - len(user_analyses[req.user_id]), "maximum": MAX_ANALYSES_PAR_JOUR}
        return result
    except HTTPException:
        raise
    except Exception as e:
        error_detail = traceback.format_exc()
        print(f"ERREUR DÉTAILLÉE: {error_detail}")
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/plat/{nom}")
async def get_plat(nom: str):
    plat = chercher_plat_partage(nom)
    if not plat:
        raise HTTPException(status_code=404, detail="Plat non trouvé")
    return {
        "nom": plat.nom,
        "calories": plat.calories,
        "proteines_g": plat.proteines_g,
        "glucides_g": plat.glucides_g,
        "lipides_g": plat.lipides_g,
        "score": plat.score,
        "verdict": plat.verdict,
        "commentaire": plat.commentaire,
        "nutrients": json.loads(plat.nutrients) if plat.nutrients else [],
        "conseils": json.loads(plat.conseils) if plat.conseils else [],
        "description": "Plat reconnu depuis la base partagée",
        "macros": {"calories": plat.calories, "proteines_g": plat.proteines_g, "glucides_g": plat.glucides_g, "lipides_g": plat.lipides_g,
                   "sucres_g": plat.sucres_g, "ag_satures_g": plat.ag_satures_g, "fibres_g": plat.fibres_g}
    }

@app.post("/correction")
async def soumettre_correction(req: CorrectionRequest):
    if not engine:
        raise HTTPException(status_code=503, detail="Base de données non disponible")
    session = Session()
    try:
        plat = chercher_plat_partage(req.nom_original)
        plat_id = plat.id if plat else None
        correction = CorrectionPending(id=str(uuid.uuid4()), plat_id=plat_id, nom_original=req.nom_original, nom_corrige=req.nom_corrige, calories_corrige=req.calories, proteines_corrige=req.proteines_g, glucides_corrige=req.glucides_g, lipides_corrige=req.lipides_g, sucres_corrige=req.sucres_g, ag_satures_corrige=req.ag_satures_g, fibres_corrige=req.fibres_g, user_id=req.user_id, statut="pending")
        session.add(correction)
        session.commit()
        envoyer_email_correction(correction.id, req.nom_original, req.nom_corrige, req.user_id)
        return {"success": True, "correction_id": correction.id, "message": "Correction soumise avec succès, merci !"}
    except Exception as e:
        session.rollback()
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        session.close()

@app.get("/correction/{user_id}/{nom_original}")
async def get_correction_utilisateur(user_id: str, nom_original: str):
    if not engine:
        return {"correction": None}
    session = Session()
    try:
        correction = session.query(CorrectionPending).filter(CorrectionPending.user_id == user_id, CorrectionPending.nom_original == nom_original, CorrectionPending.statut == "pending").first()
        if not correction:
            return {"correction": None}
        return {"correction": {"nom_corrige": correction.nom_corrige, "calories": correction.calories_corrige, "proteines_g": correction.proteines_corrige, "glucides_g": correction.glucides_corrige, "lipides_g": correction.lipides_corrige}}
    finally:
        session.close()

@app.get("/admin/valider/{correction_id}", response_class=HTMLResponse)
async def valider_correction(correction_id: str):
    if not engine:
        return HTMLResponse("<h1>Base de données non disponible</h1>")
    session = Session()
    try:
        correction = session.query(CorrectionPending).filter(CorrectionPending.id == correction_id).first()
        if not correction:
            return HTMLResponse("<h1>❌ Correction introuvable</h1>")
        if correction.statut != "pending":
            return HTMLResponse(f"<h1>ℹ️ Correction déjà traitée ({correction.statut})</h1>")
        if correction.plat_id:
            plat = session.query(PlatPartage).filter(PlatPartage.id == correction.plat_id).first()
            if plat:
                plat.nom = correction.nom_corrige
                plat.calories = correction.calories_corrige
                plat.proteines_g = correction.proteines_corrige
                plat.glucides_g = correction.glucides_corrige
                plat.lipides_g = correction.lipides_corrige
                if correction.sucres_corrige is not None: plat.sucres_g = correction.sucres_corrige
                if correction.ag_satures_corrige is not None: plat.ag_satures_g = correction.ag_satures_corrige
                if correction.fibres_corrige is not None: plat.fibres_g = correction.fibres_corrige
        else:
            nouveau = PlatPartage(id=str(uuid.uuid4()), nom=correction.nom_corrige, calories=correction.calories_corrige, proteines_g=correction.proteines_corrige, glucides_g=correction.glucides_corrige, lipides_g=correction.lipides_corrige, sucres_g=correction.sucres_corrige, ag_satures_g=correction.ag_satures_corrige, fibres_g=correction.fibres_corrige, score=0, valide=True)
            session.add(nouveau)
        correction.statut = "validee"
        session.commit()
        return HTMLResponse(f"""<html><body style="font-family:sans-serif;padding:40px;text-align:center"><h1>✅ Correction validée !</h1><p>Le plat <strong>{correction.nom_corrige}</strong> a été mis à jour dans la base partagée.</p><p style="color:gray">Tous les utilisateurs bénéficieront de cette correction.</p></body></html>""")
    except Exception as e:
        session.rollback()
        return HTMLResponse(f"<h1>❌ Erreur : {str(e)}</h1>")
    finally:
        session.close()

@app.get("/admin/rejeter/{correction_id}", response_class=HTMLResponse)
async def rejeter_correction(correction_id: str):
    if not engine:
        return HTMLResponse("<h1>Base de données non disponible</h1>")
    session = Session()
    try:
        correction = session.query(CorrectionPending).filter(CorrectionPending.id == correction_id).first()
        if not correction:
            return HTMLResponse("<h1>❌ Correction introuvable</h1>")
        correction.statut = "rejetee"
        session.commit()
        return HTMLResponse(f"""<html><body style="font-family:sans-serif;padding:40px;text-align:center"><h1>❌ Correction rejetée</h1><p>La correction pour <strong>{correction.nom_original}</strong> a été rejetée.</p></body></html>""")
    finally:
        session.close()

@app.post("/suggestions")
async def suggestions(req: SuggestionsRequest):
    try:
        client = anthropic.Anthropic(api_key=os.environ.get("ANTHROPIC_API_KEY"))
        response = client.messages.create(thinking=SANS_REFLEXION, model="claude-haiku-4-5-20251001", max_tokens=2000, messages=[{"role": "user", "content": req.prompt}])
        return {"result": texte_reponse(response)}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/next-meal")
async def next_meal(req: NextMealRequest):
    try:
        client = anthropic.Anthropic(api_key=os.environ.get("ANTHROPIC_API_KEY"))
        nutrients_str = ", ".join([f"{n['nom']} à {n['pct']}%" for n in req.nutrients])
        frigo_str = ", ".join(req.aliments_frigo) if req.aliments_frigo else "aucune donnée disponible"
        prompt = f"""Tu es un expert en nutrition. L'utilisateur vient de manger : {req.nom_repas} (score: {req.score}/100).
Apports : {nutrients_str}.
Aliments disponibles : {frigo_str}.
Suggère UN SEUL repas idéal. Réponds UNIQUEMENT en JSON :
{{"nom": "Nom du repas", "description": "Description (1-2 phrases)", "raison": "Pourquoi ce repas complète le précédent", "ingredients": ["ingrédient 1", "ingrédient 2", "ingrédient 3"]}}{consigne_langue(req.langue, "tous les textes (nom, description, raison, ingredients)")}"""
        response = client.messages.create(thinking=SANS_REFLEXION, model="claude-haiku-4-5-20251001", max_tokens=1024, messages=[{"role": "user", "content": prompt}])
        return parser_json_claude(response, defaut={}, contexte="next-meal")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/scan-inventory")
async def scan_inventory(req: ScanInventoryRequest):
    try:
        client = anthropic.Anthropic(api_key=os.environ.get("ANTHROPIC_API_KEY"))
        prompt = """Analyse cette photo et identifie tous les aliments visibles.
Réponds UNIQUEMENT en JSON :
{"aliments": [{ "nom": "Nom", "quantite": "500g", "categorie": "Légumes" }]}
Catégories : "Légumes", "Fruits", "Viandes/Poissons", "Produits laitiers", "Féculents", "Épicerie", "Boissons", "Autre".""" + consigne_langue(
            req.langue, "le « nom » de chaque aliment. Les valeurs de « categorie » restent "
                        "EXACTEMENT celles de la liste ci-dessus, en français : ce sont des codes.")
        response = client.messages.create(thinking=SANS_REFLEXION, model="claude-haiku-4-5-20251001", max_tokens=2000, messages=[{"role": "user", "content": [{"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": req.image_base64}}, {"type": "text", "text": prompt}]}])
        return parser_json_claude(response, defaut={"aliments": []}, contexte="scan-inventory")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/recipe-from-inventory")
async def recipe_from_inventory(req: RecipeRequest):
    try:
        client = anthropic.Anthropic(api_key=os.environ.get("ANTHROPIC_API_KEY"))
        aliments_str = ", ".join(req.aliments)
        consigne = f"\nUtilise obligatoirement : {req.aliment_principal}.\n" if req.aliment_principal else ""
        prompt = f"""Chef cuisinier spécialisé recettes simples. Aliments disponibles : {aliments_str}
{consigne}
Propose 3 recettes SIMPLES en JSON :
{{"recettes": [{{"nom": "Nom", "description": "Description", "temps_minutes": 20, "ingredients_utilises": ["ing1"], "ingredients_manquants": ["ing2"], "quantites": [{{"nom": "ing1", "grammes": 150}}]}}]}}

Pour "quantites" : le grammage de CHAQUE ingrédient utilisé, pour la recette entière (pas par personne). Un ingrédient en pièces — un œuf, une pomme — se note en grammes quand même (un œuf : 55 g, une pomme : 150 g).
Règles : max 5 ingrédients, au moins 1 légume/fruit, moins de 20 minutes.{consigne_langue(req.langue, "le nom, la description et les ingrédients manquants. Dans « ingredients_utilises » et « quantites », reprends les aliments EXACTEMENT comme ils sont écrits dans la liste des aliments disponibles, sans les traduire : l'app les rapproche du contenu du frigo.")}"""
        response = await claude_sans_bloquer(
            model="claude-haiku-4-5-20251001", max_tokens=2048, messages=[{"role": "user", "content": prompt}])
        return parser_json_claude(response, defaut={"recettes": []}, contexte="recipe")
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

TYPES_SEANCE = ("repos", "legere", "intense", "longue", "course")


@app.post("/scan-plan")
async def scan_plan(req: ScanPlanRequest):
    """Lit un plan d'entraînement (tableau d'un club, plan d'un coach,
    texte collé) et le rend sous forme de séances datées, prêtes à entrer
    dans le calendrier. Une lecture = un appel Claude, une fois par plan."""
    texte = (req.texte or "").strip()
    images = [i for i in (req.images_base64 or []) if i][:12]
    if len(texte) < 20 and not images:
        raise HTTPException(status_code=400, detail="Plan vide")
    annee = req.annee or datetime.utcnow().year

    prompt = f"""Tu es l'assistant d'un coureur. Voici un plan d'entraînement
(club de course à pied ou entraîneur), tel quel. Transforme-le en une liste
de SÉANCES DATÉES. Réponds UNIQUEMENT en JSON valide (sans backticks) :
{{"seances": [
  {{"date": "{annee}-11-10", "titre": "8 × 1 km en zone 4, récup 2'",
    "detail": "Échauffement 30' + 8 × 1 km Z4 r 2' — route",
    "type": "intense", "duree_min": 75, "distance_km": 14, "d_plus_m": 0}}
]}}

Règles :
- Une entrée par séance RÉELLE. Ignore ce qui n'est pas une séance :
  assemblée générale, conférence, soirée, jour sans contenu, ligne vide.
- "date" au format AAAA-MM-JJ. Si le plan n'écrit que le jour et le mois,
  l'année est {annee} (et l'année suivante quand les mois reviennent à
  janvier après décembre).
- "titre" : court (moins de 60 caractères), la séance en clair, sans le
  mot « échauffement ». "detail" : le contenu complet de la case, terrain
  compris, pour les notes du calendrier.
- "type", un seul parmi : "repos" ; "legere" (endurance fondamentale,
  zone 1-2, footing, récupération, PPG, renforcement, gainage, marche,
  vélo tranquille) ; "intense" (fractionné, intervalles, seuil, tempo,
  VMA, côtes courtes, test, zones 4 à 7) ; "longue" (sortie longue,
  rando-course, séance de côtes ou nature d'au moins 75 minutes) ;
  "course" (compétition, cross, trail, course officielle).
- "duree_min" : durée TOTALE estimée, échauffement et récupérations
  compris (8 × 1 km avec 2' de récupération après 30' d'échauffement
  ≈ 75 min ; « 30 à 40' » → 35 ; « 1 heure à 1 heure 30 » → 75).
- "distance_km" et "d_plus_m" : les colonnes du plan si elles existent
  (nombre), sinon null.
- Quand une case propose deux options (« 10 côtes / ou 1 h 30 de
  côtes »), garde une seule séance : la première option, et cite l'autre
  dans "detail".
{consigne_langue(req.langue, "« titre » et « detail »")}

PLAN :
{texte if texte else "(voir les pages en image)"}"""

    contenu: list = [{"type": "text", "text": prompt}]
    for img in images:
        contenu.append({"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": img}})

    try:
        # 12 semaines × 6 séances ≈ 70 objets : large marge pour que la
        # réponse ne soit jamais tronquée.
        response = await claude_sans_bloquer(
            model=MODELE_PRINCIPAL, max_tokens=16000,
            messages=[{"role": "user", "content": contenu}])
        brut = parser_json_claude(response, defaut={"seances": []}, contexte="scan-plan")
    except Exception as e:
        print(f"[scan-plan] Claude indisponible : {e}")
        raise HTTPException(status_code=502, detail="Lecture du plan indisponible")

    # Claude renvoie parfois le tableau nu, ou sous une autre clé.
    lues = brut.get("seances") if isinstance(brut, dict) else brut
    if not isinstance(lues, list):
        lues = next((v for v in brut.values() if isinstance(v, list)), []) if isinstance(brut, dict) else []

    seances = []
    sans_date, sans_titre = 0, 0
    for s in lues:
        if not isinstance(s, dict):
            continue
        date = _date_iso(s.get("date"), annee)
        if not date:
            sans_date += 1
            continue
        titre = str(s.get("titre") or s.get("nom") or "").strip()
        if not titre:
            sans_titre += 1
            continue
        t = str(s.get("type") or "").strip().lower()
        if t not in TYPES_SEANCE:
            t = "legere"
        seances.append({
            "date": date,
            "titre": titre[:80],
            "detail": str(s.get("detail") or "").strip()[:600],
            "type": t,
            "duree_min": max(10, min(600, _to_int(s.get("duree_min")) or 60)),
            "distance_km": _to_float_ou_none(s.get("distance_km")),
            "d_plus_m": _to_int_ou_none(s.get("d_plus_m")),
        })
    seances.sort(key=lambda s: s["date"])
    print(f"[scan-plan] {len(seances)} séance(s) lue(s), {len(images)} image(s), {len(texte)} caractères"
          + (f", {sans_date} sans date, {sans_titre} sans titre" if sans_date or sans_titre else ""))
    if not seances:
        # Pour comprendre un plan qui ne donne rien : le début de ce que
        # Claude a répondu, et le début du texte reçu.
        try:
            apercu = (texte_reponse(response) or "(aucun bloc texte)")[:400].replace("\n", " ")
        except Exception:
            apercu = "(réponse vide)"
        print(f"[scan-plan] réponse : {apercu}")
        print(f"[scan-plan] texte reçu : {texte[:300].replace(chr(10), ' ')}")
    return {"seances": seances, "total": len(seances)}


def _date_iso(valeur, annee: int) -> str:
    """Une date de séance en AAAA-MM-JJ, tolérante : « 2026-11-10 »,
    « 10/11/2026 », « 10/11 » (année fournie), « 10 novembre 2026 ».
    Chaîne vide si rien n'est reconnu."""
    t = str(valeur or "").strip()
    if not t:
        return ""
    for fmt in ("%Y-%m-%d", "%d/%m/%Y", "%d-%m-%Y", "%Y/%m/%d", "%d.%m.%Y"):
        try:
            return datetime.strptime(t[:10], fmt).strftime("%Y-%m-%d")
        except ValueError:
            pass
    m = re.match(r"^(\d{1,2})[/.-](\d{1,2})$", t)
    if m:
        try:
            return datetime(annee, int(m.group(2)), int(m.group(1))).strftime("%Y-%m-%d")
        except ValueError:
            return ""
    mois = {"janvier": 1, "février": 2, "fevrier": 2, "mars": 3, "avril": 4, "mai": 5, "juin": 6,
            "juillet": 7, "août": 8, "aout": 8, "septembre": 9, "octobre": 10, "novembre": 11,
            "décembre": 12, "decembre": 12}
    m = re.match(r"^(\d{1,2})\s+([a-zéû]+)\s*(\d{4})?$", t.lower())
    if m and m.group(2) in mois:
        try:
            return datetime(int(m.group(3) or annee), mois[m.group(2)], int(m.group(1))).strftime("%Y-%m-%d")
        except ValueError:
            return ""
    return ""


def _to_float_ou_none(v):
    try:
        if v is None or v == "":
            return None
        return float(str(v).replace(",", "."))
    except (TypeError, ValueError):
        return None


@app.post("/scan-menu")
async def scan_menu(req: ScanMenuRequest):
    try:
        client = anthropic.Anthropic(api_key=os.environ.get("ANTHROPIC_API_KEY"))
        prompt = f"""Tu es un expert en lecture de menus de cantine scolaire.
Analyse cette photo de menu de cantine et extrais tous les plats par jour.
La semaine est : {req.semaine}
Réponds UNIQUEMENT en JSON valide (sans backticks, sans markdown) :
{{"semaine": "{req.semaine}", "jours": [{{"jour": "Lundi", "date": "2024-01-15", "plats": [{{"nom": "Carottes râpées", "type_plat": "entree"}}, {{"nom": "Poulet rôti", "type_plat": "plat"}}, {{"nom": "Haricots verts", "type_plat": "accompagnement"}}, {{"nom": "Yaourt", "type_plat": "dessert"}}]}}]}}
Types possibles : "entree", "plat", "accompagnement", "dessert", "laitage", "pain"
Inclus uniquement les jours de semaine (Lundi à Vendredi).
Le champ "jour" est un code : TOUJOURS "Lundi", "Mardi", "Mercredi", "Jeudi" ou
"Vendredi", en français, même si le menu est écrit dans une autre langue.
Les noms de plats sont recopiés tels qu'ils figurent sur le menu."""
        response = client.messages.create(thinking=SANS_REFLEXION, model=MODELE_PRINCIPAL, max_tokens=3000, messages=[{"role": "user", "content": [{"type": "image", "source": {"type": "base64", "media_type": "image/jpeg", "data": req.image_base64}}, {"type": "text", "text": prompt}]}])
        return parser_json_claude(response, defaut={"semaine": req.semaine, "jours": []}, contexte="scan-menu")
    except Exception as e:
        error_detail = traceback.format_exc()
        print(f"ERREUR SCAN MENU: {error_detail}")
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/analyze-plat-cantine")
async def analyze_plat_cantine(req: AnalysePlatCantineRequest):
    try:
        client = anthropic.Anthropic(api_key=os.environ.get("ANTHROPIC_API_KEY"))
        prompt = f"""Tu es un expert en nutrition scolaire.
Estime les valeurs nutritionnelles d'une portion de cantine scolaire pour un enfant.
Plat : {req.nom_plat}
Type : {req.type_plat}
Réponds UNIQUEMENT en JSON valide (sans backticks, sans markdown) :
{{"nom": "{req.nom_plat}", "calories": 250, "proteines_g": 15, "glucides_g": 30, "lipides_g": 8, "score": 72, "verdict": "Bon apport nutritionnel", "conseils": ["Conseil 1", "Conseil 2"]}}
Base-toi sur une portion standard de cantine scolaire (portion enfant).{consigne_langue(req.langue, "« verdict » et « conseils ». Le « nom » reste celui du plat tel que donné.")}"""
        response = client.messages.create(thinking=SANS_REFLEXION, model="claude-haiku-4-5-20251001", max_tokens=1024, messages=[{"role": "user", "content": prompt}])
        return parser_json_claude(response, defaut={}, contexte="plat-cantine")
    except Exception as e:
        error_detail = traceback.format_exc()
        print(f"ERREUR ANALYSE PLAT CANTINE: {error_detail}")
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/scan-receipt")
async def scan_receipt(req: ScanReceiptRequest):
    """Analyse un ticket de caisse via Claude"""
    try:
        client = anthropic.Anthropic(api_key=os.environ.get("ANTHROPIC_API_KEY"))
        prompt = req.prompt if req.prompt else """Analyse ce ticket de caisse et retourne UNIQUEMENT:
[{"nom": "Produit", "quantite": "100g", "categorie": "Legumes"}]"""
        # Le prompt vient de l'app ; la consigne de langue s'y ajoute. Les
        # catégories sont des codes stockés par l'app, elles ne bougent pas.
        prompt += consigne_langue(req.langue,
            "le « nom » de chaque produit (nom lisible du produit, pas le libellé "
            "de caisse). Les valeurs de « categorie » restent EXACTEMENT celles "
            "demandées ci-dessus : ce sont des codes.")

        response = client.messages.create(thinking=SANS_REFLEXION, 
            model=MODELE_PRINCIPAL,
            # Sonnet plutôt que Haiku : les libellés de caisse sont des codes
            # — « 4TR JB S.C. LE TRANCHE FI », « BRK 1L PJ POMME FR CRF BI » —
            # et les décoder demande une vraie connaissance des enseignes.
            # Haiku suffisait pour Lidl, dont les noms sont presque en clair ;
            # il rendait les armes sur Carrefour. Un ticket est scanné une
            # fois par semaine : le surcoût est négligeable.
            max_tokens=4096,
            messages=[{"role": "user", "content": prompt}]
        )
        
        raw = texte_reponse(response)
        print(f"📄 Réponse brute: {len(raw)} chars (stop: {response.stop_reason})")
        if response.stop_reason == "max_tokens":
            print("⚠️ Réponse tronquée par max_tokens — réparation nécessaire")
        
        # Remove markdown
        clean = raw.replace("```json", "").replace("```", "").strip()
        
        # Replace smart quotes and dangerous chars
        clean = clean.replace(""", '"').replace(""", '"')
        clean = clean.replace("'", "'").replace("'", "'")
        clean = clean.replace("&amp;", "and")
        clean = clean.replace("&", "and")
        clean = clean.replace("'", "")
        
        # Extract the array [...] — même si le ] final manque (troncature)
        start = clean.find("[")
        if start == -1:
            print("❌ Aucun tableau trouvé")
            return {"aliments": []}
        
        clean = clean[start:]
        end = clean.rfind("]")
        if end != -1:
            clean = clean[:end + 1]
        print(f"✅ Tableau extrait: {len(clean)} chars")
        
        # Parse as array
        aliments = None
        try:
            aliments = json.loads(clean)
        except Exception as e:
            print(f"⚠️ Parse échoué ({e}) — tentative de réparation…")
            # ✅ RÉPARATION : garder uniquement les objets {...} complets
            objets = re.findall(r'\{[^{}]*\}', clean)
            if objets:
                repare = "[" + ",".join(objets) + "]"
                try:
                    aliments = json.loads(repare)
                    print(f"✅ Réparé : {len(objets)} objets complets récupérés")
                except Exception as e2:
                    print(f"❌ Réparation échouée : {e2}")
        
        if aliments is None:
            return {"aliments": []}
        
        # Ensure it's a list
        if not isinstance(aliments, list):
            aliments = []
        
        result = {
            "aliments": [
                {
                    "nom": str(item.get("nom", "")).strip(),
                    "quantite": str(item.get("quantite", "")).strip(),
                    "categorie": str(item.get("categorie", "")).strip()
                }
                for item in aliments
                if isinstance(item, dict) and item.get("nom")
            ]
        }
        
        print(f"✅ Result: {len(result['aliments'])} items found")
        return result
        
    except Exception as e:
        print(f"❌ ERROR: {e}")
        return {"aliments": []}

@app.get("/quota/{user_id}")
def get_quota(user_id: str):
    return verifier_quota(user_id)

@app.get("/check")
def check():
    key = os.environ.get("ANTHROPIC_API_KEY", "NON TROUVÉE")
    db_ok = engine is not None
    return {"key_found": key != "NON TROUVÉE", "database_connected": db_ok}

@app.get("/test-email")
async def test_email():
    admin = os.environ.get("ADMIN_EMAIL", "NON CONFIGURÉ")
    api_key = os.environ.get("RESEND_API_KEY", "NON CONFIGURÉ")
    if not api_key or api_key == "NON CONFIGURÉ":
        return {"error": "RESEND_API_KEY manquante"}
    if not admin or admin == "NON CONFIGURÉ":
        return {"error": "ADMIN_EMAIL manquant"}
    try:
        resend.api_key = api_key
        response = resend.Emails.send({"from": "onboarding@resend.dev", "to": admin, "subject": "Test NutriScan", "html": "<h1>Test email NutriScan ✅</h1><p>Si vous recevez cet email, la configuration est correcte !</p>"})
        return {"success": True, "response": str(response)}
    except Exception as e:
        return {"error": str(e)}


class ScoreAliment(Base):
    """Score nutritionnel d'un aliment Ciqual, pour 100 g.

    Clé = alim_code de l'Anses : exact et stable, contrairement au
    rapprochement flou sur les mots qui confondrait « Pomme » et
    « Pomme de terre ». Table distincte de plats_partages, qui contient
    des plats composés dont les macros portent sur une portion entière.
    """
    __tablename__ = "scores_aliments"
    source_code = Column(String, primary_key=True)
    nom = Column(String, nullable=False)
    score = Column(Integer, default=0)
    verdict = Column(String, default="")
    commentaire = Column(Text, default="")
    conseils = Column(Text, default="[]")
    # Les mêmes textes en anglais. Le SCORE ne dépend pas de la langue et
    # n'est calculé qu'une fois ; les textes, eux, sont rédigés une fois
    # par langue, à la première demande dans cette langue.
    verdict_en = Column(String, default="")
    commentaire_en = Column(Text, default="")
    conseils_en = Column(Text, default="[]")
    date_creation = Column(DateTime, default=datetime.utcnow)
    nombre_demandes = Column(Integer, default=1)


if engine:
    Base.metadata.create_all(engine)
    try:
        from sqlalchemy import text as _text
        with engine.begin() as conn:
            conn.execute(_text("ALTER TABLE scores_aliments ADD COLUMN IF NOT EXISTS verdict_en VARCHAR DEFAULT ''"))
            conn.execute(_text("ALTER TABLE scores_aliments ADD COLUMN IF NOT EXISTS commentaire_en TEXT DEFAULT ''"))
            conn.execute(_text("ALTER TABLE scores_aliments ADD COLUMN IF NOT EXISTS conseils_en TEXT DEFAULT '[]'"))
    except Exception as e:
        print(f"[scores_aliments] migration impossible : {e}")


def _textes_score(connu: "ScoreAliment", langue: str):
    """(verdict, commentaire, conseils) en cache pour cette langue, ou None
    s'ils n'ont pas encore été rédigés dans cette langue."""
    if langue == "en":
        verdict, commentaire, conseils = connu.verdict_en, connu.commentaire_en, connu.conseils_en
    else:
        verdict, commentaire, conseils = connu.verdict, connu.commentaire, connu.conseils
    if not (verdict or "").strip():
        return None
    try:
        liste = json.loads(conseils) if conseils else []
    except Exception:
        liste = []
    return verdict, commentaire, liste


def _ecrire_textes_score(connu: "ScoreAliment", langue: str, resultat: dict):
    conseils = json.dumps(resultat["conseils"], ensure_ascii=False)
    if langue == "en":
        connu.verdict_en, connu.commentaire_en, connu.conseils_en = resultat["verdict"], resultat["commentaire"], conseils
    else:
        connu.verdict, connu.commentaire, connu.conseils = resultat["verdict"], resultat["commentaire"], conseils


class ScoreAlimentRequest(BaseModel):
    """`source_code` identifie l'aliment pour le cache, tous utilisateurs
    confondus. Son préfixe dit d'où viennent les chiffres :
      <alim_code>      Ciqual (Anses), aliment brut ou générique
      off-<ean>        Open Food Facts, produit du commerce
      ia-<nom>         aliment générique estimé par Claude
      perso-<clé>      produit saisi à la main ou lu sur une étiquette
      cantine-<nom>    plat de cantine corrigé à la main dans l'app
    Les trois valeurs secondaires sont facultatives : absentes, Claude ne
    doit ni les inventer ni pénaliser l'aliment."""
    source_code: str
    nom: str
    calories: int = 0
    proteines_g: int = 0
    glucides_g: int = 0
    lipides_g: int = 0
    fibres_g: int = 0
    sucres_g: int | None = None
    ag_satures_g: int | None = None
    marque: str = ""
    langue: str = "fr"


def _contexte_score(req: "ScoreAlimentRequest") -> tuple[str, str]:
    """(provenance lisible, consigne propre à la source) pour le prompt."""
    code = req.source_code
    if code.startswith("off-"):
        return ("l'étiquette du fabricant (Open Food Facts)",
                "C'est un produit du commerce : tiens compte de son degré de "
                "transformation probable, des sucres et graisses saturées "
                "s'ils sont donnés, et de ce que tu sais de ce type de produit.")
    if code.startswith("ia-"):
        return ("une estimation (plat composé ou marque absente de Ciqual)",
                "Les chiffres sont approximatifs : juge surtout la nature de "
                "l'aliment ou du plat, ses ingrédients habituels et son degré "
                "de transformation.")
    if code.startswith("cantine-"):
        return ("une estimation de portion de cantine scolaire",
                "C'est un plat de restauration collective pour un enfant : juge "
                "la recette habituelle de ce plat en cantine, son degré de "
                "transformation et son équilibre, plus que les chiffres.")
    if code.startswith("perso-"):
        return ("une étiquette lue ou une saisie manuelle de l'utilisateur",
                "Les chiffres viennent d'une étiquette : fie-toi d'abord à eux, "
                "puis au type de produit que le nom indique.")
    return ("la table Ciqual de l'Anses",
            "Appuie-toi sur ta connaissance de cet aliment pour les vitamines, "
            "minéraux et le degré de transformation.")


@app.post("/score-aliment")
async def score_aliment(req: ScoreAlimentRequest, force: bool = False):
    """Note un aliment sur 100 g. Claude n'est appelé qu'une fois par
    aliment, tous utilisateurs confondus : le score suivant vient du cache.
    """
    defaut = {"score": 0, "verdict": "", "commentaire": "", "conseils": [], "cache": False}

    if not req.source_code:
        raise HTTPException(status_code=400, detail="source_code requis")
    langue = _langue(req.langue)

    # ---- 1. Le cache -------------------------------------------------
    # Le score est connu dès la première demande, toutes langues confondues.
    # Les textes ne le sont que dans la langue où ils ont été rédigés : si
    # cette langue manque, Claude est rappelé pour les textes seulement,
    # avec le score déjà fixé.
    score_connu = None
    if engine and not force:
        session = Session()
        try:
            connu = session.query(ScoreAliment).filter(
                ScoreAliment.source_code == req.source_code).first()
            if connu:
                connu.nombre_demandes += 1
                session.commit()
                textes = _textes_score(connu, langue)
                if textes:
                    print(f"[score-aliment] cache ({langue}) : {connu.nom} = {connu.score}")
                    return {"score": connu.score, "verdict": textes[0],
                            "commentaire": textes[1], "conseils": textes[2], "cache": True}
                score_connu = connu.score
                print(f"[score-aliment] score en cache, textes à rédiger en {langue} : {connu.nom}")
        except Exception as e:
            print(f"[score-aliment] lecture cache impossible : {e}")
        finally:
            session.close()

    # ---- 2. Claude ---------------------------------------------------
    provenance, consigne = _contexte_score(req)
    consigne_textes = consigne_langue(langue, "« verdict », « commentaire » et « conseils »")
    consigne_score = (f"\nLe score est DÉJÀ fixé à {score_connu} : reprends-le tel quel et "
                      f"rédige seulement les textes." if score_connu else "")
    morceaux = []
    if req.sucres_g is not None:
        morceaux.append(f"{req.sucres_g} g de sucres")
    if req.ag_satures_g is not None:
        morceaux.append(f"{req.ag_satures_g} g d'acides gras saturés")
    secondaires = (", " + ", ".join(morceaux)) if morceaux else ""
    try:
        client = anthropic.Anthropic(api_key=os.environ.get("ANTHROPIC_API_KEY"))
        prompt = f"""Tu es un expert en nutrition. Note la qualité nutritionnelle
de cet aliment ou produit, pour 100 grammes. La note porte sur l'aliment lui-même,
sa densité nutritionnelle — pas sur la quantité consommée.

Aliment : {req.nom}{(" (" + req.marque.strip() + ")") if req.marque.strip() else ""}
Pour 100 g : {req.calories} kcal, {req.proteines_g} g de protéines,
{req.glucides_g} g de glucides, {req.lipides_g} g de lipides,
{req.fibres_g} g de fibres{secondaires}.

Ces chiffres viennent de {provenance} et ne couvrent que
quelques nutriments. {consigne}
Ne pénalise PAS l'aliment pour les données absentes et ne commente pas
leur absence. Une valeur à 0 peut signifier « non renseigné » et non
« absent ».

Réponds UNIQUEMENT en JSON valide (sans backticks, sans markdown) :
{{"score": 85, "verdict": "Excellent choix", "commentaire": "Deux phrases sur l'intérêt nutritionnel de cet aliment.", "conseils": ["Conseil 1", "Conseil 2"]}}

Le score va de 0 à 100. Un aliment brut peu transformé et riche en
micronutriments mérite une note élevée même s'il est calorique.{consigne_score}{consigne_textes}"""

        response = client.messages.create(thinking=SANS_REFLEXION, 
            model="claude-haiku-4-5-20251001",
            max_tokens=1024,
            messages=[{"role": "user", "content": prompt}],
        )
        resultat = parser_json_claude(response, defaut=dict(defaut), contexte="score-aliment")
    except Exception as e:
        print(f"[score-aliment] Claude indisponible : {e}")
        raise HTTPException(status_code=502, detail="Notation indisponible")

    # Un score déjà en cache fait foi : le second appel ne servait qu'aux textes.
    resultat["score"] = score_connu or _to_int(resultat.get("score"))
    resultat["verdict"] = str(resultat.get("verdict", "")).strip()
    resultat["commentaire"] = str(resultat.get("commentaire", "")).strip()
    resultat["conseils"] = [str(c).strip() for c in (resultat.get("conseils") or []) if str(c).strip()]

    if not resultat["score"]:
        raise HTTPException(status_code=502, detail="Réponse IA illisible")

    # ---- 3. Mémoriser pour tout le monde -----------------------------
    if engine:
        session = Session()
        try:
            connu = session.query(ScoreAliment).filter(
                ScoreAliment.source_code == req.source_code).first()
            if connu is None:
                connu = ScoreAliment(source_code=req.source_code, nom=req.nom,
                                     score=resultat["score"], nombre_demandes=1)
                session.add(connu)
            elif force:
                connu.score = resultat["score"]
            _ecrire_textes_score(connu, langue, resultat)
            session.commit()
            print(f"[score-aliment] mémorisé ({langue}) : {req.nom} = {resultat['score']}")
        except Exception as e:
            session.rollback()
            print(f"[score-aliment] écriture impossible : {e}")
        finally:
            session.close()

    resultat["cache"] = False
    return resultat


class LireEtiquetteRequest(BaseModel):
    image_base64: str


@app.post("/lire-etiquette")
async def lire_etiquette(req: LireEtiquetteRequest):
    """Lit le tableau nutritionnel d'une étiquette photographiée.

    Tâche de lecture de texte, pas de reconnaissance de plat : c'est
    fiable, contrairement à l'identification visuelle d'une poudre en pot.
    Les valeurs restent proposées à l'utilisateur, jamais enregistrées
    d'office — une virgule mal lue fausserait tout un suivi.
    """
    try:
        client = anthropic.Anthropic(api_key=os.environ.get("ANTHROPIC_API_KEY"))
        prompt = """Tu lis l'étiquette d'un produit alimentaire emballé.

Extrais le nom du produit, sa marque, son conditionnement et le tableau
des valeurs nutritionnelles.

PIÈGE IMPORTANT : beaucoup d'étiquettes affichent DEUX colonnes, « pour
100 g » et « par portion ». Retourne TOUJOURS les valeurs pour 100 g.
Si l'étiquette ne donne que les valeurs par portion, convertis-les pour
100 g et indique la masse de la portion dans « portion_g ».

Réponds UNIQUEMENT en JSON valide (sans backticks, sans markdown) :
{"nom": "Whey Native", "marque": "Nutripure", "quantite": "900 g", "categorie": "Épicerie", "calories": 380, "proteines_g": 78, "glucides_g": 5, "lipides_g": 4, "sucres_g": 3, "ag_satures_g": 2, "fibres_g": 0, "portion_g": 30, "converti": false, "lisible": true}

Règles :
- "categorie" parmi : "Boissons", "Produits laitiers", "Viandes/Poissons",
  "Fruits", "Légumes", "Féculents", "Épicerie", "Autre".
- "converti" vaut true si tu as dû ramener des valeurs de portion à 100 g.
- "portion_g" vaut 0 si l'étiquette n'indique aucune portion.
- Si le tableau est illisible ou absent, renvoie "lisible": false et des
  valeurs à 0 : mieux vaut ne rien proposer qu'un chiffre inventé.
- N'invente jamais une valeur absente de l'étiquette : mets 0.
- "sucres_g" est la ligne « dont sucres », "ag_satures_g" la ligne « dont
  acides gras saturés », "fibres_g" la ligne « fibres ». Si l'une de ces
  trois lignes est ABSENTE du tableau, mets null (pas 0) pour celle-là :
  l'app distingue « non indiqué » de « zéro »."""

        response = client.messages.create(thinking=SANS_REFLEXION, 
            model=MODELE_PRINCIPAL,
            max_tokens=1024,
            messages=[{"role": "user", "content": [
                {"type": "image", "source": {"type": "base64",
                                             "media_type": "image/jpeg",
                                             "data": req.image_base64}},
                {"type": "text", "text": prompt},
            ]}],
        )

        resultat = parser_json_claude(response, defaut={}, contexte="lire-etiquette")
        if not resultat:
            raise HTTPException(status_code=502, detail="Étiquette illisible")

        propre = {
            "nom": str(resultat.get("nom", "")).strip(),
            "marque": str(resultat.get("marque", "")).strip(),
            "quantite": str(resultat.get("quantite", "")).strip(),
            "categorie": str(resultat.get("categorie", "Autre")).strip() or "Autre",
            "calories": _to_int(resultat.get("calories")),
            "proteines_g": _to_int(resultat.get("proteines_g")),
            "glucides_g": _to_int(resultat.get("glucides_g")),
            "lipides_g": _to_int(resultat.get("lipides_g")),
            "sucres_g": _to_int_ou_none(resultat.get("sucres_g")),
            "ag_satures_g": _to_int_ou_none(resultat.get("ag_satures_g")),
            "fibres_g": _to_int_ou_none(resultat.get("fibres_g")),
            "portion_g": _to_int(resultat.get("portion_g")),
            "converti": bool(resultat.get("converti", False)),
            "lisible": bool(resultat.get("lisible", True)),
        }

        print(f"[lire-etiquette] {propre['nom'] or '(sans nom)'} — "
              f"{propre['calories']} kcal/100 g"
              + (" (converti depuis une portion)" if propre["converti"] else "")
              + ("" if propre["lisible"] else " — ÉTIQUETTE ILLISIBLE"))
        return propre

    except HTTPException:
        raise
    except Exception as e:
        print(f"[lire-etiquette] erreur : {e}")
        raise HTTPException(status_code=500, detail=str(e))


class AlimentGenerique(Base):
    """Aliments obtenus par leur nom, pour 100 g.

    Table distincte de plats_partages, qui stocke des PORTIONS entières :
    mélanger les deux unités a déjà produit des calories fausses. Ici
    tout est ramené à 100 g, comme Ciqual.

    Couvre ce que Ciqual ignore : les marques (Big Mac), les plats
    composés (bo bun au porc), les recettes du quotidien.
    """
    __tablename__ = "aliments_generiques"
    nom_normalise = Column(String, primary_key=True)
    nom = Column(String, nullable=False)
    calories = Column(Integer, default=0)
    proteines_g = Column(Integer, default=0)
    glucides_g = Column(Integer, default=0)
    lipides_g = Column(Integer, default=0)
    fibres_g = Column(Integer, default=0)
    # Nullable, et non « 0 par défaut » : une ligne mise en cache avant
    # l'ajout de ces colonnes ne sait pas, et sera recomplétée par Claude
    # à la prochaine demande (voir /aliment-generique).
    sucres_g = Column(Integer, nullable=True)
    ag_satures_g = Column(Integer, nullable=True)
    portion_g = Column(Integer, default=0)
    portion_libelle = Column(String, default="")
    date_creation = Column(DateTime, default=datetime.utcnow)
    nombre_demandes = Column(Integer, default=1)


if engine:
    Base.metadata.create_all(engine)
    # create_all ne modifie JAMAIS une table existante : les colonnes
    # ajoutées après coup doivent l'être à la main. Idempotent.
    try:
        from sqlalchemy import text as _text
        with engine.begin() as conn:
            conn.execute(_text("ALTER TABLE aliments_generiques ADD COLUMN IF NOT EXISTS sucres_g INTEGER"))
            conn.execute(_text("ALTER TABLE aliments_generiques ADD COLUMN IF NOT EXISTS ag_satures_g INTEGER"))
            conn.execute(_text("ALTER TABLE plats_partages ADD COLUMN IF NOT EXISTS sucres_g INTEGER"))
            conn.execute(_text("ALTER TABLE plats_partages ADD COLUMN IF NOT EXISTS ag_satures_g INTEGER"))
            conn.execute(_text("ALTER TABLE plats_partages ADD COLUMN IF NOT EXISTS fibres_g INTEGER"))
            conn.execute(_text("ALTER TABLE corrections_pending ADD COLUMN IF NOT EXISTS sucres_corrige INTEGER"))
            conn.execute(_text("ALTER TABLE corrections_pending ADD COLUMN IF NOT EXISTS ag_satures_corrige INTEGER"))
            conn.execute(_text("ALTER TABLE corrections_pending ADD COLUMN IF NOT EXISTS fibres_corrige INTEGER"))
            conn.execute(_text("ALTER TABLE aliments_proposes ADD COLUMN IF NOT EXISTS sucres_g INTEGER"))
            conn.execute(_text("ALTER TABLE aliments_proposes ADD COLUMN IF NOT EXISTS ag_satures_g INTEGER"))
            conn.execute(_text("ALTER TABLE produits_partages ADD COLUMN IF NOT EXISTS source TEXT DEFAULT 'utilisateur'"))
    except Exception as e:
        print(f"[aliments_generiques] migration impossible : {e}")


class AlimentGeneriqueRequest(BaseModel):
    nom: str


def normaliser_nom(texte: str) -> str:
    """Même normalisation que côté app : accents, ligatures, ponctuation."""
    import unicodedata
    t = texte.lower().replace("\u0153", "oe").replace("\u00e6", "ae")
    t = unicodedata.normalize("NFD", t)
    t = "".join(c for c in t if unicodedata.category(c) != "Mn")
    t = re.sub(r"[,;:/()'\u2019\"_-]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


# Mots qui autorisent une fiche quasi sans calories : eau, thé, café,
# bouillon, boissons « zéro ». Tout autre aliment sous 10 kcal/100 g est
# une estimation ratée (un radis cru fait 13 kcal, pas 1).
_MOTS_SANS_CALORIES = ("eau", "water", "thé", "the ", "tea", "café", "cafe", "coffee",
                       "bouillon", "broth", "infusion", "tisane", "herbal", "light",
                       "zéro", "zero", "diet", "vinaigre", "vinegar", "soda", "cola")


def _generique_plausible(p: dict) -> tuple[bool, str]:
    """Une estimation IA n'entre dans la base commune que si elle tient
    debout : calories en accord avec les macros (4 P + 4 G + 9 L, ±35 %),
    sous-nutriments bornés par leur famille, et pas de « 1 kcal » pour un
    aliment qui n'est ni de l'eau ni une boisson light. Sinon elle est
    renvoyée à l'utilisateur comme incertaine, sans être mémorisée — une
    fiche fausse en cache se propage à tous les utilisateurs."""
    kcal = p["calories"]
    atwater = 4 * p["proteines_g"] + 4 * p["glucides_g"] + 9 * p["lipides_g"]
    nom = p["nom"].lower()
    if kcal < 10 and not any(m in nom for m in _MOTS_SANS_CALORIES):
        return False, f"{kcal} kcal/100 g pour un aliment qui n'est pas une boisson sans calories"
    if kcal >= 10 and atwater > 0:
        ecart = abs(kcal - atwater) / max(kcal, atwater)
        if ecart > 0.35:
            return False, f"calories {kcal} incohérentes avec les macros ({atwater} kcal calculées)"
    if p["sucres_g"] > p["glucides_g"] + 1:
        return False, "sucres supérieurs aux glucides"
    if p["ag_satures_g"] > p["lipides_g"] + 1:
        return False, "saturés supérieurs aux lipides"
    return True, ""


@app.post("/aliment-generique")
async def aliment_generique(req: AlimentGeneriqueRequest, force: bool = False):
    """Valeurs nutritionnelles d'un aliment nommé, POUR 100 G.

    Claude n'est appelé qu'une fois par aliment : le suivant vient du
    cache, pour tous les utilisateurs.
    """
    nom = (req.nom or "").strip()
    if len(nom) < 3:
        raise HTTPException(status_code=400, detail="Nom trop court")

    cle = normaliser_nom(nom)

    # ---- 1. Le cache ----------------------------------------------------
    if engine and not force:
        session = Session()
        try:
            connu = session.query(AlimentGenerique).filter(
                AlimentGenerique.nom_normalise == cle).first()
            # Une ligne d'avant les sucres/saturés est incomplète : on
            # laisse Claude la recompléter une fois, puis elle est à jour
            # pour tout le monde.
            if connu and connu.sucres_g is None:
                print(f"[aliment-generique] cache incomplet pour {connu.nom} — recomplété")
                connu = None
            if connu:
                connu.nombre_demandes += 1
                session.commit()
                print(f"[aliment-generique] cache : {connu.nom} = {connu.calories} kcal/100 g")
                return {
                    "nom": connu.nom,
                    "calories": connu.calories,
                    "proteines_g": connu.proteines_g,
                    "glucides_g": connu.glucides_g,
                    "lipides_g": connu.lipides_g,
                    "fibres_g": connu.fibres_g,
                    "sucres_g": connu.sucres_g,
                    "ag_satures_g": connu.ag_satures_g,
                    "portion_g": connu.portion_g,
                    "portion_libelle": connu.portion_libelle or "",
                    "cache": True,
                }
        except Exception as e:
            print(f"[aliment-generique] lecture cache impossible : {e}")
        finally:
            session.close()

    # ---- 2. Claude ------------------------------------------------------
    try:
        prompt = f"""Donne les valeurs nutritionnelles de cet aliment ou plat,
POUR 100 GRAMMES.

Aliment : {nom}

Le nom peut être écrit dans n'importe quelle langue (« radish », « Radis »,
« Rettich ») : identifie l'aliment et renvoie son nom dans la langue de
la saisie, correctement orthographié.

Il peut s'agir d'un produit de marque (Big Mac, Nutella), d'un plat
composé (bo bun au porc, poulet basquaise), ou d'une préparation
courante. Appuie-toi sur les valeurs publiées par le fabricant quand
elles existent, sinon sur une recette standard.

Indique aussi une PORTION USUELLE : le poids d'une part telle qu'elle
est réellement servie. Un Big Mac pèse environ 219 g, un bol de bo bun
environ 450 g.

Réponds UNIQUEMENT en JSON valide (sans backticks, sans markdown) :
{{"nom": "Big Mac", "calories": 240, "proteines_g": 12, "glucides_g": 19, "lipides_g": 12, "fibres_g": 2, "sucres_g": 4, "ag_satures_g": 4, "portion_g": 219, "portion_libelle": "1 sandwich"}}

Règles :
- Toutes les valeurs sont POUR 100 G, sauf portion_g.
- sucres_g = sucres totaux, ag_satures_g = acides gras saturés, fibres_g =
  fibres alimentaires, en grammes. Donne-les systématiquement (0 si
  l'aliment n'en contient pas) : ils servent aux plafonds de l'OMS.
- Nomme l'aliment correctement, sans reprendre les fautes de la saisie.
- Si le nom ne désigne aucun aliment identifiable, renvoie
  {{"calories": 0}} : mieux vaut ne rien proposer qu'inventer."""

        response = await claude_sans_bloquer(
            model=MODELE_PRINCIPAL,
            max_tokens=800,
            messages=[{"role": "user", "content": prompt}],
        )
        resultat = parser_json_claude(response, defaut={}, contexte="aliment-generique")
    except Exception as e:
        print(f"[aliment-generique] Claude indisponible : {e}")
        raise HTTPException(status_code=502, detail="Recherche indisponible")

    propre = {
        "nom": str(resultat.get("nom") or nom).strip(),
        "calories": _to_int(resultat.get("calories")),
        "proteines_g": _to_int(resultat.get("proteines_g")),
        "glucides_g": _to_int(resultat.get("glucides_g")),
        "lipides_g": _to_int(resultat.get("lipides_g")),
        "fibres_g": _to_int(resultat.get("fibres_g")),
        # 0 si Claude n'a rien dit : il a été prié de toujours répondre, et
        # une ligne « None » resterait un cache incomplet, redemandé sans fin.
        "sucres_g": _to_int(resultat.get("sucres_g")),
        "ag_satures_g": _to_int(resultat.get("ag_satures_g")),
        "portion_g": _to_int(resultat.get("portion_g")),
        "portion_libelle": str(resultat.get("portion_libelle") or "").strip(),
    }

    if propre["calories"] <= 0:
        print(f"[aliment-generique] « {nom} » non identifié")
        raise HTTPException(status_code=404, detail="Aliment non identifié")

    # ---- 3. Vraisemblance : ne pas mettre en cache une estimation ratée --
    plausible, raison = _generique_plausible(propre)
    if not plausible:
        print(f"[aliment-generique] « {propre['nom']} » NON mémorisé : {raison}")
        return {**propre, "cache": False, "incertain": True, "raison": raison}

    # ---- 4. Mémoriser pour tout le monde --------------------------------
    if engine:
        session = Session()
        try:
            session.merge(AlimentGenerique(nom_normalise=cle, **propre,
                                           nombre_demandes=1))
            session.commit()
            print(f"[aliment-generique] mémorisé : {propre['nom']} = "
                  f"{propre['calories']} kcal/100 g, portion {propre['portion_g']} g")
        except Exception as e:
            session.rollback()
            print(f"[aliment-generique] écriture impossible : {e}")
        finally:
            session.close()

    propre["cache"] = False
    return propre


@app.get("/aliments-generiques")
async def aliments_generiques_tous(depuis: str = ""):
    """Toute la table des aliments génériques, pour que chaque app la
    fouille EN LOCAL dans sa liste de suggestions — comme Ciqual, comme
    Mes Plats — au lieu de n'y accéder que par le bouton IA, sur le nom
    exact. Public : ce sont des valeurs nutritionnelles, pas des données
    personnelles. Quelques dizaines de Ko, téléchargés au lancement.

    Valeurs POUR 100 g, portion usuelle à part. `depuis` (ISO 8601) ne
    renvoie que les lignes créées après cette date — réservé à un usage
    futur, l'app télécharge tout aujourd'hui.
    """
    if not engine:
        return {"aliments": [], "total": 0}
    db = Session()
    try:
        q = db.query(AlimentGenerique)
        if depuis:
            try:
                q = q.filter(AlimentGenerique.date_creation >= datetime.fromisoformat(depuis))
            except ValueError:
                pass
        lignes = q.order_by(AlimentGenerique.nom).all()
        return {"total": len(lignes), "aliments": [{
            "cle": a.nom_normalise, "nom": a.nom,
            "calories": a.calories or 0, "proteines_g": a.proteines_g or 0,
            "glucides_g": a.glucides_g or 0, "lipides_g": a.lipides_g or 0,
            "fibres_g": a.fibres_g or 0,
            "sucres_g": a.sucres_g, "ag_satures_g": a.ag_satures_g,
            "portion_g": a.portion_g or 0, "portion_libelle": a.portion_libelle or "",
            "utilisations": a.nombre_demandes or 0,
        } for a in lignes]}
    finally:
        db.close()


class AlimentPropose(Base):
    """Aliment saisi à la main par un utilisateur, en attente de validation.

    Séparé d'aliments_generiques : une saisie non vérifiée ne doit pas
    servir aux autres utilisateurs. Elle est utilisable immédiatement par
    celui qui l'a saisie, localement, mais n'entre dans la base commune
    qu'après validation.
    """
    __tablename__ = "aliments_proposes"
    id = Column(String, primary_key=True, default=lambda: str(uuid.uuid4()))
    nom = Column(String, nullable=False)
    nom_normalise = Column(String, nullable=False)
    calories = Column(Integer, default=0)
    proteines_g = Column(Integer, default=0)
    glucides_g = Column(Integer, default=0)
    lipides_g = Column(Integer, default=0)
    fibres_g = Column(Integer, default=0)
    # Nullables : la saisie peut ne pas les connaître.
    sucres_g = Column(Integer, nullable=True)
    ag_satures_g = Column(Integer, nullable=True)
    portion_g = Column(Integer, default=0)
    portion_libelle = Column(String, default="")
    user_id = Column(String, default="")
    statut = Column(String, default="pending")
    date_soumission = Column(DateTime, default=datetime.utcnow)


if engine:
    Base.metadata.create_all(engine)


class AlimentProposeRequest(BaseModel):
    nom: str
    calories: int
    proteines_g: int = 0
    glucides_g: int = 0
    lipides_g: int = 0
    fibres_g: int = 0
    # Facultatifs : absents = inconnus (jamais un 0 inventé).
    sucres_g: int | None = None
    ag_satures_g: int | None = None
    portion_g: int = 0
    portion_libelle: str = ""
    user_id: str = "anonymous"


def envoyer_email_aliment(propose: "AlimentPropose"):
    if not resend.api_key or not ADMIN_EMAIL:
        print("⚠️ Email non configuré — validation impossible par courriel")
        return

    base = "https://web-production-c1f45.up.railway.app"
    valider = f"{base}/admin/valider-aliment/{propose.id}"
    rejeter = f"{base}/admin/rejeter-aliment/{propose.id}"

    try:
        resend.Emails.send({
            "from": "nutriscan@resend.dev",
            "to": ADMIN_EMAIL,
            "subject": f"NutriScan — Nouvel aliment à valider : {propose.nom}",
            "html": f"""
            <h2>Nouvel aliment proposé</h2>
            <p><strong>{propose.nom}</strong> — valeurs pour 100 g</p>
            <table cellpadding="6" style="border-collapse:collapse">
              <tr><td>Calories</td><td><strong>{propose.calories} kcal</strong></td></tr>
              <tr><td>Protéines</td><td>{propose.proteines_g} g</td></tr>
              <tr><td>Glucides</td><td>{propose.glucides_g} g</td></tr>
              <tr><td>Lipides</td><td>{propose.lipides_g} g</td></tr>
              <tr><td>Fibres</td><td>{propose.fibres_g} g</td></tr>
              <tr><td>Portion</td><td>{propose.portion_g} g — {propose.portion_libelle or "non précisée"}</td></tr>
            </table>
            <p style="color:#666;font-size:13px">Proposé par {propose.user_id[:8]}…</p>
            <br>
            <a href="{valider}" style="background:#22c55e;color:white;padding:12px 24px;border-radius:6px;text-decoration:none;margin-right:12px">
                ✅ Valider
            </a>
            <a href="{rejeter}" style="background:#ef4444;color:white;padding:12px 24px;border-radius:6px;text-decoration:none">
                ❌ Rejeter
            </a>
            """
        })
        print(f"📧 Email envoyé pour l'aliment {propose.nom}")
    except Exception as e:
        print(f"❌ Erreur email : {e}")


@app.post("/aliment-propose")
async def aliment_propose(req: AlimentProposeRequest):
    """Enregistre un aliment saisi à la main, en attente de validation."""
    nom = (req.nom or "").strip()
    if len(nom) < 3:
        raise HTTPException(status_code=400, detail="Nom trop court")
    if req.calories <= 0:
        raise HTTPException(status_code=400, detail="Calories requises")
    if not engine:
        raise HTTPException(status_code=503, detail="Base de données indisponible")

    session = Session()
    try:
        propose = AlimentPropose(
            id=str(uuid.uuid4()),
            nom=nom,
            nom_normalise=normaliser_nom(nom),
            calories=_to_int(req.calories),
            proteines_g=_to_int(req.proteines_g),
            glucides_g=_to_int(req.glucides_g),
            lipides_g=_to_int(req.lipides_g),
            fibres_g=_to_int(req.fibres_g),
            sucres_g=_to_int_ou_none(req.sucres_g),
            ag_satures_g=_to_int_ou_none(req.ag_satures_g),
            portion_g=_to_int(req.portion_g),
            portion_libelle=(req.portion_libelle or "").strip(),
            user_id=req.user_id,
            statut="pending",
        )
        session.add(propose)
        session.commit()
        session.refresh(propose)
        envoyer_email_aliment(propose)
        print(f"[aliment-propose] {nom} — {propose.calories} kcal/100 g, en attente")
        return {"success": True, "id": propose.id,
                "message": "Aliment enregistré. Il sera partagé après validation."}
    except HTTPException:
        raise
    except Exception as e:
        session.rollback()
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        session.close()


@app.get("/admin/en-attente", response_class=HTMLResponse)
async def propositions_en_attente(cle: str = ""):
    """Page d'administration : tout ce qui attend une décision — aliments
    proposés et corrections de plats — avec les mêmes liens Valider /
    Rejeter que les courriels. Sert quand un courriel est perdu, ou pour
    traiter une file d'un coup.

    La clé passe en paramètre d'URL (`?cle=`) plutôt qu'en en-tête : la
    page s'ouvre dans un navigateur, qui ne sait pas poser d'en-tête.
    HTTPS la protège en transit ; elle n'est jamais écrite dans la page.
    """
    attendu = os.environ.get("ADMIN_SECRET", "")
    if not attendu or cle != attendu:
        return HTMLResponse("<h1>Accès refusé</h1>", status_code=403)
    if not engine:
        return HTMLResponse("<h1>Base de données non disponible</h1>")

    import html as _html
    e = _html.escape
    session = Session()
    try:
        aliments = session.query(AlimentPropose).filter(
            AlimentPropose.statut == "pending").order_by(AlimentPropose.date_soumission).all()
        corrections = session.query(CorrectionPending).filter(
            CorrectionPending.statut == "pending").order_by(CorrectionPending.date_soumission).all()

        def bouton(href, libelle, couleur):
            return (f'<a href="{href}" target="_blank" style="background:{couleur};color:white;'
                    f'padding:6px 14px;border-radius:6px;text-decoration:none;margin-right:8px">{libelle}</a>')

        lignes_a = "".join(f"""<tr>
            <td><strong>{e(p.nom)}</strong><br><small style="color:gray">{e(p.portion_libelle or '')}
                {f'({p.portion_g} g)' if p.portion_g else ''}</small></td>
            <td>{p.calories} kcal · P {p.proteines_g} · G {p.glucides_g} · L {p.lipides_g} · fibres {p.fibres_g}
                {f'· sucres {p.sucres_g}' if p.sucres_g is not None else ''}
                {f'· AGS {p.ag_satures_g}' if p.ag_satures_g is not None else ''}</td>
            <td><small>{p.date_soumission.strftime('%d/%m/%Y') if p.date_soumission else ''}</small></td>
            <td>{bouton(f'/admin/valider-aliment/{p.id}', '✅ Valider', '#22c55e')}
                {bouton(f'/admin/rejeter-aliment/{p.id}', '❌ Rejeter', '#ef4444')}</td>
            </tr>""" for p in aliments) or '<tr><td colspan="4" style="color:gray">Aucune</td></tr>'

        lignes_c = "".join(f"""<tr>
            <td>{e(c.nom_original)} → <strong>{e(c.nom_corrige)}</strong></td>
            <td>{c.calories_corrige} kcal · P {c.proteines_corrige} · G {c.glucides_corrige} · L {c.lipides_corrige}
                {f'· sucres {c.sucres_corrige}' if c.sucres_corrige is not None else ''}
                {f'· AGS {c.ag_satures_corrige}' if c.ag_satures_corrige is not None else ''}
                {f'· fibres {c.fibres_corrige}' if c.fibres_corrige is not None else ''}</td>
            <td><small>{c.date_soumission.strftime('%d/%m/%Y') if c.date_soumission else ''}</small></td>
            <td>{bouton(f'/admin/valider/{c.id}', '✅ Valider', '#22c55e')}
                {bouton(f'/admin/rejeter/{c.id}', '❌ Rejeter', '#ef4444')}</td>
            </tr>""" for c in corrections) or '<tr><td colspan="4" style="color:gray">Aucune</td></tr>'

        return HTMLResponse(f"""<html><head><meta charset="utf-8"><title>En attente</title>
        <style>body{{font-family:-apple-system,sans-serif;padding:32px;max-width:1100px;margin:auto}}
        table{{border-collapse:collapse;width:100%;margin-bottom:40px}}
        td,th{{text-align:left;padding:10px 8px;border-bottom:1px solid #e5e7eb;vertical-align:top}}
        th{{color:gray;font-weight:500;font-size:13px}}</style></head><body>
        <h1>En attente de décision</h1>
        <p style="color:gray">Chaque lien s'ouvre dans un nouvel onglet ; rechargez cette page pour voir la file se vider.
        Valider un aliment le copie dans la base commune, pour 100 g.</p>
        <h2>Aliments proposés ({len(aliments)})</h2>
        <table><tr><th>Aliment</th><th>Pour 100 g</th><th>Proposé le</th><th></th></tr>{lignes_a}</table>
        <h2>Corrections de plats ({len(corrections)})</h2>
        <table><tr><th>Plat</th><th>Valeurs corrigées</th><th>Proposée le</th><th></th></tr>{lignes_c}</table>
        </body></html>""")
    finally:
        session.close()


@app.get("/admin/valider-aliment/{propose_id}", response_class=HTMLResponse)
async def valider_aliment(propose_id: str):
    if not engine:
        return HTMLResponse("<h1>Base de données non disponible</h1>")
    session = Session()
    try:
        p = session.query(AlimentPropose).filter(
            AlimentPropose.id == propose_id).first()
        if not p:
            return HTMLResponse("<h1>❌ Proposition introuvable</h1>")
        if p.statut != "pending":
            return HTMLResponse(f"<h1>ℹ️ Déjà traitée ({p.statut})</h1>")

        # merge : une proposition peut corriger un aliment déjà connu
        session.merge(AlimentGenerique(
            nom_normalise=p.nom_normalise,
            nom=p.nom,
            calories=p.calories,
            proteines_g=p.proteines_g,
            glucides_g=p.glucides_g,
            lipides_g=p.lipides_g,
            fibres_g=p.fibres_g,
            sucres_g=p.sucres_g,
            ag_satures_g=p.ag_satures_g,
            portion_g=p.portion_g,
            portion_libelle=p.portion_libelle,
            nombre_demandes=1,
        ))
        p.statut = "validee"
        session.commit()
        return HTMLResponse(f"""<html><body style="font-family:sans-serif;padding:40px;text-align:center">
        <h1>✅ Aliment validé</h1>
        <p><strong>{p.nom}</strong> — {p.calories} kcal pour 100 g</p>
        <p style="color:gray">Il est désormais disponible pour tous les utilisateurs.</p>
        </body></html>""")
    except Exception as e:
        session.rollback()
        return HTMLResponse(f"<h1>❌ Erreur : {str(e)}</h1>")
    finally:
        session.close()


@app.get("/admin/rejeter-aliment/{propose_id}", response_class=HTMLResponse)
async def rejeter_aliment(propose_id: str):
    if not engine:
        return HTMLResponse("<h1>Base de données non disponible</h1>")
    session = Session()
    try:
        p = session.query(AlimentPropose).filter(
            AlimentPropose.id == propose_id).first()
        if not p:
            return HTMLResponse("<h1>❌ Proposition introuvable</h1>")
        p.statut = "rejetee"
        session.commit()
        return HTMLResponse(f"""<html><body style="font-family:sans-serif;padding:40px;text-align:center">
        <h1>❌ Proposition rejetée</h1>
        <p><strong>{p.nom}</strong> n'entrera pas dans la base commune.</p>
        <p style="color:gray">L'utilisateur conserve sa saisie sur son appareil.</p>
        </body></html>""")
    finally:
        session.close()


class SuggererRepasRequest(BaseModel):
    """Contexte pour proposer des repas.

    Tout ce qui permet à Claude de proposer juste : ce qu'il y a dans le
    frigo, ce qui a été mangé récemment (pour varier), ce qui reste à
    consommer aujourd'hui (pour cadrer), et le moment de la journée.
    """
    aliments_frigo: list[str] = []
    repas_recents: list[str] = []
    categorie: str = "Déjeuner"
    calories_restantes: int = 0
    proteines_restantes: int = 0
    glucides_restants: int = 0
    lipides_restants: int = 0
    age: int = 30
    gender: str = "homme"
    goal: str = "équilibré"
    user_id: str = "anonymous"
    nombre_personnes: int = 1
    langue: str = "fr"


# --- Suggestions de repas : vitesse ---------------------------------------
# Trois recettes complètes, c'est 1 200 à 1 800 tokens de sortie. Avec
# Sonnet (~60 tokens/s) ça fait 20 à 30 s ; Haiku 4.5 en met 6 à 10. Le
# modèle est donc Haiku par défaut, réglable sans redéploiement par la
# variable MODELE_SUGGESTIONS. Et comme le frigo ne change pas entre deux
# ouvertures de l'onglet, la réponse est gardée en mémoire quelques
# heures : la seconde demande identique revient en quelques millisecondes.
MODELE_SUGGESTIONS = os.environ.get("MODELE_SUGGESTIONS", "claude-haiku-4-5-20251001")
CACHE_SUGGESTIONS_SECONDES = int(os.environ.get("CACHE_SUGGESTIONS_SECONDES", "21600"))  # 6 h
_cache_suggestions: dict[str, tuple[float, dict]] = {}
# Plafond par utilisateur et par 24 h — seuls les VRAIS appels à Claude
# comptent, pas les réponses servies depuis le cache. Avec Haiku, un
# appel coûte environ 1 centime : 10 par jour, c'est 10 c au pire pour
# l'utilisateur le plus assidu.
MAX_SUGGESTIONS_PAR_JOUR = int(os.environ.get("MAX_SUGGESTIONS_PAR_JOUR", "10"))
_appels_suggestions: dict[str, list[float]] = defaultdict(list)


def _quota_suggestions(user_id: str) -> int:
    """Appels restants sur 24 h glissantes pour cet utilisateur."""
    hier = time.time() - 86400
    _appels_suggestions[user_id] = [t for t in _appels_suggestions[user_id] if t > hier]
    return max(0, MAX_SUGGESTIONS_PAR_JOUR - len(_appels_suggestions[user_id]))


def _cle_suggestions(req: "SuggererRepasRequest", cible: int) -> str:
    """Même frigo, même moment, même budget (à 100 kcal près) → même réponse."""
    return json.dumps({
        "frigo": sorted(a.strip().lower() for a in req.aliments_frigo),
        "recents": sorted(r.strip().lower() for r in req.repas_recents),
        "cat": req.categorie, "n": req.nombre_personnes, "kcal": round(cible / 100),
        "goal": req.goal, "age": req.age // 10, "gender": req.gender,
        "langue": _langue(req.langue),
    }, ensure_ascii=False, sort_keys=True)


def _cache_lire(cle: str):
    entree = _cache_suggestions.get(cle)
    if not entree:
        return None
    horodatage, valeur = entree
    if time.time() - horodatage > CACHE_SUGGESTIONS_SECONDES:
        _cache_suggestions.pop(cle, None)
        return None
    return valeur


def _cache_ecrire(cle: str, valeur: dict):
    if len(_cache_suggestions) > 300:
        plus_ancienne = min(_cache_suggestions, key=lambda k: _cache_suggestions[k][0])
        _cache_suggestions.pop(plus_ancienne, None)
    _cache_suggestions[cle] = (time.time(), valeur)


@app.post("/suggerer-repas")
async def suggerer_repas(req: SuggererRepasRequest, force: bool = False):
    """Trois propositions de repas, structurées comme une analyse.

    Même contrat que /analyze pour les ingrédients : nommés à la façon
    de Ciqual, avec grammages et macros. C'est ce qui permet à l'app de
    les résoudre localement et de les enregistrer comme n'importe quel
    repas — modifiables, partageables, avec leur composition.

    `?force=true` ignore le cache (bouton « d'autres idées » côté app).
    """
    frigo = ", ".join(req.aliments_frigo) if req.aliments_frigo else "rien de renseigné"
    recents = ", ".join(req.repas_recents) if req.repas_recents else "aucun"

    # Sans budget restant, on cadre sur une portion raisonnable du moment
    cible = req.calories_restantes if req.calories_restantes > 150 else {
        "Petit-déjeuner": 450, "Déjeuner": 700, "Dîner": 600, "Collation": 200,
    }.get(req.categorie, 600)

    cle = _cle_suggestions(req, cible)
    if not force:
        en_cache = _cache_lire(cle)
        if en_cache is not None:
            print(f"[suggerer-repas] cache : {len(en_cache.get('propositions', []))} proposition(s) pour {req.categorie}")
            return en_cache

    restants = _quota_suggestions(req.user_id)
    if restants <= 0:
        print(f"[suggerer-repas] quota atteint pour {req.user_id}")
        raise HTTPException(status_code=429,
                            detail=f"Limite de {MAX_SUGGESTIONS_PAR_JOUR} suggestions par jour atteinte ; réessayez demain.")
    _appels_suggestions[req.user_id].append(time.time())

    prompt = f"""Tu es un cuisinier et nutritionniste qui propose de VRAIS PLATS
CUISINÉS, avec leur recette — pas des assemblages d'ingrédients posés
côte à côte.

CONTEXTE
- Pour : {req.nombre_personnes} personne(s)
- Moment : {req.categorie}
- Dans le frigo : {frigo}
- Mangé ces derniers jours : {recents}
- Profil : {req.gender}, {req.age} ans, objectif « {req.goal} »
- Il reste aujourd'hui environ {cible} kcal
  (protéines {req.proteines_restantes} g, glucides {req.glucides_restants} g,
   lipides {req.lipides_restants} g)

CONSIGNES
1. Propose TROIS plats différents, adaptés au moment de la journée,
   qui ont un NOM DE PLAT et une façon de les préparer : « Poêlée de
   poulet aux poivrons et riz », « Omelette aux champignons », « Dahl
   de lentilles corail », « Gratin de courgettes au chèvre ». PAS
   « poulet + riz + brocoli » : un plat se cuisine, il a une cuisson,
   un assaisonnement, un ordre. Un petit-déjeuner ou une collation
   peuvent rester simples (porridge, tartines garnies), mais décrits
   comme une préparation.
2. SOBRIÉTÉ : de 3 à 6 ingrédients par plat (les aromates, épices et
   condiments ne comptent pas). Le frigo est une réserve où PUISER,
   pas une liste à ÉPUISER. N'ajoute un ingrédient que s'il apporte
   quelque chose que les autres n'apportent pas.
3. Puise dans le frigo. Un ingrédient absent est permis s'il est
   courant (huile, sel, un œuf), pas s'il faut aller l'acheter.
4. Évite de reproduire les repas récents : c'est la variété qu'on
   cherche.
5. ÉQUILIBRE avec peu d'éléments : vise les protéines, glucides et
   lipides restants, et pense aux micronutriments — un légume coloré
   ou un fruit couvre les vitamines mieux qu'un troisième féculent.
   Vise le budget calorique restant sans le dépasser ; si les protéines
   manquent, compense ; si les lipides sont déjà hauts, allège.
6. PORTIONS réalistes, pour {req.nombre_personnes} personne(s). Une
   part adulte fait 350 à 500 g au total ; multiplie par le nombre de
   personnes, PAS PLUS. Pour une personne seule : 120 à 150 g de
   protéine, 150 à 200 g de féculent cuit, 100 à 150 g de légumes, une
   cuillère de matière grasse. Un plat à 800 g pour une personne est une
   erreur, pas une générosité.
7. Décompose chaque plat en INGRÉDIENTS, nommés comme dans la table
   Ciqual de l'Anses : en français, génériques, avec l'état de cuisson.
   « Riz blanc, cuit », « Blanc de poulet, rôti », « Huile d'olive ».
   Les grammages doivent totaliser le poids du plat. Cette liste sert
   au calcul nutritionnel ; la recette, elle, sert à cuisiner.
8. RECETTE : pour chaque plat, le temps total en minutes (préparation
   et cuisson, 10 à 40 min en semaine) et 3 à 6 étapes courtes, à
   l'impératif, avec les cuissons et temps utiles : « Faire revenir
   l'oignon 3 min dans l'huile », « Ajouter le riz et couvrir d'eau,
   cuire 12 min ». Une étape = une phrase.

Les macros, le poids et les grammages d'ingrédients portent sur le
TOTAL pour {req.nombre_personnes} personne(s).
{consigne_langue(req.langue, "le « nom » et la « description » de chaque plat et les « etapes » de la recette. EXCEPTION ABSOLUE : le « nom » de chaque entrée de « ingredients » reste en FRANÇAIS, à la façon de Ciqual (règle 7) — il sert au calcul nutritionnel, pas à la lecture ; ajoute à chaque ingrédient un champ « libelle » avec le même ingrédient nommé simplement dans la langue de l'utilisateur, pour l'affichage.")}
Réponds UNIQUEMENT en JSON valide, sans backticks :
{{"propositions": [
  {{"nom": "Poêlée de poulet aux poivrons et riz",
    "description": "Une phrase : ce que c'est et pourquoi ça convient",
    "poids_g": 420,
    "score": 82,
    "macros": {{"calories": 610, "proteines_g": 38, "glucides_g": 62, "lipides_g": 18}},
    "ingredients": [
      {{"nom": "Riz blanc, cuit", "grammes": 150, "calories": 195, "proteines_g": 4, "glucides_g": 42, "lipides_g": 0}}
    ],
    "recette": {{"temps_min": 25,
                "etapes": ["Cuire le riz 12 min dans l'eau bouillante salée.",
                           "Émincer le poulet et les poivrons.",
                           "Faire revenir le poulet 5 min dans l'huile, ajouter les poivrons 5 min.",
                           "Servir sur le riz, poivrer."]}}
  }}
]}}"""

    debut = time.time()
    try:
        # Client asynchrone : pendant les secondes que Claude met à
        # répondre, le serveur continue de servir les autres requêtes
        # (un appel synchrone dans une route async bloque TOUT le
        # serveur — chaque ticket de caisse en cours faisait attendre les
        # suggestions de tout le monde).
        response = await claude_sans_bloquer(
            model=MODELE_SUGGESTIONS,
            max_tokens=3000,
            messages=[{"role": "user", "content": prompt}],
        )
        brut = parser_json_claude(response, defaut={"propositions": []},
                                  contexte="suggerer-repas")
    except Exception as e:
        print(f"[suggerer-repas] Claude indisponible : {e}")
        raise HTTPException(status_code=502, detail="Suggestions indisponibles")

    propositions = []
    for p in (brut.get("propositions") or [])[:3]:
        macros = p.get("macros") or {}
        ingredients = []
        for i in (p.get("ingredients") or []):
            nom = str(i.get("nom") or "").strip()
            if not nom:
                continue
            ingredients.append({
                "nom": nom,
                "libelle": str(i.get("libelle") or nom).strip(),
                "grammes": _to_int(i.get("grammes")),
                "calories": _to_int(i.get("calories")),
                "proteines_g": _to_int(i.get("proteines_g")),
                "glucides_g": _to_int(i.get("glucides_g")),
                "lipides_g": _to_int(i.get("lipides_g")),
            })
        recette_brute = p.get("recette") or {}
        etapes = [str(e).strip() for e in (recette_brute.get("etapes") or []) if str(e).strip()][:8]
        propositions.append({
            "nom": str(p.get("nom") or "Repas").strip(),
            "description": str(p.get("description") or "").strip(),
            "recette": {"temps_min": _to_int(recette_brute.get("temps_min")), "etapes": etapes},
            "poids_g": _to_int(p.get("poids_g")) or sum(i["grammes"] for i in ingredients),
            "score": max(0, min(100, _to_int(p.get("score"), 70))),
            "macros": {
                "calories": _to_int(macros.get("calories")),
                "proteines_g": _to_int(macros.get("proteines_g")),
                "glucides_g": _to_int(macros.get("glucides_g")),
                "lipides_g": _to_int(macros.get("lipides_g")),
            },
            "ingredients": ingredients,
        })

    usage = getattr(response, "usage", None)
    print(f"[suggerer-repas] {len(propositions)} proposition(s) pour {req.categorie}, "
          f"frigo {len(req.aliments_frigo)} article(s), {MODELE_SUGGESTIONS}, "
          f"{time.time() - debut:.1f} s"
          + (f", {usage.output_tokens} tokens de sortie" if usage else ""))
    resultat = {"propositions": propositions}
    if propositions:
        _cache_ecrire(cle, resultat)
    return resultat


class AchatFrequent(BaseModel):
    nom: str
    occurrences: int = 1
    jours_depuis_dernier: int = 0
    derniere_quantite: str = ""


class SuggererCoursesRequest(BaseModel):
    """Contexte pour proposer une liste de courses."""
    frigo: list[str] = []
    repas_recents: list[str] = []
    achats: list[AchatFrequent] = []
    calories_moyennes: int = 0
    proteines_moyennes: int = 0
    glucides_moyens: int = 0
    lipides_moyens: int = 0
    cible_calories: int = 0
    cible_proteines: int = 0
    cible_glucides: int = 0
    cible_lipides: int = 0
    nombre_personnes: int = 1
    age: int = 30
    gender: str = "homme"
    goal: str = "équilibré"
    langue: str = "fr"


@app.post("/suggerer-courses")
async def suggerer_courses(req: SuggererCoursesRequest):
    """Une liste de courses pour équilibrer et varier.

    Raisonne sur l'écart entre ce qui est mangé et ce qui devrait l'être,
    et sur ce qui manque au frigo pour y remédier. Chaque article vient
    avec sa raison — c'est elle qui rend la liste utile plutôt que
    prescriptive.
    """
    frigo = ", ".join(req.frigo) if req.frigo else "vide"
    recents = ", ".join(req.repas_recents) if req.repas_recents else "aucun repas enregistré"

    if req.achats:
        lignes = []
        for a in sorted(req.achats, key=lambda x: -x.occurrences)[:40]:
            q = f" ({a.derniere_quantite})" if a.derniere_quantite else ""
            lignes.append(f"  {a.nom}{q} : {a.occurrences} fois, dernier achat il y a {a.jours_depuis_dernier} j")
        historique = "\n".join(lignes)
    else:
        historique = "  aucun achat enregistré"

    ecart = ""
    if req.cible_calories > 0 and req.calories_moyennes > 0:
        ecart = f"""
- Sur les deux dernières semaines, apports moyens par jour :
  {req.calories_moyennes} kcal (cible {req.cible_calories}),
  protéines {req.proteines_moyennes} g (cible {req.cible_proteines}),
  glucides {req.glucides_moyens} g (cible {req.cible_glucides}),
  lipides {req.lipides_moyens} g (cible {req.cible_lipides})"""

    prompt = f"""Tu es un nutritionniste qui aide à faire ses courses.

CONTEXTE
- Foyer : {req.nombre_personnes} personne(s), profil {req.gender}, {req.age} ans,
  objectif « {req.goal} »
- Au frigo aujourd'hui : {frigo}
- Repas des deux dernières semaines : {recents}{ecart}
- Historique d'achats des trois derniers mois (article : fréquence, ancienneté) :
{historique}

CONSIGNES
1. Propose de 6 à 10 ARTICLES à acheter, pas plus. Une liste de courses
   n'est pas un inventaire d'épicerie.
2. Chaque article répond à un besoin précis, à dire en une phrase :
   « Il manque une source de fibres », « Aucun poisson gras ces deux
   dernières semaines », « Les légumes verts sont absents du frigo ».
3. L'HISTORIQUE D'ACHATS EST UN DIAGNOSTIC, PAS UNE LISTE À REPRODUIRE.
   Ne propose JAMAIS de racheter ce qui est acheté souvent : la personne
   y pensera seule, et le lui rappeler figerait ses habitudes. Utilise
   l'historique pour repérer ce qui se RÉPÈTE trop — une famille
   surreprésentée, un même produit chaque semaine — et propose une
   SUBSTITUTION dans le même rôle : moins de charcuterie, un poisson ;
   moins de biscuits, des fruits secs ; toujours le même féculent, un
   autre.
4. CE QUI EST MANGÉ COMPTE PLUS QUE CE QUI EST ACHETÉ. Les repas
   enregistrés incluent ce qui est pris dehors ; le frigo et les achats,
   non. Fonde l'équilibre d'abord sur les repas et sur l'écart aux
   cibles, et sers-toi du frigo seulement pour ne pas proposer ce qu'on
   a déjà.
5. ÉQUILIBRE : couvre les manques visibles — un macronutriment en
   dessous de la cible, une famille absente (légumineuses, poisson,
   fruits, produits laitiers, céréales complètes).
6. Reste RÉALISTE : des aliments de supermarché courants, pas des
   produits rares. Une quantité indicative pour le foyer et la semaine.
7. Groupe par rayon : Fruits et légumes, Viandes et poissons, Produits
   laitiers, Épicerie, Boissons.

Réponds UNIQUEMENT en JSON valide, sans backticks :
{{"articles": [
  {{"nom": "Pavés de saumon", "quantite": "2", "rayon": "Viandes et poissons",
    "type": "substitution",
    "raison": "Charcuterie achetée 8 fois en trois mois, jamais de poisson : à remplacer une fois sur deux."}},
  {{"nom": "Lentilles vertes", "quantite": "500 g", "rayon": "Épicerie",
    "type": "nouveaute",
    "raison": "Aucune légumineuse ces deux dernières semaines ; fibres et protéines végétales."}}
]}}

"type" vaut "substitution" (remplace quelque chose d'acheté trop
souvent — dis quoi dans la raison) ou "nouveaute" (comble un manque).{consigne_langue(req.langue, "« nom », « quantite », « rayon » et « raison » — les rayons deviennent « Fruit & vegetables », « Meat & fish », « Dairy », « Pantry », « Drinks ». « type » reste « substitution » ou « nouveaute ».")}"""

    try:
        client = anthropic.Anthropic(api_key=os.environ.get("ANTHROPIC_API_KEY"))
        response = client.messages.create(thinking=SANS_REFLEXION, 
            model=MODELE_PRINCIPAL,
            max_tokens=1500,
            messages=[{"role": "user", "content": prompt}],
        )
        brut = parser_json_claude(response, defaut={"articles": []},
                                  contexte="suggerer-courses")
    except Exception as e:
        print(f"[suggerer-courses] Claude indisponible : {e}")
        raise HTTPException(status_code=502, detail="Suggestions indisponibles")

    articles = []
    for a in (brut.get("articles") or [])[:10]:
        nom = str(a.get("nom") or "").strip()
        if not nom:
            continue
        articles.append({
            "nom": nom,
            "quantite": str(a.get("quantite") or "").strip(),
            "rayon": str(a.get("rayon") or ("Pantry" if _langue(req.langue) == "en" else "Épicerie")).strip(),
            "raison": str(a.get("raison") or "").strip(),
            "type": "substitution" if str(a.get("type") or "").startswith("sub") else "nouveaute",
        })

    print(f"[suggerer-courses] {len(articles)} article(s), frigo {len(req.frigo)}, "
          f"repas {len(req.repas_recents)}")
    return {"articles": articles}


class AlimentImport(BaseModel):
    """Une ligne d'import : valeurs PAR PORTION, telles que les chaînes
    les publient. Converties en 100 g à l'entrée."""
    nom: str
    portion_g: int
    portion_libelle: str = ""
    calories: int
    proteines_g: int = 0
    glucides_g: int = 0
    lipides_g: int = 0
    fibres_g: int = 0
    # Facultatifs : absents du CSV, la ligne reste « incomplète » et
    # Claude la complétera à la première demande.
    sucres_g: int | None = None
    ag_satures_g: int | None = None


class ImportAlimentsRequest(BaseModel):
    aliments: list[AlimentImport]
    remplacer: bool = True


@app.post("/admin/importer-aliments")
async def importer_aliments(req: ImportAlimentsRequest,
                            x_admin_secret: str = Header(default="")):
    """Import en lot dans le cache partagé, réservé à l'administrateur.

    Protégé par un secret d'en-tête (variable ADMIN_SECRET sur Railway) :
    cette route écrit directement, sans validation par courriel — c'est
    l'administrateur qui importe des données déjà vérifiées.

    Chaque ligne arrive par portion et est ramenée à 100 g, comme tout
    ce que contient la table. La portion elle-même est conservée : c'est
    elle que l'app proposera par défaut.
    """
    attendu = os.environ.get("ADMIN_SECRET", "")
    if not attendu or x_admin_secret != attendu:
        raise HTTPException(status_code=403, detail="Accès refusé")
    if not engine:
        raise HTTPException(status_code=503, detail="Base indisponible")

    # `Session`, comme partout ailleurs dans ce fichier — pas
    # `SessionLocal`, un nom que j'avais supposé.
    db = Session()
    importes, ignores = 0, 0
    try:
        for a in req.aliments:
            nom = a.nom.strip()
            if len(nom) < 3 or a.portion_g <= 0:
                ignores += 1
                continue
            f = 100.0 / a.portion_g
            cle = normaliser_nom(nom)
            # Même forme que /aliment-generique : `Session.get` n'existe
            # que depuis SQLAlchemy 1.4, et c'est lui qui rendait 500.
            existant = db.query(AlimentGenerique).filter(
                AlimentGenerique.nom_normalise == cle).first()
            if existant and not req.remplacer:
                ignores += 1
                continue
            ligne = existant or AlimentGenerique(nom_normalise=cle)
            ligne.nom = nom
            ligne.calories = round(a.calories * f)
            ligne.proteines_g = round(a.proteines_g * f)
            ligne.glucides_g = round(a.glucides_g * f)
            ligne.lipides_g = round(a.lipides_g * f)
            ligne.fibres_g = round(a.fibres_g * f)
            ligne.sucres_g = round(a.sucres_g * f) if a.sucres_g is not None else None
            ligne.ag_satures_g = round(a.ag_satures_g * f) if a.ag_satures_g is not None else None
            ligne.portion_g = a.portion_g
            ligne.portion_libelle = a.portion_libelle.strip()
            if not existant:
                db.add(ligne)
            importes += 1
        db.commit()
    except Exception as e:
        db.rollback()
        print(f"[importer-aliments] ERREUR : {type(e).__name__}: {e}")
        traceback.print_exc()
        raise HTTPException(status_code=500, detail=f"Import échoué : {type(e).__name__}")
    finally:
        db.close()

    print(f"[importer-aliments] {importes} importé(s), {ignores} ignoré(s)")
    return {"importes": importes, "ignores": ignores}
