"""
Investor / demo onboarding.

  * Accounts are created automatically from a WhatsApp message (see capture_router).
  * Each new account gets realistic SAMPLE DATA so every screen is populated at once.
  * Login is by a single-use magic link sent over WhatsApp (no password to remember).
  * Investor accounts have usernames starting with "inv-". Only they can reload the
    sample data or wipe their data, so normal accounts can never be wiped by accident.

Env vars:
  FRONTEND_URL   e.g. https://finance-app-gilt-phi.vercel.app   (no trailing slash)
"""
import os, random, secrets, string
from datetime import date, datetime, timedelta, timezone

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel
from sqlalchemy import Column, Integer, String, Boolean, DateTime, ForeignKey
from sqlalchemy.orm import Session

from database import Base, get_db
from auth import hash_password, create_access_token
from models.user import User
from models.transaction import Transaction
from models.category import Category
from models.budget import Budget
from models.goal import Goal
from models.asset import Asset
from models.liability import Liability
from models.investment import Investment, InvestmentHistory
from models.transaction_template import TransactionTemplate
from models.planned_item import PlannedItem
from routers.auth import get_current_user

router = APIRouter(prefix="/onboarding", tags=["Onboarding"])
INVESTOR_PREFIX = "inv-"
LINK_MINUTES = 30


class LoginLink(Base):
    __tablename__ = "login_links"
    id         = Column(Integer, primary_key=True, index=True)
    token      = Column(String, unique=True, nullable=False, index=True)
    user_id    = Column(Integer, ForeignKey("users.id"), nullable=False)
    expires_at = Column(DateTime, nullable=False)
    used       = Column(Boolean, nullable=False, default=False)


def _now() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


def is_investor(user: User) -> bool:
    return (user.username or "").startswith(INVESTOR_PREFIX)


# ── Accounts and login links ───────────────────────────────
def create_investor_user(db: Session) -> User:
    alphabet = string.ascii_lowercase + string.digits
    while True:
        username = INVESTOR_PREFIX + "".join(secrets.choice(alphabet) for _ in range(6))
        if not db.query(User).filter(User.username == username).first():
            break
    # nobody ever sees this password: access is by WhatsApp login link
    user = User(username=username, hashed_password=hash_password(secrets.token_urlsafe(24)),
                role="user", is_active=True)
    db.add(user); db.commit(); db.refresh(user)
    return user


def make_login_url(db: Session, user_id: int) -> str:
    token = secrets.token_urlsafe(24)
    db.add(LoginLink(token=token, user_id=user_id, expires_at=_now() + timedelta(minutes=LINK_MINUTES)))
    db.commit()
    base = os.getenv("FRONTEND_URL", "https://finance-app-gilt-phi.vercel.app").rstrip("/")
    return f"{base}/login.html?token={token}"


class ExchangeIn(BaseModel):
    token: str


@router.post("/exchange")
def exchange(data: ExchangeIn, db: Session = Depends(get_db)):
    link = db.query(LoginLink).filter(LoginLink.token == data.token).first()
    if not link or link.used or link.expires_at < _now():
        raise HTTPException(status_code=401, detail="This login link has expired. Text 'login' on WhatsApp for a new one.")
    user = db.query(User).filter(User.id == link.user_id).first()
    if not user or not user.is_active:
        raise HTTPException(status_code=401, detail="Account not available")
    link.used = True
    db.commit()
    token = create_access_token(data={"sub": user.username, "user_id": user.id, "role": user.role})
    return {"access_token": token, "token_type": "bearer"}


# ── Clear / seed ───────────────────────────────────────────
def clear_user_data(db: Session, uid: int):
    for model in (Transaction, Category, Budget, Goal, Asset, Liability, InvestmentHistory,
                  Investment, TransactionTemplate, PlannedItem):
        db.query(model).filter(model.user_id == uid).delete(synchronize_session=False)
    db.commit()


