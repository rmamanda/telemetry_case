COMPOSE  = docker compose -f demo/docker-compose.yml
REDIS_CLI = $(COMPOSE) exec -T redis redis-cli

.PHONY: up down break-pipeline break-model heal logs-trace

up:              ## start the whole stack (Grafana :3000, Tempo API/MCP :3200, Prometheus :9090)
	$(COMPOSE) up -d --build

down:            ## stop and remove everything
	$(COMPOSE) down -v

break-pipeline:  ## SILENT failure: the pipeline stops refreshing features, nothing errors
	$(REDIS_CLI) set fault:pipeline stalled

break-model:     ## LOUD failure: a new model version is slow
	$(REDIS_CLI) set fault:ml slow

heal:            ## remove every injected fault
	$(REDIS_CLI) del fault:pipeline fault:ml

logs-trace:      ## all logs of one trace: make logs-trace TRACE=<trace_id>
	$(COMPOSE) logs --no-log-prefix 2>/dev/null | grep "$(TRACE)"
