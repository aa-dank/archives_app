"""Read-only CAAN search shared by the CAAN Search page."""

from sqlalchemy import or_

from archives_application.models import CAANModel


def find_exact_caan(value: str) -> CAANModel | None:
    """Resolve a CAAN value using the same exact match as the detail page."""
    return CAANModel.query.filter(CAANModel.caan == value).first()


def search_caans(query: str) -> list[dict[str, str]]:
    """Match every whitespace-separated term against CAAN metadata or aliases."""
    records = CAANModel.query
    for term in query.split():
        pattern = f"%{term}%"
        records = records.filter(or_(
            CAANModel.caan.ilike(pattern),
            CAANModel.name.ilike(pattern),
            CAANModel.description.ilike(pattern),
            CAANModel.aliases.ilike(pattern),
        ))
    results = records.order_by(CAANModel.caan.asc()).all()
    return [
        {
            "caan": row.caan,
            "name": row.name or "",
            "description": row.description or "",
            "aliases": row.aliases or "",
        }
        for row in results
    ]
