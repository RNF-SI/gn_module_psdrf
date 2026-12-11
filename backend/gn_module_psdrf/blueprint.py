from flask import Blueprint, request, make_response, send_file, send_from_directory, Response, jsonify, current_app, url_for, redirect
from sqlalchemy.orm import subqueryload, joinedload
from sqlalchemy.sql import func, distinct, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.sql.expression import false

from geoalchemy2.shape import to_shape, from_shape
from shapely.geometry import MultiPoint, Point
from shapely.geometry import shape as to_shape
from shapely.geometry import mapping as from_shape
import click
import json
import time
import uuid
import logging
import os
from datetime import datetime
from pathlib import Path


from geonature.utils.env import DB
from geonature.core.gn_permissions.decorators import login_required
# from geonature.utils.utilssqlalchemy import json_resp, get_geojson_feature

from geonature.core.users.models import CorRole
from pypnusershub.db.models import Organisme as BibOrganismes
from pypnusershub.db.models import User
from ref_geo.models import LiMunicipalities, LAreas, BibAreasTypes
from .models import TDispositifs, TPlacettes, TArbres, TCycles, \
    CorCyclesPlacettes, TArbresMesures, CorDispositifsRoles, TBmSup30, TBmSup30Mesures, BibEssences
from .data_verification import data_verification
from .data_integration import data_integration
from .psdrf_list_update import psdrf_list_update
from .disp_placette_liste import disp_placette_liste_add
# from .pr_psdrf_staging_functions.insert_or_update_disp_to_staging import insert_or_update_data
from .bddToExcel import bddToExcel
from .psdrf_py.etat_cycles import avertissements, etat_cycles
from .dendro3_exports import ouvrir_export, derniers_exports, suivi_dispositif, reprendre_archives, statistiques_exports, activite_terrain
from .completion import completion_dispositifs
from .schemas.cycles import ConciseCycleSchema
from .schemas.essences import EssenceSchema
from .tasks import test_celery, insert_or_update_data, fetch_dispositif_data, fetch_updated_data
from .helpers.parse_date import parse_iso_datetime

# Modèle standard GeoNature des applications mobiles : source unique de vérité
# pour la version et le chemin de l'APK de dendro3 (app_code = 'dendro3').
# On réutilise le modèle gn_commons sans dupliquer la donnée.
from geonature.core.gn_commons.models.base import TMobileApps



from utils_flask_sqla.response import json_resp
from utils_flask_sqla_geo.generic import get_geojson_feature

from geonature.utils.celery import celery_app
from celery.utils.log import get_task_logger

logger = get_task_logger(__name__)

blueprint = Blueprint('psdrf', __name__)

@blueprint.route('/test', methods=['GET', 'POST'])
def test():
    return 'It works (ça marche !)'


@blueprint.route('/dispositifs', methods=['GET'])
@json_resp
def get_disps():
    """
        Retourne tous les dispositifs avec leur géométrie.
        Ne renvoie que les dispositifs ayant des placettes enregistrées
        Paramètres :
            :limit: nombre de résultats
            :offset: décalage
            :shape: 'point' pour le centroïde des placettes, 'polygon' pour l'enveloppe des placettes
    """
    limit = int(request.args.get("limit", 500))
    page = int(request.args.get("offset", 0))
    shape = request.args.get("shape", "point")

    region = request.args.get("region")
    alluvial = request.args.get("alluvial")
    with_placettes = request.args.get("with_placettes")
    name_filter = request.args.get("name")
    try:
        status = int(request.args.get("status"))
    except ValueError:
        status = None

    query = DB.session.query(TDispositifs, func.max(TCycles.num_cycle).label("cycle")) \
        .outerjoin(TDispositifs.placettes) \
        .outerjoin(CorCyclesPlacettes) \
        .outerjoin(TCycles) \
        .group_by(TDispositifs) \
        .order_by(TDispositifs.name)

    if alluvial is not None and alluvial != '':
        if alluvial.lower() == 'true':
            alluvial = True
        elif alluvial.lower() == 'false':
            alluvial = False
        else:
            alluvial = None
        if alluvial is not None:
            query = query.filter(TDispositifs.alluvial == alluvial)

    if region and region != 'null':
        query = query.filter(TDispositifs.municipalities.any(LiMunicipalities.insee_reg == region))

    if status:
        query = query.filter(TDispositifs.areas.any(LAreas.id_type == status))

    # Filtre sur le nom du dispositif (recherche insensible à la casse)
    if name_filter and name_filter != '':
        query = query.filter(TDispositifs.name.ilike(f'%{name_filter}%'))

    # Filtre pour afficher/masquer les dispositifs sans placettes
    if with_placettes is not None and with_placettes != '':
        if with_placettes.lower() == 'true':
            # Afficher uniquement les dispositifs avec placettes
            query = query.having(func.count(TDispositifs.placettes) > 0)
        elif with_placettes.lower() == 'false':
            # Afficher uniquement les dispositifs sans placettes
            query = query.having(func.count(TDispositifs.placettes) == 0)
        # Si ni true ni false, on affiche tous les dispositifs

    total = query.count()
    pgs = query.offset(page * limit).limit(limit).all()
    items = []

    # rassemble les geom des placettes pour en former l'enveloppe
    for pg in pgs:
        pts = MultiPoint([to_shape(pl.geom_wgs84) for pl in pg.TDispositifs.placettes if pl.geom_wgs84 is not None])
        if shape == "point":
            geom = pts.centroid
        else:
            geom = pts.convex_hull
        if len(pts.geoms) > 0:
            ft = get_geojson_feature(from_shape(geom))
        else:
            ft = {'geometry': None}
        ft['properties'] = {
            'name': pg.TDispositifs.name,
            'id_dispositif': pg.TDispositifs.id_dispositif,
            'nb_placettes': len(pg.TDispositifs.placettes),
            'cycle': pg.cycle,
            'rights': {'C': False, 'R': True, 'U': False, 'V': True, 'E': False, 'D': False},
            'leaflet_popup': pg.TDispositifs.name
        }
        ft['id'] = pg.TDispositifs.id_dispositif
        items.append(ft)

    # TODO: check les droits

    data = {
        "total": total,
        "page": page,
        "total_filtered": total,
        "limit": limit,
        "items": {"type": "FeatureCollection", "features": items}
    }
    return data


