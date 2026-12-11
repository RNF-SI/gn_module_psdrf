"""
Adaptateur BDD GeoNature → dossier « campagne » du pipeline PermPSDRF4py.

Remplace l'étape d'import Excel (``psdrf_xls2data`` / ``psdrf_codes``) du pipeline
autonome : on lit le schéma ``pr_psdrf`` de PostgreSQL et on écrit les deux pickles
d'entrée attendus par les calculs (``psdrfDonneesBrutes.pkl`` + ``psdrfCodes.pkl``)
dans un dossier campagne conforme ``out/{disp}-{slug}/Campagne{annee}/``.

Les requêtes et le mapping de colonnes reprennent ceux de l'ancienne chaîne rpy2
(``data_analysis.formatBdd2RData``), seule la sortie change (DataFrames pandas au
lieu de data.frames R). Le pré-traitement de parité (booléens ``t``/``f``,
``NumPlac`` en chaîne, ``Type`` vide → ``None``, nomenclatures durete/écorce
id→cd) est indispensable pour que les calculs Python reproduisent le R.

Décision projet : les référentiels (``codes``) proviennent de PsdrfListes
(``PSDRF_DATA_DIR``), comme l'ancien ``psdrf_Codes.R`` — pas de la BDD (les tables
Cat/Tarifs/EssReg y sont vides).
"""

from __future__ import annotations

import shutil
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

import pandas as pd
import sqlalchemy as sa
from geonature.utils.env import DB

# Déclenche le bootstrap (sys.path vers le sous-module + backend matplotlib).
from . import SUBMODULE_ROOT  # noqa: F401

from python.script.campagne_paths import (  # noqa: E402
    campagne_dir_name,
    campagne_year_rule_c,
    disp_dir_slug,
    ensure_campagne_layout,
)
from python.script.io_paths import psdrf_listes_path  # noqa: E402
from python.script.io_storage import (  # noqa: E402
    codes_pickle_path,
    load_pickle,
    save_psdrf_codes,
    save_psdrf_donnees_brutes,
)
from python.script.psdrf_codes import psdrf_codes  # noqa: E402
from python.script.psdrf_xls2data import build_id_arbres  # noqa: E402

from ..geonature_PSDRF_function import (  # noqa: E402
    get_cd_nomenclature_from_id_type_and_id_nomenclature,
    get_id_type_from_mnemonique,
)
from ..models import (  # noqa: E402
    CorCyclesPlacettes,
    TArbres,
    TArbresMesures,
    TBmSup30,
    TBmSup30Mesures,
    TCycles,
    TPlacettes,
    TRegenerations,
    TReperes,
    TTransects,
)
from .etat_cycles import avertissements, etat_cycles  # noqa: E402
from .transforms import (  # noqa: E402
    apply_bool_cols,
    convert_stades,
    empty_numeric_to_float,
    empty_to_none,
    normalize_placettes,
)

logger = logging.getLogger(__name__)


@dataclass
class CampagneRefs:
    """Pointeurs vers la campagne générée et ses métadonnées."""

    campagne_dir: Path
    num_disp: int
    last_cycle: int
    disp_slug: str
    avertissements: list[str] = field(default_factory=list)


def _frame(query, columns: list[str]) -> pd.DataFrame:
    """Exécute ``query`` et nomme ses colonnes ; les colonnes numériques en base
    restées entièrement vides passent en float64 (cf. ``empty_numeric_to_float``)."""
    df = pd.DataFrame(query.all(), columns=columns)
    numeric = [
        col for col, desc in zip(columns, query.column_descriptions)
        if isinstance(desc["type"], (sa.Integer, sa.Numeric))
    ]
    return empty_numeric_to_float(df, numeric)


