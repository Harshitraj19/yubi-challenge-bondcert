.PHONY: run serve run-local serve-local docker-test test test-full audit bench lock lint typecheck coverage check clean help
IMAGE ?= bondcert:1.0.0
PORT  ?= 8000
VENV  ?= .venv
# optional: INPUT=path/to/requests.json prices your own portfolio (a JSON list of requests) instead of the samples
INPUT ?=

# Cross-platform virtualenv layout (Windows uses Scripts/python.exe and usually has no python3)
ifeq ($(OS),Windows_NT)
  PY       := $(VENV)/Scripts/python.exe
  BOOT_PY  ?= python
else
  PY       := $(VENV)/bin/python
  BOOT_PY  ?= python3
endif

DEMO_ARGS := $(if $(INPUT),--input $(INPUT),)
DOCKER_INPUT := $(if $(INPUT),-v "$(abspath $(INPUT))":/data/input.json:ro,)
DOCKER_DEMO_ARGS := $(if $(INPUT),--input /data/input.json,)

help:
	@echo "make run          build the Docker image, then price + oracle-audit + benchmark the sample data and exit (PASS/FAIL)"
	@echo "make serve        build the Docker image and serve the dashboard + API on http://localhost:$(PORT)"
	@echo "make run-local    same as 'run' without Docker (creates $(VENV) from the hash-pinned lock)"
	@echo "make serve-local  same as 'serve' without Docker"
	@echo "                  add INPUT=file.json to any run target to price your own requests"
	@echo "make test         invariant + property + cross-check suite (fast profile)"
	@echo "make test-full    same with 10x more property examples"
	@echo "make check        lint + strict typecheck + tests with the 90% coverage gate (what CI runs)"
	@echo "make audit        fuzz 5000 random bonds against the independent 80-digit oracle"
	@echo "make bench        full benchmark (JSON on stdout)"
	@echo "make docker-test  run the whole suite inside the container build"

run:
	docker build --target runtime -t $(IMAGE) .
	docker run --rm $(DOCKER_INPUT) $(IMAGE) python -m bondcert demo $(DOCKER_DEMO_ARGS)

serve:
	docker build --target runtime -t $(IMAGE) .
	docker run --rm -p $(PORT):8000 $(DOCKER_INPUT) $(IMAGE) python -m bondcert demo --serve --host 0.0.0.0 --port 8000 $(DOCKER_DEMO_ARGS)

docker-test:
	docker build --target test .

$(VENV)/.stamp: requirements-dev.lock
	$(BOOT_PY) -m venv $(VENV)
	$(PY) -m pip install --quiet --require-hashes --no-deps -r requirements-dev.lock
	$(PY) -c "open('$(VENV)/.stamp', 'w').close()"

run-local: $(VENV)/.stamp
	$(PY) -c "import sys; sys.path.insert(0, 'src'); from bondcert.cli import main; raise SystemExit(main(['demo'] + sys.argv[1:]))" $(DEMO_ARGS)

serve-local: $(VENV)/.stamp
	$(PY) -c "import sys; sys.path.insert(0, 'src'); from bondcert.cli import main; raise SystemExit(main(['demo', '--serve', '--port', '$(PORT)'] + sys.argv[1:]))" $(DEMO_ARGS)

test: $(VENV)/.stamp
	$(PY) -c "import os, sys, pytest; os.environ['HYPOTHESIS_PROFILE'] = 'ci'; sys.exit(pytest.main([]))"

test-full: $(VENV)/.stamp
	$(PY) -c "import os, sys, pytest; os.environ['HYPOTHESIS_PROFILE'] = 'thorough'; sys.exit(pytest.main([]))"

audit: $(VENV)/.stamp
	$(PY) -c "import sys; sys.path.insert(0, 'src'); from bondcert.cli import main; raise SystemExit(main(['audit', '-n', '5000']))"

bench: $(VENV)/.stamp
	$(PY) -c "import sys; sys.path.insert(0, 'src'); from bondcert.cli import main; raise SystemExit(main(['bench', '-n', '2000']))"

lint: $(VENV)/.stamp
	$(PY) -m ruff check src tests

typecheck: $(VENV)/.stamp
	$(PY) -m mypy src

coverage: $(VENV)/.stamp
	$(PY) -m pytest --cov=bondcert --cov-report=term-missing

check: lint typecheck
	$(PY) -c "import os, sys, pytest; os.environ['HYPOTHESIS_PROFILE'] = 'ci'; sys.exit(pytest.main(['--cov=bondcert', '--cov-fail-under=90']))"

lock:
	uv pip compile requirements.in --generate-hashes -o requirements.lock
	uv pip compile requirements-dev.in --generate-hashes -o requirements-dev.lock

clean:
	$(BOOT_PY) -c "import shutil; [shutil.rmtree(p, ignore_errors=True) for p in ['$(VENV)', '.pytest_cache', '.hypothesis', '.mypy_cache', '.ruff_cache']]"