@blueprint.route('/status_types', methods=['GET'])
@json_resp
def get_status_types():
    """ Renvoie les différents types d'organismes concernés """
    query = DB.session.query(BibAreasTypes).filter(
        TDispositifs.areas.any(LAreas.id_type == BibAreasTypes.id_type)
    ).order_by(BibAreasTypes.type_name)
    data = [{'id_type': pg.id_type, 'name': pg.type_name} for pg in query]
    return data


@blueprint.route('/dispositif/<int:id_dispositif>', methods=['GET'])
@json_resp
def get_dispositif(id_dispositif):
    disp = DB.session.query(TDispositifs) \
        .options(joinedload(TDispositifs.organisme)) \
        .filter(TDispositifs.id_dispositif == id_dispositif).one()
    organisme = None
    if disp.organisme:
        organisme = {
            "nom_organisme": disp.organisme.nom_organisme,
            "id_organisme": disp.organisme.id_organisme
        }
    return {
        "name": disp.name,
        "id": disp.id_dispositif,
        "organisme": organisme
        }


@blueprint.route('/saveDispositif', methods=['POST'])
@json_resp
def save_dispositif():
    data = request.get_json()
    id_dispositif = int(data.get("id"))
    if id_dispositif:
        disp = DB.session.query(TDispositifs).filter(TDispositifs.id_dispositif == id_dispositif).one()
        disp.name = data.get("name")
        disp.id_organisme = data.get("id_organisme")
        DB.session.commit()
        return {"success": True}
    return {"success": False, "message": "Id was not provided in data."}


@blueprint.route('/dispositif/<int:id_dispositif>/stats', methods=['GET'])
@json_resp
def dispositif_stats(id_dispositif):
    """ Renvoie les statistiques d'un dispositif pour production et staging """
    
    stats = {
        'production': {
            'nb_placettes': 0,
            'cycles': [],
            'dernier_cycle': None
        },
        'staging': {
            'nb_placettes': 0,
            'cycles': [],
            'dernier_cycle': None
        }
    }
    
    # Stats production
    query_prod = DB.session.query(func.count(distinct(TPlacettes.id_placette))) \
        .filter(TPlacettes.id_dispositif == id_dispositif)
    stats['production']['nb_placettes'] = query_prod.scalar() or 0
    
    # Cycles en production
    query_cycles_prod = DB.session.query(TCycles.num_cycle) \
        .join(CorCyclesPlacettes) \
        .join(TPlacettes) \
        .filter(TPlacettes.id_dispositif == id_dispositif) \
        .distinct() \
        .order_by(TCycles.num_cycle)
    cycles_prod = [c[0] for c in query_cycles_prod.all()]
    stats['production']['cycles'] = cycles_prod
    stats['production']['dernier_cycle'] = max(cycles_prod) if cycles_prod else None
    
    # Stats staging (si le schéma existe)
    try:
        # Requête SQL directe pour le schéma staging
        sql_staging = text("""
            SELECT COUNT(DISTINCT p.id_placette) as nb_placettes
            FROM pr_psdrf_staging.t_placettes p
            WHERE p.id_dispositif = :id_dispositif
        """)
        result_staging = DB.session.execute(sql_staging, {'id_dispositif': id_dispositif}).fetchone()
        stats['staging']['nb_placettes'] = result_staging[0] if result_staging else 0
        
        # Cycles en staging
        sql_cycles_staging = text("""
            SELECT DISTINCT c.num_cycle
            FROM pr_psdrf_staging.t_cycles c
            JOIN pr_psdrf_staging.cor_cycles_placettes cp ON c.id_cycle = cp.id_cycle
            JOIN pr_psdrf_staging.t_placettes p ON cp.id_placette = p.id_placette
            WHERE p.id_dispositif = :id_dispositif
            ORDER BY c.num_cycle
        """)
        cycles_staging = DB.session.execute(sql_cycles_staging, {'id_dispositif': id_dispositif}).fetchall()
        cycles_staging = [c[0] for c in cycles_staging]
        stats['staging']['cycles'] = cycles_staging
        stats['staging']['dernier_cycle'] = max(cycles_staging) if cycles_staging else None
        
    except Exception as e:
        # Si le schéma staging n'existe pas ou erreur
        pass
    
    return stats


_RELEVES_SQL = """
    SELECT c.num_cycle, p.id_placette_orig AS num_placette,
           cp.annee, cp.date_releve,
           (SELECT count(*)
              FROM {schema}.t_arbres a
              JOIN {schema}.t_arbres_mesures am ON am.id_arbre = a.id_arbre
             WHERE a.id_placette = p.id_placette
               AND am.id_cycle = c.id_cycle) AS nb_arbres
      FROM {schema}.cor_cycles_placettes cp
      JOIN {schema}.t_cycles c ON c.id_cycle = cp.id_cycle
      JOIN {schema}.t_placettes p ON p.id_placette = cp.id_placette
     WHERE p.id_dispositif = :id_dispositif
"""


def _releves_par_placette(schema, id_dispositif):
    """{(num_cycle, num_placette): relevé} pour un schéma (prod ou staging)."""
    rows = DB.session.execute(
        text(_RELEVES_SQL.format(schema=schema)), {'id_dispositif': id_dispositif}
    ).mappings().all()
    return {
        (r['num_cycle'], r['num_placette']): {
            'annee': r['annee'],
            'date_releve': r['date_releve'].isoformat() if r['date_releve'] else None,
            'nb_arbres': r['nb_arbres'],
        }
        for r in rows
    }


def _cle_tri_placette(num_placette):
    """Tri numérique des numéros de placette (stockés en texte), sinon alphabétique."""
    return (0, int(num_placette), '') if str(num_placette).isdigit() else (1, 0, str(num_placette))