def _build_donnees_brutes(disp_id: int) -> dict:
    """Construit le dict des tables d'inventaire (équivalent psdrfDonneesBrutes)."""
    session = DB.session
    id_type_durete = get_id_type_from_mnemonique("PSDRF_DURETE")
    id_type_ecorce = get_id_type_from_mnemonique("PSDRF_ECORCE")

    def _stade_durete(v):
        return get_cd_nomenclature_from_id_type_and_id_nomenclature(id_type_durete, v)

    def _stade_ecorce(v):
        return get_cd_nomenclature_from_id_type_and_id_nomenclature(id_type_ecorce, v)

    # --- Arbres ---
    arbres_query = (
        session.query(
            TPlacettes.id_dispositif, TPlacettes.id_placette_orig,
            TArbres.id_arbre_orig, TArbres.code_essence, TArbres.azimut,
            TArbres.distance, TArbres.taillis,
            TArbresMesures.diametre1, TArbresMesures.diametre2,
            TArbresMesures.type, TArbresMesures.hauteur_totale,
            TArbresMesures.stade_durete, TArbresMesures.stade_ecorce,
            TArbresMesures.coupe, TArbresMesures.limite,
            TArbresMesures.code_ecolo, TArbresMesures.ref_code_ecolo,
            TArbresMesures.id_nomenclature_code_sanitaire, TArbresMesures.hauteur_branche,
            TArbresMesures.ratio_hauteur,
            TArbresMesures.observation, TCycles.num_cycle,
        )
        .filter(TPlacettes.id_dispositif == disp_id)
        .join(TArbres, TArbres.id_placette == TPlacettes.id_placette)
        .join(TArbresMesures)
        .join(TCycles, TCycles.id_cycle == TArbresMesures.id_cycle)
    )
    arbres = _frame(arbres_query, [
        "NumDisp", "NumPlac", "NumArbre", "Essence", "Azimut", "Dist", "Taillis",
        "Diam1", "Diam2", "Type", "Haut", "StadeD", "StadeE", "Coupe", "Limite",
        "CodeEcolo", "Ref_CodeEcolo", "CodeSanit", "HautV", "RatioHaut",
        "Observation", "Cycle",
    ])
    arbres = convert_stades(arbres, _stade_durete, _stade_ecorce)
    arbres = apply_bool_cols(arbres, "Arbres")
    if "Type" in arbres.columns:
        arbres["Type"] = arbres["Type"].map(empty_to_none)

    # --- BMSsup30 ---
    bms_query = (
        session.query(
            TPlacettes.id_dispositif, TPlacettes.id_placette_orig,
            TBmSup30.id_bm_sup_30_orig, TBmSup30.id_arbre, TCycles.num_cycle,
            TBmSup30.code_essence, TBmSup30.azimut, TBmSup30.distance,
            TBmSup30Mesures.diametre_ini, TBmSup30Mesures.diametre_med,
            TBmSup30Mesures.diametre_fin, TBmSup30Mesures.longueur,
            TBmSup30Mesures.contact, TBmSup30Mesures.chablis,
            TBmSup30Mesures.stade_durete, TBmSup30Mesures.stade_ecorce,
            TBmSup30Mesures.observation, TBmSup30Mesures.diametre_130,
            TBmSup30.azimut_souche, TBmSup30.distance_souche,
            TBmSup30Mesures.ratio_hauteur, TBmSup30.orientation,
        )
        .filter(TPlacettes.id_dispositif == disp_id)
        .join(TBmSup30, TBmSup30.id_placette == TPlacettes.id_placette)
        .join(TBmSup30Mesures)
        .join(TCycles, TCycles.id_cycle == TBmSup30Mesures.id_cycle)
    )
    bms = _frame(bms_query, [
        "NumDisp", "NumPlac", "Id", "NumArbre", "Cycle", "Essence", "Azimut",
        "Dist", "DiamIni", "DiamMed", "DiamFin", "Longueur", "Contact", "Chablis",
        "StadeD", "StadeE", "Observation", "Diam130", "AzimutS", "DistS",
        "RatioHaut", "Orientation",
    ])
    bms = convert_stades(bms, _stade_durete, _stade_ecorce)
    bms = apply_bool_cols(bms, "BMSsup30")

    # --- Placettes ---
    placettes_query = (
        session.query(
            TPlacettes.id_dispositif, TPlacettes.id_placette_orig, TPlacettes.strate,
            TPlacettes.poids_placette, TPlacettes.pente, TPlacettes.correction_pente,
            TPlacettes.exposition, TPlacettes.habitat, TPlacettes.precision_gps,
            TPlacettes.station, TPlacettes.typologie, TPlacettes.groupe,
            TPlacettes.groupe1, TPlacettes.groupe2, TPlacettes.ref_habitat,
            TPlacettes.precision_habitat, TPlacettes.ref_station, TPlacettes.ref_typologie,
            TPlacettes.descriptif_groupe, TPlacettes.descriptif_groupe1,
            TPlacettes.descriptif_groupe2, TPlacettes.cheminement,
            CorCyclesPlacettes.date_intervention, CorCyclesPlacettes.nature_intervention,
            CorCyclesPlacettes.gestion_placette, TCycles.num_cycle,
        )
        .filter(TPlacettes.id_dispositif == disp_id)
        .join(CorCyclesPlacettes, CorCyclesPlacettes.id_placette == TPlacettes.id_placette)
        .join(TCycles, TCycles.id_cycle == CorCyclesPlacettes.id_cycle)
    )
    placettes = _frame(placettes_query, [
        "NumDisp", "NumPlac", "Strate", "PoidsPlacette", "Pente", "CorrectionPente",
        "Exposition", "Habitat", "PrecisionGPS", "Station", "Typologie", "Groupe",
        "Groupe1", "Groupe2", "Ref_Habitat", "Precision_Habitat", "Ref_Station",
        "Ref_Typologie", "Descriptif_Groupe", "Descriptif_Groupe1",
        "Descriptif_Groupe2", "Cheminement", "Date_Intervention",
        "Nature_Intervention", "Gestion", "Cycle",
    ])
    placettes = normalize_placettes(placettes)

    # --- Régénérations ---
    reges_query = (
        session.query(
            TPlacettes.id_dispositif, TPlacettes.id_placette_orig,
            TRegenerations.sous_placette, TCycles.num_cycle, TRegenerations.code_essence,
            TRegenerations.recouvrement, TRegenerations.classe1, TRegenerations.classe2,
            TRegenerations.classe3, TRegenerations.taillis, TRegenerations.abroutissement,
            TRegenerations.observation,
        )
        .filter(TPlacettes.id_dispositif == disp_id)
        .join(CorCyclesPlacettes, CorCyclesPlacettes.id_placette == TPlacettes.id_placette)
        .join(TCycles, TCycles.id_cycle == CorCyclesPlacettes.id_cycle)
        .join(TRegenerations, TRegenerations.id_cycle_placette == CorCyclesPlacettes.id_cycle_placette)
    )
    reges = _frame(reges_query, [
        "NumDisp", "NumPlac", "SsPlac", "Cycle", "Essence", "Recouv",
        "Class1", "Class2", "Class3", "Taillis", "Abroutis", "Observation",
    ])
    reges = apply_bool_cols(reges, "Reges")

    # --- Transects ---
    transects_query = (
        session.query(
            TPlacettes.id_dispositif, TPlacettes.id_placette_orig,
            TTransects.id_transect_orig, TCycles.num_cycle, TTransects.ref_transect,
            TTransects.code_essence, TTransects.distance, TTransects.diametre,
            TTransects.angle, TTransects.contact, TTransects.chablis,
            TTransects.stade_durete, TTransects.stade_ecorce, TTransects.observation,
        )
        .filter(TPlacettes.id_dispositif == disp_id)
        .join(CorCyclesPlacettes, CorCyclesPlacettes.id_placette == TPlacettes.id_placette)
        .join(TCycles, TCycles.id_cycle == CorCyclesPlacettes.id_cycle)
        .join(TTransects, TTransects.id_cycle_placette == CorCyclesPlacettes.id_cycle_placette)
    )
    transect = _frame(transects_query, [
        "NumDisp", "NumPlac", "Id", "Cycle", "Transect", "Essence", "Dist",
        "Diam", "Angle", "Contact", "Chablis", "StadeD", "StadeE", "Observation",
    ])
    transect = convert_stades(transect, _stade_durete, _stade_ecorce)
    transect = apply_bool_cols(transect, "Transect")

    # --- Repères ---
    reperes_query = (
        session.query(
            TPlacettes.id_dispositif, TPlacettes.id_placette_orig, TReperes.azimut,
            TReperes.distance, TReperes.diametre, TReperes.repere, TReperes.observation,
        )
        .filter(TPlacettes.id_dispositif == disp_id)
        .join(TReperes, TReperes.id_placette == TPlacettes.id_placette)
    )
    reperes = _frame(reperes_query, [
        "NumDisp", "NumPlac", "Azimut", "Dist", "Diam", "Repere", "Observation",
    ])

    # --- Cycles (par placette : Annee/Coeff/DiamLim) ---
    cycles_query = (
        session.query(
            TPlacettes.id_dispositif, TPlacettes.id_placette_orig,
            CorCyclesPlacettes.annee, TCycles.num_cycle, CorCyclesPlacettes.coeff,
            CorCyclesPlacettes.diam_lim,
        )
        .filter(TPlacettes.id_dispositif == disp_id)
        .join(CorCyclesPlacettes, CorCyclesPlacettes.id_placette == TPlacettes.id_placette)
        .join(TCycles, TCycles.id_cycle == CorCyclesPlacettes.id_cycle)
    )
    cycles = _frame(cycles_query, [
        "NumDisp", "NumPlac", "Annee", "Cycle", "Coeff", "DiamLim",
    ])

    # --- Normalisations communes (parité _coerce_stacked) ---
    for df in (arbres, bms, placettes, reges, transect, reperes, cycles):
        if "NumPlac" in df.columns and not df.empty:
            df["NumPlac"] = df["NumPlac"].astype(str)

    pcqm = pd.DataFrame(columns=["NumDisp", "NumPlac", "Cycle", "Quart"])

    # --- IdArbres / ValArbres (identité inter-cycles) ---
    if not arbres.empty:
        id_arbres, val_arbres = build_id_arbres(arbres)
    else:
        id_arbres, val_arbres = (
            pd.DataFrame(columns=["NumDisp", "NumPlac", "NumArbre", "Essence", "Azimut", "Dist", "IdArbre", "IdArbreLocal"]),
            pd.DataFrame(),
        )

    return {
        "Placettes": placettes,
        "IdArbres": id_arbres,
        "ValArbres": val_arbres,
        "PCQM": pcqm,
        "Reges": reges,
        "Transect": transect,
        "BMSsup30": bms,
        "Reperes": reperes,
        "Cycles": cycles,
    }


