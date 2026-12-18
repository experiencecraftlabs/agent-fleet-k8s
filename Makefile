SHELL := /bin/bash
CLUSTER ?= agent-fleet
NS      ?= agent-fleet
RELEASE ?= fleet
CHART   := deploy/chart/agent-fleet
# Every kubectl/helm call names its context, so nothing here can land on a
# cluster other than the one intended.
LOCAL_CTX := k3d-$(CLUSTER)
# Image tag follows the agent's source, so a code change always rolls the fleet.
AGENT_TAG   := $(shell cat agent/worker.py agent/requirements.txt agent/Dockerfile | cksum | cut -d' ' -f1)
AGENT_IMAGE := agent-fleet/agent:$(AGENT_TAG)
TOOLS_TAG   := $(shell cat tools/server.py tools/requirements.txt tools/Dockerfile tools/knowledge/* tools/data/* | cksum | cut -d' ' -f1)
TOOLS_IMAGE := agent-fleet/tools:$(TOOLS_TAG)
# Extra Helm flags, e.g. EXTRA_VALUES="-f deploy/chart/agent-fleet/values-ci.yaml"
EXTRA_VALUES ?=
# One-off model choice for the agent-default alias: an OpenRouter model ID.
#   make local-up MODEL=openrouter/free
#   make local-up MODEL=<vendor>/<model>:free
# For a lasting personal choice, put MODEL=<id> in .env (git-ignored).
MODEL ?= $(shell [ -f .env ] && sed -n 's/^MODEL=//p' .env | tail -1)
# Helm replaces a list wholesale on --set, so the alias is set alongside the route.
MODEL_FLAG := $(if $(MODEL),--set-string 'gateway.models[0].alias=agent-default' --set-string 'gateway.models[0].route=openrouter/$(MODEL)',)

.PHONY: help check-tools lint images test local-up local-down status smoke logs model

help:
	@echo "make local-up    create the k3d cluster and install the platform layer"
	@echo "make smoke       verify the gateway end to end"
	@echo "make status      show pods, services and volumes"
	@echo "make local-down  delete the k3d cluster"
	@echo "make model       show which model each alias routes to"
	@echo "make logs        tail the agents' logs"
	@echo "make test        run the agent unit tests (needs agent/requirements-dev.txt installed)"
	@echo "make lint        lint and render the chart"

check-tools:
	@for t in docker k3d kubectl helm openssl curl; do \
	  command -v $$t >/dev/null || { echo "missing: $$t (run: mise install; docker comes from Docker Desktop)"; exit 1; }; \
	done

lint:
	helm lint $(CHART) -f $(CHART)/values-local.yaml
	helm template $(RELEASE) $(CHART) -n $(NS) -f $(CHART)/values-local.yaml >/dev/null
	helm template $(RELEASE) $(CHART) -n $(NS) --set postgres.persistence.enabled=true >/dev/null
	helm template $(RELEASE) $(CHART) -n $(NS) -f $(CHART)/values-local.yaml -f $(CHART)/values-ci.yaml >/dev/null
	helm template $(RELEASE) $(CHART) -n $(NS) -f $(CHART)/values-local.yaml \
	  --set-string 'gateway.models[0].alias=agent-default' --set-string 'gateway.models[0].route=openrouter/vendor/model:free' \
	  | grep -A3 'model_name: agent-default' | grep -q 'model: openrouter/vendor/model:free'

local-up: check-tools
	@k3d cluster list $(CLUSTER) >/dev/null 2>&1 || k3d cluster create --config deploy/local/k3d.yaml
	kubectl --context $(LOCAL_CTX) create namespace $(NS) --dry-run=client -o yaml | kubectl --context $(LOCAL_CTX) apply -f -
	KUBE_CONTEXT=$(LOCAL_CTX) NAMESPACE=$(NS) bash scripts/create-secrets.sh
	$(MAKE) images
	helm upgrade --install $(RELEASE) $(CHART) --kube-context $(LOCAL_CTX) -n $(NS) \
	  -f $(CHART)/values-local.yaml $(EXTRA_VALUES) $(MODEL_FLAG) --set agents.image=$(AGENT_IMAGE) --set tools.image=$(TOOLS_IMAGE) \
	  --wait --timeout 15m

images:
	docker build -q -t $(AGENT_IMAGE) agent
	docker build -q -t $(TOOLS_IMAGE) tools
	k3d image import $(AGENT_IMAGE) $(TOOLS_IMAGE) -c $(CLUSTER)

test:
	cd agent && python -m pytest -q tests

logs:
	kubectl --context $(LOCAL_CTX) -n $(NS) logs -l app.kubernetes.io/name=agent --prefix --tail=50 -f

smoke:
	KUBE_CONTEXT=$(LOCAL_CTX) NAMESPACE=$(NS) RELEASE=$(RELEASE) bash scripts/smoke.sh

status:
	kubectl --context $(LOCAL_CTX) -n $(NS) get pods,svc,pvc

local-down:
	k3d cluster delete $(CLUSTER)

model:
	@kubectl --context $(LOCAL_CTX) -n $(NS) get configmap $(RELEASE)-gateway-config -o jsonpath='{.data.config\.yaml}' | grep -E 'model_name|model:'
