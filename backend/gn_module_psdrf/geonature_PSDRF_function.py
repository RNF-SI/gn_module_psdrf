from sqlalchemy import text

from geonature.utils.env import DB

# Les paramètres sont passés en chaînes, comme l'ancien formatage '{...}' :
# PostgreSQL convertit le littéral vers le type de la colonne (id_type entier,
# cd_nomenclature texte), quel que soit le type Python reçu.


def get_id_type_from_mnemonique(mnemonique_name):
    return DB.session.execute(
        text("""
            SELECT id_type
            FROM ref_nomenclatures.bib_nomenclatures_types
            WHERE mnemonique = :mnemonique
        """),
        {"mnemonique": str(mnemonique_name)},
    ).fetchone()[0]


def get_mnemonique_from_id(id_type):
    return DB.session.execute(
        text("""
            SELECT mnemonique
            FROM ref_nomenclatures.bib_nomenclatures_types
            WHERE id_type = :id_type
        """),
        {"id_type": str(id_type)},
    ).fetchone()[0]


def get_id_nomenclature_from_id_type_and_cd_nomenclature(id_type, cd_nomenclature):
    return DB.session.execute(
        text("""
            SELECT id_nomenclature
            FROM ref_nomenclatures.t_nomenclatures
            WHERE id_type = :id_type
            AND cd_nomenclature = :cd_nomenclature
        """),
        {"id_type": str(id_type), "cd_nomenclature": str(cd_nomenclature)},
    ).fetchone()[0]


def get_cd_nomenclature_from_id_type_and_id_nomenclature(id_type, id_nomenclature):
    return DB.session.execute(
        text("""
            SELECT cd_nomenclature
            FROM ref_nomenclatures.t_nomenclatures
            WHERE id_type = :id_type
            AND id_nomenclature = :id_nomenclature
        """),
        {"id_type": str(id_type), "id_nomenclature": str(id_nomenclature)},
    ).fetchone()[0]
