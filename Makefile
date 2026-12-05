IMAGE ?= agentflow:dev
CLUSTER ?= agentflow

.PHONY: install test lint run-api run-worker compose image k3d-up deploy-dev deploy-prod smoke clean env

install:        ## dev install
	pip install -e '.[dev]'
test:           ## unit + integration tests (no external services needed)
	pytest -q
lint:
	ruff check app tests
run-api:
	uvicorn app.api:app --reload --port 8000
run-worker:
	python -m app.worker
compose:
	docker compose up --build
image:
	docker build -t $(IMAGE) .
k3d-up:         ## local k8s cluster with ingress on localhost:8080
	./scripts/k3d-up.sh $(CLUSTER)
deploy-dev: image
	k3d image import $(IMAGE) -c $(CLUSTER)
	kubectl apply -k k8s/overlays/dev
	kubectl -n agentflow rollout status deploy/agentflow-api --timeout=120s
	kubectl -n agentflow rollout status deploy/agentflow-worker --timeout=120s
deploy-prod:
	kubectl apply -k k8s/overlays/prod
smoke:          ## end-to-end check against a running deployment
	./scripts/smoke.sh $${BASE_URL:-http://localhost:8080}
clean:
	k3d cluster delete $(CLUSTER)

env: ## create a python environment in the current directory
	python3 -m venv .venv
	chmod +x .venv/bin/activate
	.venv/bin/pip install -U pip
	.venv/bin/pip install -e '.[dev]'

activate:
	. .venv/bin/activate