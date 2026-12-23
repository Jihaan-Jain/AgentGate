# Unix convenience targets. On Windows use scripts/demo.ps1 and the commands in README.md.
.PHONY: demo down test test-pg lint bench scale scale-down load

demo:
	./scripts/demo.sh

down:
	docker compose down

test:
	python -m pytest -q

lint:
	python -m ruff check src tests bench
	python -m mypy

# Needs a Postgres: AGENTGATE_TEST_PG_DSN=postgresql://user:pass@host:5432/db
test-pg:
	python -m pytest -q -o addopts="" tests/integration/test_scale.py
	AGENTGATE_TEST_BACKEND=postgres python -m pytest -q -o addopts="" tests/integration

scale:
	docker compose -f docker-compose.scale.yml up -d --build --wait

scale-down:
	docker compose -f docker-compose.scale.yml down -v

load:
	docker run --rm -i --network agentgate_agentgate-scale -e BASE_URL=http://lb:8080 \
		-e GATEWAY_KEY=ag-loadtest-key-change-me -e RATE=$${RATE:-150} -e DURATION=30s \
		grafana/k6 run - < load/k6.js

bench:
	python -m bench.run --config bench/bench.yaml --update-docs
