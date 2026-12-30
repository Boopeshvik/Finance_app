from fastapi import APIRouter, Depends
from sqlalchemy.orm import Session
from sqlalchemy import func

from database import get_db
from models.asset import Asset
from models.liability import Liability
from models.investment import Investment
from models.user import User
from routers.auth import get_current_user

router = APIRouter(prefix="/networth", tags=["Net Worth"])


def compute_networth(db: Session, uid: int) -> dict:
    """Net worth = latest value of every manual asset + current value of every
    investment - latest value of every liability. 'Latest' is per item name, so an
    asset recorded on an older snapshot date is still counted."""
    latest_assets = {}
    for a in db.query(Asset).filter(Asset.user_id == uid).all():
        k = (a.name or "").strip().lower()
        if k not in latest_assets or a.date > latest_assets[k].date:
            latest_assets[k] = a
    manual_assets = sum(float(a.value or 0) for a in latest_assets.values())

    investments = db.query(func.coalesce(func.sum(Investment.current_value), 0)).filter(Investment.user_id == uid).scalar() or 0

    latest_liabs = {}
    for l in db.query(Liability).filter(Liability.user_id == uid).all():
        k = (getattr(l, "name", None) or "").strip().lower() or f"id-{l.id}"
        if k not in latest_liabs or l.date > latest_liabs[k].date:
            latest_liabs[k] = l
    liabilities = sum(float(l.amount or 0) for l in latest_liabs.values())

    total_assets = manual_assets + float(investments)
    return {
        "manual_assets":     round(manual_assets, 2),
        "investments":       round(float(investments), 2),
        "total_assets":      round(total_assets, 2),
        "total_liabilities": round(liabilities, 2),
        "networth":          round(total_assets - liabilities, 2),
        "asset_snapshot_date":     max((a.date for a in latest_assets.values()), default=None),
        "liability_snapshot_date": max((l.date for l in latest_liabs.values()), default=None),
    }


@router.get("/current")
def get_current_networth(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    return compute_networth(db, current_user.id)


@router.get("/history")
def get_networth_history(
    db: Session = Depends(get_db),
    current_user: User = Depends(get_current_user)
):
    uid = current_user.id

    asset_dates     = [row[0] for row in db.query(Asset.date).filter(Asset.user_id == uid).distinct().all()]
    liability_dates = [row[0] for row in db.query(Liability.date).filter(Liability.user_id == uid).distinct().all()]
    all_dates       = sorted(set(asset_dates + liability_dates))

    history = []
    for snapshot_date in all_dates:
        total_assets      = db.query(func.coalesce(func.sum(Asset.value), 0)).filter(Asset.user_id == uid, Asset.date == snapshot_date).scalar()
        total_liabilities = db.query(func.coalesce(func.sum(Liability.amount), 0)).filter(Liability.user_id == uid, Liability.date == snapshot_date).scalar()
        history.append({
            "date":              snapshot_date,
            "total_assets":      round(total_assets,      2),
            "total_liabilities": round(total_liabilities, 2),
            "networth":          round(total_assets - total_liabilities, 2)
        })

    return history