def _month_start(today: date, back: int) -> date:
    """First day of the month `back` months before today (negative = in the future)."""
    idx = today.year * 12 + (today.month - 1) - back
    return date(idx // 12, idx % 12 + 1, 1)


def seed_sample_data(db: Session, uid: int):
    """Realistic, clearly fictional data: ~3 months of transactions, budgets, goals,
    assets, a liability, two investments with history, templates and next month's plan."""
    today = date.today()
    rng = random.Random(uid * 7919)

    cats = {
        "income":     ["Salary"],
        "expense":    ["Rent", "Council Tax", "Energy", "Broadband", "Groceries", "Dining Out", "Transport",
                       "Gym", "Subscriptions", "Family Outing", "Shopping", "Health"],
        "investment": ["Index Fund", "Pension"],
    }
    for t, names in cats.items():
        for n in names:
            db.add(Category(user_id=uid, name=n, type=t))

    def add(d, t, c, amt, desc=None):
        if d <= today:
            db.add(Transaction(user_id=uid, type=t, category=c, amount=round(amt, 2), date=d, description=desc))

    for back in (3, 2, 1, 0):
        ms = _month_start(today, back)
        if back == 0:
            # squeeze the month into the days that have passed so an early-month signup still sees a full picture
            day = lambda n: ms + timedelta(days=max(1, -(-n * today.day // 28)) - 1)
        else:
            day = lambda n: ms + timedelta(days=n - 1)
        add(day(1),  "expense", "Rent", 1150, "Monthly rent")
        add(day(3),  "expense", "Council Tax", 142)
        add(day(5),  "expense", "Energy", 82 + rng.uniform(0, 18), "Electric and gas")
        add(day(8),  "expense", "Broadband", 29)
        add(day(10), "expense", "Gym", 35)
        add(day(12), "expense", "Subscriptions", 24.97, "Streaming and apps")
        add(day(25), "income",  "Salary", 3400, "Monthly salary")
        add(day(26), "investment", "Index Fund", 250, "Monthly contribution")
        add(day(26), "investment", "Pension", 200, "Workplace top-up")
        for _ in range(6):
            add(day(rng.randint(1, 28)), "expense", "Groceries", rng.uniform(24, 78), rng.choice(["Supermarket", "Weekly shop", "Top-up shop"]))
        for _ in range(3):
            add(day(rng.randint(1, 28)), "expense", "Dining Out", rng.uniform(14, 52), rng.choice(["Dinner out", "Lunch", "Takeaway"]))
        for _ in range(4):
            add(day(rng.randint(1, 28)), "expense", "Transport", rng.uniform(7, 36), rng.choice(["Fuel", "Train", "Taxi"]))
        add(day(rng.randint(5, 27)), "expense", "Family Outing", rng.uniform(40, 95), "Weekend day out")
        for _ in range(rng.randint(1, 2)):
            add(day(rng.randint(1, 28)), "expense", "Shopping", rng.uniform(18, 90))
        if rng.random() < 0.6:
            add(day(rng.randint(1, 28)), "expense", "Health", rng.uniform(10, 35), "Pharmacy")

    for cat, amt in (("Groceries", 350), ("Dining Out", 150), ("Transport", 120),
                     ("Shopping", 100), ("Family Outing", 120), ("Subscriptions", 40)):
        db.add(Budget(user_id=uid, category=cat, amount=amt, month=today.month, year=today.year))

    db.add(Goal(user_id=uid, name="Emergency fund", target_amount=6000, current_amount=2400,
                target_date=today + timedelta(days=300)))
    db.add(Goal(user_id=uid, name="Summer holiday", target_amount=1800, current_amount=650,
                target_date=today + timedelta(days=200)))

    for back, cur, emer, isa in ((3, 2050, 1800, 4100), (2, 2180, 2000, 4350), (1, 2240, 2200, 4580), (0, 2300, 2400, 4800)):
        d = _month_start(today, back) if back else today
        db.add(Asset(user_id=uid, name="Current account", type="Bank", value=cur, date=d))
        db.add(Asset(user_id=uid, name="Emergency savings", type="Bank Savings", value=emer, date=d))
        db.add(Asset(user_id=uid, name="Cash ISA", type="ISA", value=isa, date=d))
    for back, amt in ((3, 7400), (2, 7050), (1, 6700), (0, 6350)):
        d = _month_start(today, back) if back else today
        db.add(Liability(user_id=uid, name="Car loan", type="Loan", amount=amt, date=d))

    def add_investment(name, monthly, value_today, months, note):
        start = _month_start(today, months - 1)
        inv = Investment(user_id=uid, name=name, start_date=start, total_invested=0, current_value=0, notes=note)
        db.add(inv); db.flush()
        total, rows = 0.0, []
        for i in range(months):
            back = months - 1 - i
            ms = _month_start(today, back)
            total += monthly
            rows.append((ms, total))
        # value drifts gently above cost, ending at value_today
        growth = value_today / total
        for i, (ms, cost) in enumerate(rows):
            frac = (i + 1) / len(rows)
            val = cost * (1 + (growth - 1) * frac + rng.uniform(-0.008, 0.008) * (1 - frac))
            if i == len(rows) - 1:
                val = value_today
            db.add(InvestmentHistory(investment_id=inv.id, user_id=uid, month=ms.month, year=ms.year,
                                     amount_added=monthly, current_value=round(val, 2), note="Monthly contribution"))
        inv.total_invested = round(total, 2)
        inv.current_value = round(value_today, 2)

    add_investment("Global Index Fund", 250, 3420, 12, "Sample: low-cost global tracker")
    add_investment("Workplace Pension", 200, 2760, 12, "Sample: defined contribution pension")

    for i, (n, t, c, a) in enumerate((("Salary", "income", "Salary", 3400), ("Rent", "expense", "Rent", 1150),
                                      ("Council Tax", "expense", "Council Tax", 142), ("Broadband", "expense", "Broadband", 29),
                                      ("Gym", "expense", "Gym", 35), ("Index Fund", "investment", "Index Fund", 250))):
        db.add(TransactionTemplate(user_id=uid, name=n, type=t, category=c, amount=a, description=n, sort_order=i))

    nm = _month_start(today, -1)
    for d, t, c, a, desc in ((1, "expense", "Rent", 1150, "Rent"), (3, "expense", "Council Tax", 142, "Council tax"),
                             (14, "expense", "Family Outing", 80, "Half-term trip"), (25, "income", "Salary", 3400, "Salary"),
                             (26, "investment", "Index Fund", 250, "Monthly contribution")):
        db.add(PlannedItem(user_id=uid, date=nm + timedelta(days=d - 1), type=t, category=c, amount=a,
                           description=desc, status="planned"))
    db.commit()


# ── In-app controls (investor accounts only) ───────────────
def _require_investor(user: User = Depends(get_current_user)) -> User:
    if not is_investor(user):
        raise HTTPException(status_code=403, detail="Only demo accounts can do this.")
    return user


@router.get("/me")
def me(user: User = Depends(get_current_user)):
    return {"username": user.username, "investor": is_investor(user)}


@router.post("/load-sample")
def load_sample(db: Session = Depends(get_db), user: User = Depends(_require_investor)):
    clear_user_data(db, user.id)
    seed_sample_data(db, user.id)
    return {"message": "Sample data loaded"}


@router.delete("/clear-data")
def clear_data(db: Session = Depends(get_db), user: User = Depends(_require_investor)):
    clear_user_data(db, user.id)
    return {"message": "All data cleared"}