def _load_codes(data_dir: Path) -> dict:
    """
    Charge le référentiel ``codes`` depuis PsdrfListes (décision projet).

    Priorité au pickle global ``{data_dir}/tables/psdrfCodes.pkl`` (produit à
    l'upload ``/psdrfListe``) ; sinon (re)génère depuis ``PsdrfListes.xlsx``.
    """
    global_pkl = codes_pickle_path(data_dir)
    if global_pkl.is_file():
        return load_pickle(global_pkl)
    xlsx = psdrf_listes_path(data_dir)
    if not xlsx.is_file():
        raise FileNotFoundError(
            f"Référentiel introuvable : ni {global_pkl} ni PsdrfListes.xlsx sous {data_dir}. "
            "Charger d'abord PsdrfListes via /psdrfListe."
        )
    return psdrf_codes(data_dir, xlsx)


def _cycles_releves(donnees: dict) -> list[int]:
    """Cycles ayant au moins un relevé daté (Année renseignée) dans les données."""
    cycles = donnees.get("Cycles")
    if cycles is None or cycles.empty:
        return []
    return sorted(
        int(c)
        for c in pd.to_numeric(
            cycles.loc[cycles["Annee"].notna(), "Cycle"], errors="coerce"
        )
        .dropna()
        .unique()
    )