@blueprint.route('/dispositif/<int:id_dispositif>/comparaison', methods=['GET'])
@json_resp
def dispositif_comparaison(id_dispositif):
    """Compare, cycle par cycle, les placettes relevées en production et en staging.

    Les deux schémas sont appariés sur (num_cycle, id_placette_orig) et non sur
    les identifiants internes. Statut de chaque placette :
    prod_seul, staging_seul, different (année ou nb d'arbres) ou identique.
    """
    prod = _releves_par_placette('pr_psdrf', id_dispositif)
    staging = _releves_par_placette('pr_psdrf_staging', id_dispositif)

    cycles = {}
    for cle in set(prod) | set(staging):
        num_cycle, num_placette = cle
        p, s = prod.get(cle), staging.get(cle)
        if p is None:
            statut = 'staging_seul'
        elif s is None:
            statut = 'prod_seul'
        elif (p['annee'], p['nb_arbres']) != (s['annee'], s['nb_arbres']):
            statut = 'different'
        else:
            statut = 'identique'
        cycles.setdefault(num_cycle, []).append({
            'num_placette': num_placette,
            'statut': statut,
            'production': p,
            'staging': s,
        })

    resultat = []
    for num_cycle in sorted(cycles):
        placettes = sorted(cycles[num_cycle], key=lambda x: _cle_tri_placette(x['num_placette']))
        compte = {k: 0 for k in ('prod_seul', 'staging_seul', 'different', 'identique')}
        for pl in placettes:
            compte[pl['statut']] += 1
        resultat.append({'num_cycle': num_cycle, 'compte': compte, 'placettes': placettes})
    return {'id_dispositif': id_dispositif, 'cycles': resultat}


@blueprint.route('/dispositif/<int:id_dispositif>/etat_cycles', methods=['GET'])
@json_resp
def dispositif_etat_cycles(id_dispositif):
    """État des cycles (annoncés / relevés en production / en staging) et
    avertissements pour une génération arrêtée au cycle ``?cycle=`` (défaut :
    dernier cycle ayant des relevés). Mêmes textes que ceux renvoyés après
    génération, cf. psdrf_py.etat_cycles."""
    etat = etat_cycles(id_dispositif, avec_staging=True)
    cycle = request.args.get('cycle', type=int) or etat['cycle_defaut']
    etat['avertissements'] = avertissements(etat, cycle)
    return etat


@blueprint.route('/dispositif/<int:id_dispositif>/dendro3', methods=['GET'])
@json_resp
def dispositif_dendro3(id_dispositif):
    """Suivi des remontées Dendro3 d'un dispositif : derniers exports et
    relevés terrain en staging, cf. dendro3_exports.suivi_dispositif."""
    return suivi_dispositif(id_dispositif)


@blueprint.route('/global_stats', methods=['GET'])
@json_resp
def global_stats():
    """ Renvoie des chiffres globaux séparés par cycle """

    data = { }
    query = DB.session.query(func.count('*')).select_from(TDispositifs) \
        .filter(TDispositifs.placettes.any())
    data['nb_dispositifs'] = query.scalar()

    query = DB.session.query(
        TCycles.num_cycle,
        func.count(CorCyclesPlacettes.id_placette),
        func.count(distinct(TCycles.id_dispositif))) \
        .join(CorCyclesPlacettes) \
        .group_by(TCycles.num_cycle)
    data['cycles'] = {pg[0]: {'nb_placettes': pg[1], 'nb_dispositifs': pg[2]} for pg in query.all()}

    query = DB.session.query(
        TCycles.num_cycle,
        func.count(TArbresMesures.id_arbre_mesure)) \
        .join(TArbresMesures) \
        .group_by(TCycles.num_cycle)
    for pg in query.all():
        data['cycles'][pg[0]]['nb_arbres'] = pg[1]
    data['nb_cycles'] = len(data['cycles'])

    return data



@blueprint.route('/placettes/<int:id_dispositif>', methods=['GET'])
@json_resp
def get_placettes(id_dispositif):
    limit = int(request.args.get("limit", 100))
    page = int(request.args.get("offset", 0))
    query = DB.session.query(TPlacettes).filter(TPlacettes.id_dispositif == id_dispositif).order_by(TPlacettes.id_placette)
    total = query.count()
    pgs = query.offset(page * limit).limit(limit).all()

    data = {
        "total": total,
        "total_filtered": total,
        "page": page,
        "limit": limit,
        "items": {"type": "FeatureCollection", "features": [pg.as_geofeature('geom_wgs84', 'id_placette') for pg in pgs]}
    }
    for ft in data["items"]["features"]:
        ft["properties"]["rights"] =  {'C': True, 'R': True, 'U': True, 'V': True, 'E': True, 'D': True}
        ft["id"] = ft["properties"]["id_placette"]

    return data


@blueprint.route('/arbres/<int:id_dispositif>', methods=['GET'])
@json_resp
def get_arbres(id_dispositif):
    """ Recherche tous les arbres d'un dispositif donné """
    pgs = DB.session.query(TArbres).filter(TArbres.placette.id_dispositif == id_dispositif).all()
    return [pg.as_dict() for pg in pgs]

@blueprint.route('/validation', methods=['POST'])
@json_resp
def psdrf_data_verification():
    data = request.get_json()
    return data_verification(data)

@blueprint.route('/shapeValidation', methods=['POST'])
def psdrf_data_verification_with_shape():
    default_name = "None"
    shape_file = request.files.get('file', default_name)
    data=json.loads(request.files.get('overrides', default_name).read())
    data_verification(data)
    return "good"

@blueprint.route('/integration', methods=['POST'])
@json_resp
def psdrf_data_integration():
    dispId = request.form.get('dispositifId')
    dispName = request.form.get('dispositifName')
    default_name = "None"
    data = json.loads(request.files.get('psdrfData', default_name).read())
    return data_integration(dispId, dispName, data)


