.DEFAULT_GOAL := help
WORKDIR := $(CURDIR)/mailbox
SERVICE := .venv/bin/exchange-mail
CONTROL := $(if $(wildcard .venv/bin/python),.venv/bin/python,python3) scripts/service.py

export UV_PYTHON_INSTALL_DIR := $(CURDIR)/.python
export UV_PYTHON_INSTALL_BIN := 0

.PHONY: help install run start stop restart status enable disable compress

help:
	@echo "make start     Set up the service and start it in the background"
	@echo "make status    Show process and mailbox activity"
	@echo "make stop      Stop until the next start or automatic login launch"
	@echo "make restart   Apply upgrades and restart the service"
	@echo "make enable    Start now and at every login"
	@echo "make disable   Turn off login startup and stop the login agent"
	@echo "make run       Set up the service and run in the foreground"
	@echo "make install   Install without starting the service"
	@echo "make compress  Compress previously stored attachments with macOS ditto"

$(SERVICE): .python-version pyproject.toml uv.lock scripts/name-the-process.sh
	@command -v uv >/dev/null || { echo "Install uv first (brew install uv)"; exit 1; }
	@echo "Installing Python and dependencies..."
	@uv python install --quiet
	@uv sync --locked --compile-bytecode --quiet
	@./scripts/name-the-process.sh

install: $(SERVICE)
	@.venv/bin/python scripts/setup_service.py --install

run: $(SERVICE)
	@.venv/bin/python scripts/setup_service.py
	@umask 077 && cd "$(WORKDIR)" && exec "$(CURDIR)/$(SERVICE)" -m exchange_mail

start restart enable: $(SERVICE)
	@.venv/bin/python scripts/setup_service.py
	@.venv/bin/python scripts/service.py $@
	@sleep 3
	@$(MAKE) --no-print-directory status

compress:
	@test -x .venv/bin/python || { echo "Run make install first"; exit 1; }
	@.venv/bin/python -m exchange_mail.volume_compression

stop disable:
	@$(CONTROL) $@

status:
	@$(CONTROL) status
	@test -x "$(SERVICE)" && test -d mailbox || { echo "Run make start first"; exit 1; }
	@cd "$(WORKDIR)" && "$(CURDIR)/$(SERVICE)" -m exchange_mail --status
