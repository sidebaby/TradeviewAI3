from decimal import Decimal

from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import Session
from sqlalchemy.pool import StaticPool

from tradeview_pro.core.config import Settings
from tradeview_pro.domain.trading import (
    CommissionModel,
    ExecutionModel,
    Order,
    OrderType,
    PortfolioEngine,
    Side,
)
from tradeview_pro.infrastructure.cache import DevelopmentRateLimiter
from tradeview_pro.infrastructure.database.models import Base, User
from tradeview_pro.services.auth import AuthService
from tradeview_pro.services.paper_accounts import engine_from_state, engine_to_state


def database() -> Session:
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    return Session(engine)


def settings() -> Settings:
    return Settings(app_env="test", app_secret="x" * 40)  # noqa: S106 - non-secret test input


def test_auth_has_no_seeded_demo_and_uses_revocable_session():
    with database() as db:
        assert db.scalar(select(func.count(User.id))) == 0
        service = AuthService(db, settings(), DevelopmentRateLimiter())
        user, verification = service.register(
            "real_user", "real@example.com", "Correct-Horse-7-Battery"
        )
        service.verify_email(verification)
        login = service.login(
            "real_user",
            "Correct-Horse-7-Battery",
            ip="203.0.113.10",
            user_agent="pytest",
        )
        authenticated = service.authenticate(login.token)
        assert authenticated.user.id == user.id
        service.verify_csrf(authenticated.session, login.csrf)
        service.logout(authenticated.session)
        db.commit()


def test_paper_engine_state_roundtrip_preserves_equity_and_ledger():
    engine = PortfolioEngine(
        "10000",
        commission=CommissionModel(Decimal("0.01")),
        execution=ExecutionModel(Decimal("0")),
    )
    engine.submit_order(Order("AAPL", Side.BUY, Decimal("10"), OrderType.MARKET), 100)
    engine.submit_order(Order("AAPL", Side.SELL, Decimal("4"), OrderType.MARKET), 110)
    restored = engine_from_state(engine_to_state(engine), Decimal("10000"))
    assert restored.cash == engine.cash
    assert restored.equity() == engine.equity()
    assert restored.closed_lots[0].net_pnl == engine.closed_lots[0].net_pnl
    restored.reconcile()
