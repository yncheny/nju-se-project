"""Run one budget evaluation pass as a trusted deployment task."""

from sqlalchemy.orm import sessionmaker

from shared_ledger.storage.database import make_engine

from .budgets import BudgetService


def main() -> None:
    engine = make_engine()
    try:
        BudgetService(sessionmaker(engine)).evaluate_current()
    finally:
        engine.dispose()


if __name__ == "__main__":
    main()