@blueprint.route('/analysis/<int:id_dispositif>', methods=['GET'])
def psdrf_data_analysis(id_dispositif):

    isCarnetToDownload = request.args.get('isCarnetToDownload')
    carnetToDownloadParameters = {}
    if isCarnetToDownload:
        carnetToDownloadParameters['Answer_Radar']= request.args.get('Answer_Radar')
    else:
        carnetToDownloadParameters['Answer_Radar']=None
    # Cycle auquel arrêter les documents (défaut : dernier cycle ayant des relevés).
    carnetToDownloadParameters['Cycle'] = request.args.get('cycle')

    isPlanDesArbresToDownload = request.args.get('isPlanDesArbresToDownload')

    task = test_celery.delay(str(id_dispositif), isCarnetToDownload, isPlanDesArbresToDownload, carnetToDownloadParameters, None)
    # Return the task ID to the client
    return jsonify({'task_id': task.id})



@blueprint.route('/analysis/status/<task_id>', methods=['GET'])
def get_task_status(task_id):
    task_result = test_celery.AsyncResult(task_id)
    
    # raise Exception("Simulated task failure for debugging.")

    if task_result.state == 'PENDING':
        response = {'state': task_result.state, 'status': 'Task is pending'}
    elif task_result.state == 'FAILURE':
        # If the task failed, return the error message
        response = {
            'state': task_result.state,
            'status': str(task_result.info),  # info property contains exception raised by task
        }
    elif task_result.state == 'SUCCESS':
        result = task_result.result or {}
        response = {
            'state': task_result.state,
            'status': 'Task has finished',
            'avertissements': result.get('avertissements', []),
        }
    else:
        # For other states like RETRY, STARTED, etc.
        response = {'state': task_result.state, 'status': 'Task is currently being processed or has finished'}

    return jsonify(response)

@blueprint.route('/analysis/result/<task_id>', methods=['GET'])
def get_task_result(task_id):
    # Get the AsyncResult object for the task
    task = test_celery.AsyncResult(task_id)
    
    # Check if the task is finished
    if task.status == 'SUCCESS':
        file_info = task.result
        file_path = file_info["file_path"]
        print(file_path)
        print(file_info)
        file_name = file_info["file_name"]
        # Check if file exists and then send it
        if os.path.exists(file_path):
            with open(file_path, 'rb') as f:
                response = Response(f.read(), content_type='application/zip')
                response.headers["Content-Disposition"] = f"attachment; filename=\"{file_name}\""
                return response
        else:
            return jsonify({"error": "File not found"}), 404
    elif task.status == 'FAILURE':
        response = {
            "status": "error",
            "message": str(task.info),  # This should contain the error message
        }
        return jsonify(response), 500

        # return jsonify({"error": "Task failed", "reason": str(task.result)}), 500
    else:
        return jsonify({'status': 'Task not finished'}), 400




@blueprint.route('/dispositifsList', methods=['GET'])
@json_resp
def get_disp_list():
    """
        Retourne tous les dispositifs avec id et nom
    """
    query = DB.session.query(
        TDispositifs.id_dispositif, TDispositifs.name, TDispositifs.id_organisme, TDispositifs.alluvial, BibOrganismes.nom_organisme
        ).outerjoin(
            BibOrganismes, BibOrganismes.id_organisme == TDispositifs.id_organisme
        ).all() 
    data = [{'id_dispositif':disp.id_dispositif, 'alluvial': disp.alluvial, 'nom_dispositif': disp.name, "id_organisme": disp.id_organisme, "nom_organisme": disp.nom_organisme} for disp in query]
    return data

@blueprint.route('/groupList/<int:userId>', methods=['GET'])
@json_resp
def getUserGroups(userId):
    """
        Retourne tous les groupes pour un utilisateur ID
    """     
    query = DB.session.query(
        CorRole      
    ).filter(
        CorRole.id_role_utilisateur == userId
    ).all()
    data = [group.id_role_groupe for group in query]
    return data


@blueprint.route('/corDispositifRole', methods=['POST', 'PUT', 'DELETE'])
@json_resp
def add_cor_disp_role():
    data = request.get_json()
    if request.method == 'POST':
        new_cor_disp_role = CorDispositifsRoles(
            id_dispositif = data["dispositif"],
            id_role= data["utilisateur"],
        )
        try:
            DB.session.add(new_cor_disp_role)
            DB.session.commit()
            return {"success": "Ajout validé"}
        except SQLAlchemyError as e:
            error = str(e.__dict__['orig'])
            return error
    if request.method == 'PUT':
        dispRole = CorDispositifsRoles.query.filter_by(
            id_dispositif=data["dispositif"], 
            id_role=data["utilisateur"]
        ).first()
        dispRole.id_dispositif=""
        dispRole.id_role=""
        try:
            DB.session.commit()
            return {"success": "Ajout validé"}
        except SQLAlchemyError as e:
            error = str(e.__dict__['orig'])
            return error
    if request.method == 'DELETE':
        try:
            CorDispositifsRoles.query.filter_by(
                id_dispositif=data["id_dispositif"], 
                id_role=data["id_role"]
            ).delete()
            DB.session.commit()
            return {"success": "Suppression validés"}
        except SQLAlchemyError as e:
            error = str(e.__dict__['orig'])
            return error

@blueprint.route('/userDisps/<int:userId>', methods=['GET'])
@json_resp
def get_user_disps(userId):
    query = DB.session.query(CorDispositifsRoles).filter(
            CorDispositifsRoles.id_role == userId
        ).all()
    data = [disp.id_dispositif for disp in query]
    return data

@blueprint.route('/excelProdData/<int:dispId>', methods=['GET'])
@json_resp
def get_excel_prod_data(dispId):
    data = bddToExcel(dispId, database='production')
    return data

@blueprint.route('/excelStagingData/<int:dispId>', methods=['GET'])
@json_resp
def get_excel_staging_data(dispId):
    data = bddToExcel(dispId, database='staging')
    return data

