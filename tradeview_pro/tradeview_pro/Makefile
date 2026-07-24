install:
	python -m pip install -e ".[dev]"

format:
	ruff format .
	ruff check --fix .

check:
	ruff check .
	python -m pytest --cov=tradeview_pro --cov-report=term-missing

migrate:
	alembic upgrade head

run:
	uvicorn apps.api.main:app --reload

compose:
	docker compose up --build
