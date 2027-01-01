"""
Natural-language capture: "spent 18 on dinner" -> saved transaction.

Channels:
  * POST /capture/text      (logged-in app users, JSON)
  * POST /capture/whatsapp  (Twilio WhatsApp webhook, form-encoded)

Env vars:
  ANTHROPIC_API_KEY      already used by /ai
  CAPTURE_MODEL          optional, default claude-haiku-5-5
  TWILIO_AUTH_TOKEN      Twilio auth token (used to verify webhook signatures)
  PUBLIC_BASE_URL        e.g. https://finance-app-t1am.onrender.com  (no trailing slash)
"""
import os, re, json, hmac, hashlib, base64
from datetime import date, datetime, timedelta
from xml.sax.saxutils import escape

import anthropic
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel
from sqlalchemy import Column, Integer, String, ForeignKey, extract
from sqlalchemy.orm import Session

from database import Base, get_db
from models.transaction import Transaction
from models.category import Category
from models.user import User
from routers.auth import get_current_user
from routers.onboarding_router import (create_investor_user, make_login_url, seed_sample_data,
                                clear_user_data, is_investor)

router = APIRouter(prefix="/capture", tags=["Capture"])
client = anthropic.Anthropic(api_key=os.getenv("ANTHROPIC_API_KEY"))
MODEL = os.getenv("CAPTURE_MODEL", "claude-haiku-5-5")
VALID_TYPES = ["income", "expense", "investment"]
DAILY_LIMIT = int(os.getenv("DAILY_AI_LIMIT", "40"))     # AI-parsed messages per number per day
_usage = {}                                               # (phone, day) -> count (resets on restart)


class LinkedPhone(Base):
    __tablename__ = "linked_phones"
    id       = Column(Integer, primary_key=True, index=True)
    user_id  = Column(Integer, ForeignKey("users.id"), nullable=False, unique=True)
    phone    = Column(String, nullable=False, unique=True, index=True)   # digits only, e.g. 447700900123
    last_ids = Column(String, nullable=True)                              # last captured transaction ids, for "undo"


def norm_phone(p: str) -> str:
    return re.sub(r"\D", "", p or "")


# ── Parsing ────────────────────────────────────────────────
def parse_with_ai(text: str, cats: dict) -> list:
    today = date.today().isoformat()
    cat_lines = "\n".join(f"- {t}: {', '.join(names) or '(none yet)'}" for t, names in cats.items())
    prompt = f"""Turn this message into transactions for a personal finance app. Amounts are GBP.
Today is {today}. Message: "{text}"

The user's existing categories by type:
{cat_lines}

Return JSON only: a list, one object per transaction in the message:
[{{"type":"income|expense|investment","category":"...","amount":0.0,"date":"YYYY-MM-DD","description":"short"}}]

Rules:
- Prefer an existing category of the same type. Only invent a new short category name if none fits.
- "yesterday", "last friday" etc are relative to today. No date mentioned means today.
- salary/refund/got paid = income; saved/invested/put into ISA or pension = investment; otherwise expense.
- amount must be a positive number. If the message is not a transaction, return [].
- JSON only, no extra text."""
    msg = client.messages.create(model=MODEL, max_tokens=2000, messages=[{"role": "user", "content": prompt}])
    # newer models may return a thinking block first: join only the text blocks
    raw = "".join(b.text for b in msg.content if getattr(b, "type", "") == "text").strip()
    if raw.startswith("```"):
        raw = raw.split("```")[1]
        if raw.startswith("json"):
            raw = raw[4:]
    items = json.loads(raw.strip())
    return items if isinstance(items, list) else []


def user_categories(db: Session, uid: int) -> dict:
    out = {t: [] for t in VALID_TYPES}
    for c in db.query(Category).filter(Category.user_id == uid).all():
        if c.type in out:
            out[c.type].append(c.name)
    return out