@blueprint.route('/organisme', methods=['POST', 'PUT', 'DELETE'])
@json_resp
def postOrganisme():
    data = request.get_json()
    print(data)
    if request.method == 'POST':
        new_organisme = BibOrganismes(
            nom_organisme = data["newOrganisme"],
            adresse_organisme = data["adresseOrga"],
            cp_organisme = data["cpOrga"],
            ville_organisme = data["villeOrga"],
            tel_organisme = data["telOrga"],
            email_organisme = data["mailOrga"]
        )
        try:
            DB.session.add(new_organisme)
            DB.session.commit()
            return {"success": "Ajout validé"}
        except SQLAlchemyError as e:
            error = str(e.__dict__['orig'])
            return error
    if request.method == 'PUT':
        try:
            orga = BibOrganismes.query.filter_by(
                id_organisme = data["id_organisme"]
            ).first()
            orga.nom_organisme = data["newOrganisme"],
            orga.adresse_organisme = data["adresseOrga"],
            orga.cp_organisme = data["cpOrga"],
            orga.ville_organisme = data["villeOrga"],
            orga.tel_organisme = data["telOrga"],
            orga.email_organisme = data["mailOrga"]
            DB.session.commit()
            return {"success": "Ajout validé"}
        except SQLAlchemyError as e:
            error = str(e.__dict__['orig'])
            return error
    if request.method == 'DELETE':
        try:
            BibOrganismes.query.filter_by(
                id_organisme =data["id_organisme"]
            ).delete()
            DB.session.commit()
            return {"success": "Ajout validé"}
        except SQLAlchemyError as e:
            error = str(e.__dict__['orig'])
            return error

@blueprint.route('/listOrganism', methods=['GET'])
@json_resp
def get_list_organism():
    query = DB.session.query(BibOrganismes.id_organisme, BibOrganismes.nom_organisme, BibOrganismes.adresse_organisme, BibOrganismes.ville_organisme, BibOrganismes.cp_organisme, BibOrganismes.tel_organisme, BibOrganismes.email_organisme).all()
    data = [{'id':organisme.id_organisme, 'nom_organisme': organisme.nom_organisme, 'adresse_organisme': organisme.adresse_organisme, 'ville_organisme': organisme.ville_organisme, 'cp_organisme': organisme.cp_organisme, "telephone_organisme": organisme.tel_organisme, "email_organisme": organisme.email_organisme} for organisme in query]
    return data

@blueprint.route('/dispositif', methods=['POST', "DELETE", "PUT"])
@json_resp
def postDispositif():
    data = request.get_json()
    print(data)
    if request.method == 'POST':
        new_dispositif = TDispositifs(
            id_dispositif = data["idDispositif"],
            name = data["newDispositif"],
            id_organisme = data["dispOrganisme"],
            alluvial = data["alluvial"]
        )
        try:
            DB.session.add(new_dispositif)
            DB.session.commit()
            return {"success": "Ajout validé"}
        except SQLAlchemyError as e:
            error = str(e.__dict__['orig'])
            return error
    if request.method == 'DELETE':
        try:
            TDispositifs.query.filter_by(
                id_dispositif =data["id_dispositif"]
            ).delete()
            DB.session.commit()
            return {"success": "Ajout validé"}
        except SQLAlchemyError as e:
            error = str(e.__dict__['orig'])
            return error
    if request.method == 'PUT':
        try:
            disp = TDispositifs.query.filter_by(
                id_dispositif =data["id_dispositif"]
            ).first()
            disp.id_dispositif = data["idDispositif"],
            disp.name = data["newDispositif"],
            disp.id_organisme = data["dispOrganisme"],
            disp.alluvial = data["alluvial"]
            print(disp)
            DB.session.commit()
            return {"success": "Ajout validé"}
        except SQLAlchemyError as e:
            error = str(e.__dict__['orig'])
            return error





@blueprint.route('/corDispositifRole', methods=['GET'])
@json_resp
def get_corDispositifRole():
    query = DB.session.query(
        CorDispositifsRoles.id_dispositif, CorDispositifsRoles.id_role, TDispositifs.name, User.prenom_role, User.nom_role
    ).join(
        TDispositifs, TDispositifs.id_dispositif == CorDispositifsRoles.id_dispositif
    ).join(
        User, User.id_role == CorDispositifsRoles.id_role
    ).all()
    data = [{'id_utilisateur': userDisp.id_role, 'nom_utilisateur':userDisp.nom_role, 'prenom_utilisateur': userDisp.prenom_role, 'id_dispositif': userDisp.id_dispositif, 'nom_dispositif': userDisp.name} for userDisp in query]
    return data

@blueprint.route('/users', methods=['GET'])
@json_resp
def get_Users():
    """
        Retourne tous les utilisateurs (sans les groupes)
    """     
    query = DB.session.query(
        User.id_role, User.groupe, User.id_organisme, User.prenom_role, User.nom_role, User.email, User.identifiant, User.remarques, BibOrganismes.nom_organisme
    ).filter(
        User.groupe == False
    ).outerjoin(
        BibOrganismes, BibOrganismes.id_organisme == User.id_organisme
    ).all()
    data = [{'id_utilisateur': user.id_role, 'nom_utilisateur':user.nom_role, 'prenom_utilisateur': user.prenom_role, 'email_utilisateur': user.email, 'identifiant_utilisateur': user.identifiant, 'id_organisme': user.id_organisme, 'nom_organisme': user.nom_organisme, 'remarques_utilisateur': user.remarques} for user in query]
    print(data)
    return data


@blueprint.route('/groups', methods=['GET'])
@json_resp
def get_Groups():
    """
        Retourne tous les groupes (sans les utilisateurs)
    """     
    query = DB.session.query(
        User.id_role, User.groupe, User.prenom_role, User.nom_role, User.identifiant
    ).filter(
        User.groupe == True
    ).all()
    data = [{'id_utilisateur': user.id_role, 'nom_utilisateur':user.nom_role, 'prenom_utilisateur': user.prenom_role, 'identifiant_utilisateur': user.identifiant} for user in query]
    return data
    

@blueprint.route('/psdrfListe', methods=['POST'])
@json_resp
def psdrf_update_psdrf_liste():
    psdrfListe_file = request.files.get('file_upload', 'psdrfListe')
    update_code_ecologie = request.form.get('updateCodeEcologie', 'true').lower() == 'true'
    try:
        psdrf_list_update(psdrfListe_file, update_code_ecologie)
        return {"success": True, "message": "Les données administrateurs ont bien été mises à jour."}
    except Exception as e:
        logging.critical(e)
        return {"type": "bug", "msg": f"Erreur lors de la mise à jour de la PSDRF Liste : {e}"}, 500