def _check_donnees_non_vides(disp_id: int, donnees: dict) -> None:
    """Refuse tôt un dispositif inexploitable, avec un message actionnable.

    Sans ces contrôles, le problème ne se manifeste que plus loin sous la forme
    d'un « Cycles introuvable pour déduire l'année campagne » ou d'un
    « Aucune Annee pour NumDisp=… », qui laissent penser à un problème de
    référentiel alors que ce sont les données du dispositif qui manquent.
    """
    placettes = donnees.get("Placettes")
    if placettes is None or placettes.empty:
        raise ValueError(
            f"Le dispositif {disp_id} ne contient aucune placette en base : "
            "le carnet ne peut pas être généré. Réimportez les données du "
            "dispositif depuis la page « Import de données » avant de relancer "
            "l'analyse."
        )

    cycles = donnees.get("Cycles")
    if cycles is None or cycles.empty:
        raise ValueError(
            f"Le dispositif {disp_id} a des placettes mais aucun relevé "
            "(association cycle/placette) en base : le carnet ne peut pas être "
            "généré. Réimportez les données du dispositif."
        )

    if not _cycles_releves(donnees):
        raise ValueError(
            f"Le dispositif {disp_id} n'a aucun relevé daté en base : la colonne "
            "« Année » de l'onglet Cycles est vide pour tous les cycles. "
            "Complétez-la puis réimportez les données."
        )