def save_items(db: Session, uid: int, items: list) -> list:
    saved = []
    for it in items:
        try:
            ttype = str(it["type"]).lower()
            amount = float(it["amount"])
            cat_name = str(it["category"]).strip()
            d = datetime.strptime(str(it["date"]), "%Y-%m-%d").date()
        except (KeyError, ValueError, TypeError):
            continue
        if ttype not in VALID_TYPES or amount <= 0 or not cat_name:
            continue
        cat = db.query(Category).filter(Category.user_id == uid, Category.name.ilike(cat_name)).first()
        if cat and cat.type != ttype:
            ttype = cat.type            # category already exists with another type: trust the category
        if not cat:
            cat = Category(user_id=uid, name=cat_name, type=ttype)
            db.add(cat); db.flush()
        tx = Transaction(user_id=uid, type=ttype, category=cat.name, amount=amount,
                         date=d, description=(it.get("description") or None))
        db.add(tx); db.flush()
        saved.append(tx)
    db.commit()
    return saved


def describe(saved: list) -> str:
    return "\n".join(f"✅ {t.type} · {t.category} · £{t.amount:,.2f} · {t.date.isoformat()}"
                     + (f" ({t.description})" if t.description else "") for t in saved)


REPORT_WORDS = ("spent", "spend", "spending", "expense", "expenses", "income", "earned", "balance", "left",
                "remaining", "saving", "savings", "saved", "summary", "report", "total", "so far",
                "how much", "breakdown", "status")


def detect_report(text: str):
    """Return a period name if the message is a question about totals, else None.
    Messages containing a number are treated as transactions ('spent 18 on dinner')."""
    t = text.lower().strip()
    if re.search(r"\d", t):
        return None
    if not any(w in t for w in REPORT_WORDS):
        return None
    if "yesterday" in t:
        return "yesterday"
    if "today" in t:
        return "today"
    if "last month" in t or "previous month" in t:
        return "last_month"
    if "week" in t:
        return "week"
    if "year" in t:
        return "year"
    return "month"


def period_range(period: str):
    today = date.today()
    if period == "today":
        return today, today, "Today"
    if period == "yesterday":
        y = today - timedelta(days=1)
        return y, y, "Yesterday"
    if period == "week":
        start = today - timedelta(days=today.weekday())
        return start, today, f"This week (from {start.strftime('%a %d %b')})"
    if period == "last_month":
        end = today.replace(day=1) - timedelta(days=1)
        return end.replace(day=1), end, end.strftime("%B %Y")
    if period == "year":
        return date(today.year, 1, 1), today, f"{today.year} so far"
    return today.replace(day=1), today, f"{today.strftime('%B %Y')} so far"


def money(x: float) -> str:
    return f"-£{abs(x):,.2f}" if x < 0 else f"£{x:,.2f}"


def build_report(db: Session, uid: int, period: str = "month") -> str:
    start, end, label = period_range(period)
    rows = db.query(Transaction).filter(
        Transaction.user_id == uid, Transaction.date >= start, Transaction.date <= end).all()
    if not rows:
        return f"📊 *{label}*\nNo transactions recorded yet."
    inc = sum(r.amount for r in rows if r.type == "income")
    exp = sum(r.amount for r in rows if r.type == "expense")
    inv = sum(r.amount for r in rows if r.type == "investment")

    by_cat = {}
    for r in rows:
        if r.type == "expense":
            by_cat[r.category] = by_cat.get(r.category, 0) + r.amount
    ranked = sorted(by_cat.items(), key=lambda kv: kv[1], reverse=True)
    top, rest = ranked[:8], ranked[8:]

    lines = [f"📊 *{label}*", "",
             f"💰 Income: {money(inc)}",
             f"💸 Spent: {money(exp)}"]
    if inv:
        lines.append(f"📈 Invested: {money(inv)}")
    lines.append(f"🏦 Saved (income − spent): {money(inc - exp)}")
    lines.append(f"✅ Balance left: {money(inc - exp - inv)}")
    if top:
        lines += ["", "*Spending by category*"]
        for name, amt in top:
            pct = amt / exp * 100 if exp else 0
            lines.append(f"• {name}: £{amt:,.2f} ({pct:.0f}%)")
        if rest:
            other = sum(a for _, a in rest)
            lines.append(f"• Other ({len(rest)}): £{other:,.2f}")
    return "\n".join(lines)