@blueprint.route('/psdrfListe', methods=['GET'])
@login_required
def psdrf_download_psdrf_liste():
    """Renvoie le PsdrfListes.xlsx actuellement chargé sur cette instance.

    Permet de recopier le référentiel d'une instance à l'autre (prod → staging
    ou local) en le réimportant via le POST de cette même route. Connexion
    requise : l'onglet Referents contient des noms de personnes.
    """
    data_dir = Path(current_app.config["ROOT_PATH"]) / current_app.config.get("PSDRF_DATA_DIR", "media/psdrf/data")
    excel_file_path = data_dir / "PsdrfListes.xlsx"
    if not excel_file_path.is_file():
        return jsonify({"msg": "Aucun PsdrfListes n'a encore été chargé sur cette instance."}), 404
    date_maj = datetime.fromtimestamp(excel_file_path.stat().st_mtime).strftime("%Y%m%d")
    return send_file(
        excel_file_path,
        as_attachment=True,
        download_name=f"PsdrfListes_{date_maj}.xlsx",
    )


# add Placette List request
@blueprint.route('/disp_placette_liste', methods=['POST'])
@json_resp
def psdrf_update_disp_placette_liste():
    disp_placette_liste_file = request.files.get('file_upload', 'disp_placette_liste')
    try:
        result_message = disp_placette_liste_add(disp_placette_liste_file)
        return {"success": True, "message": result_message}
    except Exception as e:
        logging.critical(e)
        return {"type": "bug", "msg": f"Erreur lors de la mise à jour de la liste placettes : {e}"}, 500


# Fonctions pour l'application de saisir PSDRF

@blueprint.route('/user-dispositif-list/<int:userId>', methods=['GET'])
@json_resp
def get_user_dispositif_list(userId):
    query = DB.session.query(
        TDispositifs.id_dispositif, TDispositifs.name, TDispositifs.id_organisme, TDispositifs.alluvial, CorDispositifsRoles.id_role
    ).join(
        TDispositifs, TDispositifs.id_dispositif == CorDispositifsRoles.id_dispositif
    ).filter(
        CorDispositifsRoles.id_role == userId
    ).all()
    data = [{'id_dispositif': userDisp.id_dispositif, 'alluvial': userDisp.alluvial, 'name': userDisp.name, "id_organisme": userDisp.id_organisme} for userDisp in query]
    return data

@blueprint.route('/dispositif-complet/<int:id_dispositif>', methods=['GET'])
def get_dispositif_complet(id_dispositif):
    logger.info(f"Received request to start task for dispositif ID: {id_dispositif}")
    task = fetch_dispositif_data.delay(id_dispositif)
    logger.info(f"Task {task.id} started for dispositif ID: {id_dispositif}")
    return jsonify({'task_id': task.id}), 202


@blueprint.route('/dispositif-complet/status/<task_id>', methods=['GET'])
def get_dispositif_status(task_id):
    logger.info(f"Checking status of task ID: {task_id}")
    task = fetch_dispositif_data.AsyncResult(task_id)
    if task.state in ['PENDING', 'STARTED']:
        logger.debug(f"Task {task_id} is {task.state}")
        return jsonify({'state': task.state}), 202
    elif task.state == 'FAILURE':
        logger.error(f"Task {task_id} failed with error: {task.info}")
        return jsonify({'state': task.state, 'error': str(task.info)}), 500
    elif task.state == 'SUCCESS':
        logger.info(f"Task {task_id} completed successfully")
        return jsonify({'state': task.state}), 200


@blueprint.route('/dispositif-complet/result/<task_id>', methods=['GET'])
def get_dispositif_result(task_id):
    logger.info(f"Retrieving result for task ID: {task_id}")
    task = fetch_dispositif_data.AsyncResult(task_id)
    if task.status == 'SUCCESS':
        logger.info(f"Successfully retrieved result for task ID: {task_id}")
        return jsonify(task.result), 200
    elif task.status == 'FAILURE':
        logger.error(f"Retrieving result failed for task ID: {task_id}, Error: {task.info}")
        return jsonify({'error': str(task.info)}), 500
    else:
        logger.debug(f"Task {task_id} is still processing")
        return jsonify({'status': 'incomplete', 'message': 'Task is not finished yet.'}), 202



@blueprint.route('/dispositif-cycles/<int:id_dispositif>', methods=['GET'])
def get_dispositif_cycles(id_dispositif):
    query = DB.session.query(
        TCycles
    ).filter(
        TCycles.id_dispositif == id_dispositif
    ).all()
    schema = ConciseCycleSchema(many=True)
    Obj = schema.dump(query)
    return make_response(jsonify(Obj), 200)

@blueprint.route('/essences', methods=['GET'])
def get_essences():
    query = DB.session.query(
        BibEssences
    ).all()
    schema = EssenceSchema(many=True)
    Obj = schema.dump(query)
    return make_response(jsonify(Obj), 200)

@blueprint.route('/bib_nomenclatures_types', methods=['GET'])
def get_PSDRF_bib_nomenclatures():
    try:
        bib_nomenclatures_types = DB.session.execute(text("""
            SELECT *
            FROM ref_nomenclatures.bib_nomenclatures_types
            WHERE source = 'PSDRF';
            """
        )).fetchall()
        return bib_nomenclatures_types
    except Exception:
        raise

@blueprint.route('/t_nomenclatures', methods=['GET'])
def get_PSDRF_t_nomenclatures():
    try:
        t_nomenclatures = DB.session.execute(text("""
            SELECT *
            FROM ref_nomenclatures.t_nomenclatures
            WHERE source = 'PSDRF';
            """
        )).fetchall()
        return t_nomenclatures
    except Exception:
        raise


