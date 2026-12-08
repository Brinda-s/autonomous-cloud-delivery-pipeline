PYTHON ?= python3.11
PY ?= .venv/bin/python
IMAGE ?= iris-classifier

.PHONY: install lint test train gate build run demo clean

install:
	$(PYTHON) -m venv .venv
	$(PY) -m pip install -q -r requirements.txt -r requirements-dev.txt

lint:
	$(PY) -m ruff check .

test:
	$(PY) -m pytest -q

train:
	$(PY) -m model.train --out artifacts

gate:
	$(PY) -m model.evaluate --artifacts artifacts

build: train gate
	docker build -t $(IMAGE):local .

run: build
	docker run --rm -p 8000:8000 $(IMAGE):local

demo:
	PY=$(PY) ./scripts/demo-local.sh

clean:
	rm -rf artifacts artifacts-* .deploy-state .deploy-keys audit-bundle-*.zip .pytest_cache
	-docker rm -f acdp-dev acdp-staging acdp-production 2>/dev/null
