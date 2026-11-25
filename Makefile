PYTHON ?= python3
HOST ?= 127.0.0.1
PORT ?= 8080
PID_FILE ?= .web_service.pid
LOG_FILE ?= data/web_service.log

.PHONY: help start stop restart status logs

help:
	@echo "Flight Search Web UI"
	@echo ""
	@echo "Commands:"
	@echo "  make start    Start web service on http://$(HOST):$(PORT)"
	@echo "  make stop     Stop web service started by make, or any process on PORT"
	@echo "  make restart  Restart web service"
	@echo "  make status   Show service status"
	@echo "  make logs     Follow service logs"
	@echo ""
	@echo "Overrides:"
	@echo "  make start PORT=8090"
	@echo "  make start HOST=0.0.0.0 PORT=8090"

start:
	@mkdir -p data
	@if [ -f "$(PID_FILE)" ] && kill -0 "$$(cat "$(PID_FILE)")" 2>/dev/null; then \
		echo "Service is already running: PID $$(cat "$(PID_FILE)")"; \
		echo "URL: http://$(HOST):$(PORT)"; \
		exit 0; \
	fi
	@if lsof -ti tcp:$(PORT) >/dev/null 2>&1; then \
		echo "Port $(PORT) is already in use."; \
		echo "Run 'make stop PORT=$(PORT)' first, or choose another port."; \
		exit 1; \
	fi
	@nohup "$(PYTHON)" scripts/web_service.py --host "$(HOST)" --port "$(PORT)" > "$(LOG_FILE)" 2>&1 & echo $$! > "$(PID_FILE)"
	@sleep 0.5
	@if ! kill -0 "$$(cat "$(PID_FILE)")" 2>/dev/null; then \
		echo "Service failed to start. Log:"; \
		cat "$(LOG_FILE)" 2>/dev/null || true; \
		rm -f "$(PID_FILE)"; \
		exit 1; \
	fi
	@echo "Started Flight Search Web UI: http://$(HOST):$(PORT)"
	@echo "PID: $$(cat "$(PID_FILE)")"
	@echo "Logs: $(LOG_FILE)"

stop:
	@stopped=0; \
	if [ -f "$(PID_FILE)" ]; then \
		pid="$$(cat "$(PID_FILE)")"; \
		if kill -0 "$$pid" 2>/dev/null; then \
			kill "$$pid" 2>/dev/null || true; \
			stopped=1; \
			echo "Stopped service PID $$pid"; \
		fi; \
		rm -f "$(PID_FILE)"; \
	fi; \
	pids="$$(lsof -ti tcp:$(PORT) 2>/dev/null || true)"; \
	if [ -n "$$pids" ]; then \
		kill $$pids 2>/dev/null || true; \
		stopped=1; \
		echo "Stopped process(es) on port $(PORT): $$pids"; \
	fi; \
	if [ "$$stopped" -eq 0 ]; then \
		echo "Service is not running on port $(PORT)."; \
	fi

restart: stop start

status:
	@if [ -f "$(PID_FILE)" ] && kill -0 "$$(cat "$(PID_FILE)")" 2>/dev/null; then \
		echo "Service is running: PID $$(cat "$(PID_FILE)")"; \
		echo "URL: http://$(HOST):$(PORT)"; \
	elif lsof -ti tcp:$(PORT) >/dev/null 2>&1; then \
		echo "Port $(PORT) is in use by PID(s): $$(lsof -ti tcp:$(PORT))"; \
	else \
		echo "Service is not running on port $(PORT)."; \
	fi

logs:
	@mkdir -p data
	@touch "$(LOG_FILE)"
	@tail -f "$(LOG_FILE)"