@blueprint.route('/export_dispositif_from_dendro3', methods=['POST'])
def export_dispositif():
    """
    Receives a dispositif entity as JSON and exports it to the database.
    Returns the number of added entities and that have updated
    """
    data = request.get_json()
    
    if not data:
        return {"success": False, "message": "No data provided."}, 400

    # Save the received JSON data to a file for debugging purposes
    try:
        save_json_data_for_debugging(data)
    except Exception as e:
        # Handle any errors that occur while saving the JSON file
        return {"success": False, "message": f"Failed to save JSON data: {str(e)}"}, 500

    # Identifiant de tâche fixé avant l'envoi : la ligne de journal existe
    # avant que le worker ne puisse la clore.
    task_id = str(uuid.uuid4())
    ouvrir_export(data, task_id)
    task = insert_or_update_data.apply_async(args=[data], task_id=task_id)

    return jsonify({'task_id': task.id}), 202

def save_json_data_for_debugging(data):
    """
    Saves the incoming JSON data to a file for debugging.
    The file is named using the dispositif ID and the current timestamp.
    """
    try:
        # Get the directory of the current script file
        current_dir = os.path.dirname(os.path.abspath(__file__))

        # Extract the dispositif ID from the data
        dispositif_id = str(data.get('id_dispositif', 'unknown_dispositif'))

        # Ensure the directory named after the dispositif ID exists within the current directory
        dispositif_dir = os.path.join(current_dir, 'debug_data', dispositif_id)
        os.makedirs(dispositif_dir, exist_ok=True)

        # Generate the filename using the current timestamp
        timestamp = datetime.now().strftime('%Y%m%d_%H%M%S')
        filename = f"{timestamp}.json"

        # Full path to save the file
        file_path = os.path.join(dispositif_dir, filename)

        # Save the JSON data to the file
        with open(file_path, 'w', encoding='utf-8') as json_file:
            json.dump(data, json_file, ensure_ascii=False, indent=4)

        print(f"Saved JSON data to {file_path}")

    except Exception as e:
        print(f"Failed to save JSON data for debugging: {e}")

@blueprint.cli.command('reprendre-archives-dendro3')
@click.option('--dossier', type=click.Path(exists=True, file_okay=False, path_type=Path),
              default=Path(__file__).parent / 'debug_data', show_default=True,
              help="Dossier des envois archivés par save_json_data_for_debugging.")
@click.option('--simulation', is_flag=True, help="Compte sans rien écrire.")
@click.option('--fuseau', default='UTC', show_default=True,
              help="Fuseau des horodatages des noms de fichiers (celui du processus gunicorn).")
def reprendre_archives_dendro3(dossier, simulation, fuseau):
    """Journalise les envois Dendro3 archivés (statut « archive »). Relançable :
    met à jour les lignes d'archive déjà créées."""
    bilan = reprendre_archives(dossier, simulation=simulation, fuseau=fuseau)
    suffixe = " (simulation : rien n'est écrit)" if simulation else ""
    click.echo(f"{bilan['ajoutes']} envois ajoutés, {bilan['mis_a_jour']} mis à jour, "
               f"{bilan['deja_journalises']} déjà journalisés en direct{suffixe}.")
    for ignore in bilan['ignores']:
        click.echo(f"Ignoré : {ignore}")


@blueprint.route('/dispositifs/completion', methods=['GET'])
@json_resp
def get_completion_dispositifs():
    """Complétion des dispositifs entre cycles : placettes du cycle précédent
    relevées au dernier (production, staging à part), arbres retrouvés."""
    return completion_dispositifs()


@blueprint.route('/dendro3/exports', methods=['GET'])
@json_resp
def get_dendro3_exports():
    """Derniers exports reçus depuis Dendro3, tous dispositifs confondus
    (page admin). ``?limit=`` (défaut 50, max 500)."""
    limit = min(request.args.get('limit', 50, type=int), 500)
    return derniers_exports(limit)


@blueprint.route('/dendro3/statistiques', methods=['GET'])
@json_resp
def get_dendro3_statistiques():
    """Agrégats du journal Dendro3 pour les graphiques de suivi (page admin ;
    fiche dispositif avec ``?id_dispositif=``)."""
    return statistiques_exports(request.args.get('id_dispositif', type=int))


@blueprint.route('/dendro3/activite-terrain', methods=['GET'])
@json_resp
def get_dendro3_activite_terrain():
    """Saisies Dendro3 par mois et par dispositif, d'après les horodatages des
    tablettes en staging (``?id_dispositif=`` pour un seul dispositif)."""
    return activite_terrain(request.args.get('id_dispositif', type=int))


@blueprint.route('/export_dispositif_from_dendro3/status/<task_id>', methods=['GET'])
def get_export_task_status(task_id):
    print('celery task status before')
    task = insert_or_update_data.AsyncResult(task_id)
    print(task_id)
    print(task.state)
    print(task)
    if task.state == 'PENDING':
        return jsonify({'state': task.state, 'status': 'Task is pending'}), 202
    elif task.state == 'FAILURE':
        error_info = str(task.info)  # Get more details about the failure
        print(f"Task failed due to: {error_info}") 
        return jsonify({'state': task.state, 'status': str(task.info)}), 500
    elif task.state == 'SUCCESS':
        return jsonify({'state': task.state, 'result': task.result}), 200
    else:
        return jsonify({'state': task.state, 'status': 'Task is in progress'}), 102  # 102 Processing


@blueprint.route('/export_dispositif_from_dendro3/result/<task_id>', methods=['GET'])
def get_export_task_result(task_id):
    print('celery task result before')
    task = insert_or_update_data.AsyncResult(task_id)
    print(task.state)
    # Check if the task is finished
    if task.status == 'SUCCESS':
        export_results = task.result  # This is expected to be a dictionary
        
        # Return the results as JSON
        return jsonify({
            "status": "success",
            "data": export_results
        }), 200

    elif task.status == 'FAILURE':
        # Return the failure reason
        response = {
            "status": "error",
            "message": str(task.info),  # This should contain the error message
        }
        return jsonify(response), 500

    else:
        # If the task is not finished yet
        return jsonify({
            "status": "incomplete",
            "message": "Task is not finished yet."
        }), 202