def _limiter_au_cycle(donnees: dict, cycle: int) -> dict:
    """Ne garde que les cycles 1 à ``cycle`` dans toutes les tables qui en portent un.

    Le pipeline prend pour cycle de référence le plus grand cycle présent dans
    les données : couper ici suffit à produire un carnet ou un plan « au cycle N ».
    """
    limitees = {}
    for nom, table in donnees.items():
        if isinstance(table, pd.DataFrame) and "Cycle" in table.columns:
            num_cycle = pd.to_numeric(table["Cycle"], errors="coerce")
            table = table[num_cycle.isna() | (num_cycle <= cycle)]
        limitees[nom] = table
    return limitees


def build_campagne_from_db(
    disp_id: int,
    *,
    base_dir: Path,
    data_dir: Path,
    cycle: Optional[int] = None,
) -> CampagneRefs:
    """
    Construit un dossier campagne complet (pickles codes + données brutes) à partir
    de la BDD, prêt à être consommé par psdrf_calculs / psdrf_edit_carnet.

    Parameters
    ----------
    disp_id
        Identifiant de dispositif (== NumDisp côté pipeline).
    base_dir
        Racine de travail (ex. ``{PSDRF_EXPORT_DIR}/disp-{id}-{task_id}``) ;
        joue le rôle de ``PROJECT_ROOT`` pour la convention ``out/...``.
    data_dir
        Répertoire des référentiels web (``PSDRF_DATA_DIR``) contenant PsdrfListes.
    cycle
        Cycle auquel arrêter les documents (données des cycles 1 à ``cycle``).
        Par défaut, le dernier cycle ayant des relevés — et non le dernier cycle
        annoncé par PsdrfListes, qui peut ne pas encore être inventorié.
    """
    base_dir = Path(base_dir)
    data_dir = Path(data_dir)

    donnees = _build_donnees_brutes(disp_id)
    _check_donnees_non_vides(disp_id, donnees)
    disponibles = _cycles_releves(donnees)
    if cycle is None:
        cycle = disponibles[-1]
    elif cycle not in disponibles:
        raise ValueError(
            f"Le cycle {cycle} du dispositif {disp_id} n'a aucun relevé daté en "
            f"production ; cycles disponibles : {disponibles}."
        )
    donnees = _limiter_au_cycle(donnees, cycle)
    messages = avertissements(etat_cycles(disp_id, avec_staging=True), cycle)
    for message in messages:
        logger.warning("[PSDRF] disp=%s : %s", disp_id, message)
    codes = _load_codes(data_dir)

    year = campagne_year_rule_c(donnees, disp_id, cycle)
    slug = disp_dir_slug(disp_id, codes)
    if "-" not in slug:  # garantir le séparateur attendu par les détections internes
        slug = f"{disp_id}-disp"
    campagne = base_dir / "out" / slug / campagne_dir_name(year)
    ensure_campagne_layout(
        campagne, num_disp=disp_id, cycle=cycle, year=year, disp_slug=slug
    )

    save_psdrf_donnees_brutes(campagne, donnees)
    save_psdrf_codes(campagne, codes)

    return CampagneRefs(
        campagne_dir=campagne,
        num_disp=disp_id,
        last_cycle=cycle,
        disp_slug=slug,
        avertissements=messages,
    )
