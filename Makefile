SHELL := /bin/bash
CLUSTER ?= agent-fleet
NS      ?= agent-fleet
RELEASE ?= fleet
CHART   := deploy/chart/agent-fleet
# Every kubectl/helm call names its context, so nothing here can land on a
# cluster other than the one intended.
LOCAL_CTX := k3d-$(CLUSTER)

.PHONY: help check-tools lint local-up local-down status smoke

help:
	@echo "make local-up    create the k3d cluster and install the platform layer"
	@echo "make smoke       verify the gateway end to end"
	@echo "make status      show pods, services and volumes"
	@echo "make local-down  delete the k3d cluster"
	@echo "make lint        lint and render the chart"

check-tools:
	@for t in docker k3d kubectl helm openssl curl; do \
	  command -v $$t >/dev/null || { echo "missing: $$t (run: mise install; docker comes from Docker Desktop)"; exit 1; }; \
	done

lint:
	helm lint $(CHART) -f $(CHART)/values-local.yaml
	helm template $(RELEASE) $(CHART) -n $(NS) -f $(CHART)/values-local.yaml >/dev/null
	helm template $(RELEASE) $(CHART) -n $(NS) --set postgres.persistence.enabled=true >/dev/null

local-up: check-tools
	@k3d cluster list $(CLUSTER) >/dev/null 2>&1 || k3d cluster create --config deploy/local/k3d.yaml
	kubectl --context $(LOCAL_CTX) create namespace $(NS) --dry-run=client -o yaml | kubectl --context $(LOCAL_CTX) apply -f -
	KUBE_CONTEXT=$(LOCAL_CTX) NAMESPACE=$(NS) bash scripts/create-secrets.sh
	helm upgrade --install $(RELEASE) $(CHART) --kube-context $(LOCAL_CTX) -n $(NS) \
	  -f $(CHART)/values-local.yaml --wait --timeout 15m

smoke:
	KUBE_CONTEXT=$(LOCAL_CTX) NAMESPACE=$(NS) RELEASE=$(RELEASE) bash scripts/smoke.sh

status:
	kubectl --context $(LOCAL_CTX) -n $(NS) get pods,svc,pvc

local-down:
	k3d cluster delete $(CLUSTER)