@blueprint.route('/dispositif-synchronisation/<int:dispId>', methods=['GET'])
def initiate_sync(dispId):
    """
    Initiates an asynchronous task to fetch updated data for a given dispositif.
    """
    last_sync_str = request.args.get('last_sync')
    if not last_sync_str:
        return jsonify({'success': False, 'message': 'Last sync timestamp required'}), 400
    

    try:
        print(last_sync_str)
        last_sync_date = parse_iso_datetime(last_sync_str)
        print(f"Parsed date: {last_sync_date}")
    except ValueError:
        return jsonify({'success': False, 'message': 'Invalid date format'}), 400

    print('Celery task before')
    print(last_sync_date)
    task = fetch_updated_data.delay(dispId, last_sync_date)
    print('Celery task after')
    print(task.id)
    return jsonify({'task_id': task.id}), 202



@blueprint.route('/dispositif-synchronisation/status/<task_id>', methods=['GET'])
def get_sync_task_status(task_id):
    """
    Returns the current status of the synchronization task.
    """
    task = fetch_updated_data.AsyncResult(task_id)
    print(task.state)
    if task.state == 'PENDING':
        return jsonify({'state': task.state, 'status': 'Task is pending'}), 202
    elif task.state == 'FAILURE':
        error_info = str(task.info)  # Detailed error info
        return jsonify({'state': task.state, 'status': error_info}), 500
    elif task.state == 'SUCCESS':
        return jsonify({'state': task.state, 'result': task.result}), 200
    else:
        return jsonify({'state': task.state, 'status': 'Task is in progress'}), 102


@blueprint.route('/dispositif-synchronisation/result/<task_id>', methods=['GET'])
def get_sync_task_result(task_id):
    """
    Fetches the result of the synchronization task.
    """
    task = fetch_updated_data.AsyncResult(task_id)
    if task.status == 'SUCCESS':
        sync_results = task.result  # This should be a dictionary
        return jsonify({'status': 'success', 'data': sync_results}), 200
    elif task.status == 'FAILURE':
        return jsonify({'status': 'error', 'message': str(task.info)}), 500
    else:
        return jsonify({'status': 'incomplete', 'message': 'Task is not finished yet.'}), 202



# @blueprint.route('/arbres/<int:id_dispositif>', methods=['GET'])
# @json_resp
# def get_arbres(id_dispositif):
#     """ Recherche tous les arbres d'un dispositif donné """
#     pgs = DB.session.query(TArbres).filter(TArbres.placette.id_dispositif == id_dispositif).all()
#     return [pg.as_dict() for pg in pgs]

# @blueprint.route('/dendro_apk', methods=['GET'])
# def get_dendro_apk():
#     try:
#         print('apk')
#         print(os.getcwd())
#         base_dir = os.path.dirname(os.path.abspath(__file__))
#         outFilePath = os.path.join(base_dir, 'apk/app-release.apk')
#         # backend/gn_module_psdrf/apk/app-release.apk
#         # return send_file('dendro.apk', as_attachment=True)
#         return send_file(outFilePath, as_attachment=True) 
#     except Exception as e:
#         print(e)
#         return jsonify({"error": "File not found"}), 404
    
DENDRO3_APP_CODE = 'dendro3'


def _build_apk_url(mobile_app):
    """URL téléchargeable de l'APK pour une ligne t_mobile_apps.

    Réplique la logique de la route standard gn_commons : préfixe "mobile/"
    devant relative_path_apk, puis URL absolue servie par l'endpoint média
    GeoNature ({MEDIA_URL}/mobile/...). Aucune copie du binaire : on pointe
    vers le même fichier média que la route standard.
    """
    if mobile_app.url_apk:
        # URL absolue renseignée en base (ex. APK hébergé en externe)
        return mobile_app.url_apk
    if mobile_app.relative_path_apk:
        relative_apk_path = os.path.join('mobile', mobile_app.relative_path_apk)
        return url_for('media', filename=relative_apk_path, _external=True)
    return None


def _read_version_name(app_code):
    """version_name (ex. '1.0.2') depuis {MEDIA_FOLDER}/mobile/<app_code>/settings.json.

    La table t_mobile_apps n'a pas de colonne version_name ; on la lit dans le
    settings.json déjà servi par la route standard gn_commons. Retourne None si
    absent (champ purement informatif, la décision de MAJ repose sur version_code).
    """
    settings_path = os.path.join(
        current_app.config['MEDIA_FOLDER'], 'mobile', app_code.lower(), 'settings.json'
    )
    try:
        with open(settings_path) as f:
            return json.load(f).get('version_name')
    except (OSError, ValueError):
        return None


@blueprint.route('/mobile-app', methods=['GET'])
@json_resp
def get_mobile_app():
    """Contrat de mise à jour de l'application mobile dendro3.

    Lit la ligne gn_commons.t_mobile_apps où app_code = 'dendro3' (source
    unique de vérité, partagée avec la route standard /gn_commons/t_mobile_apps)
    et renvoie un JSON simple consommable directement par le client Flutter :
        { app_code, package, version_code, apk_url }
    Route publique, cohérente avec les autres routes /psdrf/*.
    """
    mobile_app = DB.session.scalars(
        DB.select(TMobileApps).where(TMobileApps.app_code == DENDRO3_APP_CODE)
    ).first()

    if mobile_app is None:
        return {"error": "dendro3 not registered in gn_commons.t_mobile_apps"}, 404

    return {
        "app_code": mobile_app.app_code,
        "package": mobile_app.package,
        "version_code": mobile_app.version_code,
        "version_name": _read_version_name(mobile_app.app_code),
        "apk_url": _build_apk_url(mobile_app),
    }


@blueprint.route('/dendro_apk', methods=['GET'])
def get_dendro_apk():
    """Téléchargement direct de l'APK dendro3.

    Redirige vers le fichier média servi par GeoNature (même binaire que la
    route standard). Pas de duplication : le fichier n'existe qu'une fois sous
    {MEDIA_FOLDER}/mobile/dendro3/. Conserve la rétro-compatibilité de l'URL
    /psdrf/dendro_apk déjà utilisée côté client.
    """
    mobile_app = DB.session.scalars(
        DB.select(TMobileApps).where(TMobileApps.app_code == DENDRO3_APP_CODE)
    ).first()

    apk_url = _build_apk_url(mobile_app) if mobile_app else None
    if apk_url is None:
        return jsonify({"error": "APK not found"}), 404
    return redirect(apk_url)