def month_summary(db: Session, uid: int) -> str:
    return build_report(db, uid, "month")


# ── In-app: type a sentence, it is saved ───────────────────
class TextIn(BaseModel):
    text: str


@router.post("/text")
async def capture_text(data: TextIn, db: Session = Depends(get_db),
                       current_user: User = Depends(get_current_user)):
    if not data.text.strip():
        raise HTTPException(status_code=400, detail="Type something like: spent 18 on dinner")
    period = detect_report(data.text)
    if period:
        return {"report": build_report(db, current_user.id, period).replace("*", "")}
    try:
        items = await run_in_threadpool(parse_with_ai, data.text, user_categories(db, current_user.id))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"Could not understand that ({e})")
    saved = save_items(db, current_user.id, items)
    if not saved:
        raise HTTPException(status_code=422, detail="I couldn't find a transaction in that. Try: spent 18 on dinner")
    return {"saved": [{"id": t.id, "type": t.type, "category": t.category, "amount": t.amount,
                       "date": t.date.isoformat(), "description": t.description} for t in saved]}


# ── Link / unlink a WhatsApp number ────────────────────────
class PhoneIn(BaseModel):
    phone: str


@router.get("/status")
def status(db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    lp = db.query(LinkedPhone).filter(LinkedPhone.user_id == current_user.id).first()
    return {"linked": bool(lp), "phone": ("+" + lp.phone) if lp else None}


@router.post("/link-phone")
def link_phone(data: PhoneIn, db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    p = norm_phone(data.phone)
    if len(p) < 10 or len(p) > 15:
        raise HTTPException(status_code=400, detail="Enter the number with country code, e.g. +44 7700 900123")
    clash = db.query(LinkedPhone).filter(LinkedPhone.phone == p, LinkedPhone.user_id != current_user.id).first()
    if clash:
        raise HTTPException(status_code=400, detail="That number is already linked to another account")
    lp = db.query(LinkedPhone).filter(LinkedPhone.user_id == current_user.id).first()
    if lp:
        lp.phone = p
    else:
        db.add(LinkedPhone(user_id=current_user.id, phone=p))
    db.commit()
    return {"linked": True, "phone": "+" + p}


@router.delete("/link-phone")
def unlink_phone(db: Session = Depends(get_db), current_user: User = Depends(get_current_user)):
    db.query(LinkedPhone).filter(LinkedPhone.user_id == current_user.id).delete()
    db.commit()
    return {"linked": False}


# ── Twilio WhatsApp webhook ────────────────────────────────
def twiml(text: str) -> Response:
    return Response(content=f"<?xml version='1.0' encoding='UTF-8'?><Response><Message>{escape(text)}</Message></Response>",
                    media_type="application/xml")


def valid_twilio_signature(url: str, params: dict, signature: str) -> bool:
    token = os.getenv("TWILIO_AUTH_TOKEN", "")
    if not token or not signature:
        return False
    payload = url + "".join(k + params[k] for k in sorted(params))
    expected = base64.b64encode(hmac.new(token.encode(), payload.encode(), hashlib.sha1).digest()).decode()
    return hmac.compare_digest(expected, signature)


WELCOME = (
    "👋 Welcome to FinanceOS!\n\n"
    "Your account is ready and filled with SAMPLE data so you can explore straight away.\n\n"
    "🌐 Open the web app (link works once, for {mins} minutes):\n{url}\n\n"
    "💬 Try texting me:\n"
    "• spent 18 on dinner outside\n"
    "• how much did I spend this week?\n"
    "• undo\n\n"
    "Other commands: login (new web link), reset demo (reload sample data), help"
)


def onboard_new_number(db: Session, phone: str, body: str) -> Response:
    code = os.getenv("INVITE_CODE", "").strip()
    if code:
        m = re.match(r"^\s*start\s+(\S+)\s*$", body, re.I)
        if not m or m.group(1).lower() != code.lower():
            return twiml("👋 Welcome to FinanceOS, an invite-only preview.\nReply with: start YOUR-INVITE-CODE")
    user = create_investor_user(db)
    db.add(LinkedPhone(user_id=user.id, phone=phone))
    db.commit()
    seed_sample_data(db, user.id)
    from routers.onboarding_router import LINK_MINUTES
    return twiml(WELCOME.format(url=make_login_url(db, user.id), mins=LINK_MINUTES))


def over_daily_limit(phone: str) -> bool:
    key = (phone, date.today().isoformat())
    for k in [k for k in _usage if k[1] != key[1]]:
        _usage.pop(k, None)
    _usage[key] = _usage.get(key, 0) + 1
    return _usage[key] > DAILY_LIMIT


@router.post("/whatsapp")
async def whatsapp_webhook(request: Request, db: Session = Depends(get_db)):
    form = await request.form()
    params = {k: str(v) for k, v in form.items()}
    base = os.getenv("PUBLIC_BASE_URL", "").rstrip("/")
    if not valid_twilio_signature(f"{base}/capture/whatsapp", params, request.headers.get("X-Twilio-Signature", "")):
        raise HTTPException(status_code=403, detail="Invalid signature")

    phone = norm_phone(params.get("From", ""))
    body = (params.get("Body") or "").strip()
    lp = db.query(LinkedPhone).filter(LinkedPhone.phone == phone).first()
    if not lp:
        return onboard_new_number(db, phone, body)
    uid = lp.user_id
    cmd = body.lower().strip()
    me = db.query(User).filter(User.id == uid).first()

    if cmd in ("login", "link", "web", "app"):
        from routers.onboarding_router import LINK_MINUTES
        return twiml(f"🌐 Your login link (single use, {LINK_MINUTES} min):\n{make_login_url(db, uid)}")
    if cmd in ("reset demo", "reload sample", "sample data"):
        if not (me and is_investor(me)):
            return twiml("That command is only for demo accounts.")
        clear_user_data(db, uid); seed_sample_data(db, uid)
        return twiml("♻️ Sample data reloaded.")
    if cmd == "clear all data":
        if not (me and is_investor(me)):
            return twiml("That command is only for demo accounts.")
        clear_user_data(db, uid)
        return twiml("🧹 All data cleared. Start fresh: text what you spend, e.g. 'spent 5 on coffee'.")

    if cmd in ("help", "hi", "hello", "?"):
        return twiml("Just text what happened, e.g.\n• spent 18 on dinner\n• got paid 2400 salary\n• put 200 into ISA\n"
                     "• 12 coffee and 40 petrol yesterday\nAsk: how much did I spend today / this week / this month?\nCommands: summary, undo, login (web link), reset demo")
    if cmd == "undo":
        ids = [int(i) for i in (lp.last_ids or "").split(",") if i]
        if not ids:
            return twiml("Nothing to undo.")
        db.query(Transaction).filter(Transaction.user_id == uid, Transaction.id.in_(ids)).delete(synchronize_session=False)
        lp.last_ids = None
        db.commit()
        return twiml(f"↩️ Removed your last {len(ids)} entr{'y' if len(ids) == 1 else 'ies'}.")

    period = detect_report(body)
    if period:
        return twiml(build_report(db, uid, period))

    if over_daily_limit(phone):
        return twiml(f"You've reached today's limit of {DAILY_LIMIT} messages. Try again tomorrow.")

    try:
        items = await run_in_threadpool(parse_with_ai, body, user_categories(db, uid))
    except Exception:
        return twiml("Sorry, I couldn't process that just now. Please try again.")
    saved = save_items(db, uid, items)
    if not saved:
        return twiml("I couldn't find a transaction in that. Try: spent 18 on dinner")
    lp.last_ids = ",".join(str(t.id) for t in saved)
    db.commit()
    return twiml(describe(saved) + "\nReply 'undo' to remove.")