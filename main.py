import os
from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from database import Base, engine, run_migrations

from routers.auth import router as auth_router
from routers.transactions import router as transactions_router
from routers.plans import router as plans_router
from routers.assets import router as assets_router
from routers.liabilities import router as liabilities_router
from routers.networth import router as networth_router
from routers.goals import router as goals_router
from routers.score import router as score_router
from routers.dashboard import router as dashboard_router
from routers.budgets import router as budgets_router
from routers.categories import router as categories_router
from routers.ai import router as ai_router
from routers.bank_statement import router as bank_statement_router
from routers.investments_router import router as investments_router
from routers.stocks_router import router as stocks_router
from routers.templates_router import router as templates_router
from routers.planner_router import router as planner_router
from routers.capture_router import router as capture_router
from routers.onboarding_router import router as onboarding_router

from models.user import User
from models.transaction import Transaction
from models.monthly_plan import MonthlyPlan
from models.yearly_plan import YearlyPlan
from models.asset import Asset
from models.liability import Liability
from models.goal import Goal
from models.budget import Budget
from models.category import Category
from models.investment import Investment, InvestmentHistory
from models.transaction_template import TransactionTemplate
from models.planned_item import PlannedItem


Base.metadata.create_all(bind=engine)
run_migrations()

app = FastAPI(title="Personal Finance Tracker API")

allowed_origins = [
    "https://finance-app-gilt-phi.vercel.app",
    "http://localhost:5500",
    "http://127.0.0.1:5500",
    "http://localhost:3000",
    "http://127.0.0.1:3000",
]

extra_origin = os.getenv("FRONTEND_ORIGIN", "")
if extra_origin and extra_origin not in allowed_origins:
    allowed_origins.append(extra_origin)

app.add_middleware(
    CORSMiddleware,
    allow_origins=allowed_origins,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

app.include_router(auth_router)
app.include_router(transactions_router)
app.include_router(plans_router)
app.include_router(assets_router)
app.include_router(liabilities_router)
app.include_router(networth_router)
app.include_router(goals_router)
app.include_router(score_router)
app.include_router(dashboard_router)
app.include_router(budgets_router)
app.include_router(categories_router)
app.include_router(ai_router)
app.include_router(bank_statement_router)
app.include_router(investments_router)
app.include_router(stocks_router)
app.include_router(templates_router)
app.include_router(planner_router)
app.include_router(capture_router)
app.include_router(onboarding_router)



@app.get("/")
def home():
    return {"message": "Personal Finance Tracker API is running"}

