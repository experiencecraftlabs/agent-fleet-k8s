SHELL := /bin/bash
CLUSTER ?= agent-fleet
NS      ?= agent-fleet
RELEASE ?= fleet
CHART   := deploy/chart/agent-fleet
# ENV=local (default) targets the k3d cluster; ENV=cloud targets the managed
# cluster, through a kubeconfig kept inside this repo and nowhere else.
# Every kubectl/helm call names its context, so nothing here can land on a
# cluster other than the one intended.
ENV ?= local
TF  := terraform -chdir=infra/terraform
REGISTRY ?= ghcr.io/experiencecraftlabs
ifeq ($(ENV),cloud)
export KUBECONFIG := $(CURDIR)/.kube/do.yaml
KCTX   := $(shell KUBECONFIG=$(CURDIR)/.kube/do.yaml kubectl config current-context 2>/dev/null)
VALUES := values-cloud.yaml
else
KCTX   := k3d-$(CLUSTER)
VALUES := values-local.yaml
endif
# Image tag follows the agent's source, so a code change always rolls the fleet.
AGENT_TAG   := $(shell cat agent/worker.py agent/requirements.txt agent/Dockerfile | cksum | cut -d' ' -f1)
AGENT_IMAGE := agent-fleet/agent:$(AGENT_TAG)
TOOLS_TAG   := $(shell cat tools/server.py tools/requirements.txt tools/Dockerfile tools/knowledge/* tools/data/* | cksum | cut -d' ' -f1)
TOOLS_IMAGE := agent-fleet/tools:$(TOOLS_TAG)
API_TAG     := $(shell cat api/app.py api/callgen.py api/requirements.txt api/Dockerfile | cksum | cut -d' ' -f1)
API_IMAGE   := agent-fleet/api:$(API_TAG)
DASH_TAG    := $(shell cat dashboard/src/* dashboard/package.json dashboard/index.html dashboard/Dockerfile | cksum | cut -d' ' -f1)
DASH_IMAGE  := agent-fleet/dashboard:$(DASH_TAG)
ifeq ($(ENV),cloud)
# The managed cluster pulls the images CI built for the commit you are on.
GIT_SHA     := $(shell git rev-parse HEAD)
AGENT_IMAGE := $(REGISTRY)/agent-fleet-agent:$(GIT_SHA)
TOOLS_IMAGE := $(REGISTRY)/agent-fleet-tools:$(GIT_SHA)
API_IMAGE   := $(REGISTRY)/agent-fleet-api:$(GIT_SHA)
DASH_IMAGE  := $(REGISTRY)/agent-fleet-dashboard:$(GIT_SHA)
endif
# Private images need pull credentials: set GHCR_USER and GHCR_TOKEN in .env.
PULL_FLAG   := $(if $(and $(filter cloud,$(ENV)),$(shell grep -s '^GHCR_TOKEN=.' .env)),--set 'imagePullSecrets[0].name=ghcr',)
IMAGE_FLAGS := $(PULL_FLAG) --set agents.image=$(AGENT_IMAGE) --set tools.image=$(TOOLS_IMAGE) --set api.image=$(API_IMAGE) --set dashboard.image=$(DASH_IMAGE)
# Optional spend ceiling per agent, in dollars, from AGENT_BUDGET_USD in .env.
BUDGET ?= $(shell [ -f .env ] && sed -n 's/^AGENT_BUDGET_USD=//p' .env | tail -1)
BUDGET_FLAG := $(if $(BUDGET),--set agents.key.maxBudgetUsd=$(BUDGET),)
# Extra Helm flags, e.g. EXTRA_VALUES="-f deploy/chart/agent-fleet/values-ci.yaml"
EXTRA_VALUES ?=
# One-off model choice for the agent-default alias: an OpenRouter model ID.
#   make local-up MODEL=openrouter/free
#   make local-up MODEL=<vendor>/<model>:free
# For a lasting personal choice, put MODEL=<id> in .env (git-ignored).
MODEL ?= $(shell [ -f .env ] && sed -n 's/^MODEL=//p' .env | tail -1)
# Helm replaces a list wholesale on --set, so the alias is set alongside the route.
MODEL_FLAG := $(if $(MODEL),--set-string 'gateway.models[0].alias=agent-default' --set-string 'gateway.models[0].route=openrouter/$(MODEL)',)

.PHONY: help check-tools lint images test local-up local-down status smoke logs model open key dataset deploy up down failures report reset unforward kubeconfig kill

help:
	@echo "make local-up    create the k3d cluster and install the platform layer"
	@echo "make open        serve the dashboard on http://localhost:8080"
	@echo "make key         print the dashboard and API key"
	@echo "make reset       clear all results so the dashboard starts from zero"
	@echo "make report      score and every disagreement for the latest sample run"
	@echo "make smoke       verify the stack end to end"
	@echo "make status      show pods, services and volumes"
	@echo "make local-down  delete the k3d cluster"
	@echo "make up          create the DigitalOcean cluster and deploy this commit (starts billing)"
	@echo "make down        destroy the DigitalOcean cluster and check nothing is left billing"
	@echo "make cloud-X     run target X against the cloud cluster: cloud-smoke, cloud-key, cloud-open, cloud-status, cloud-deploy"
	@echo "make model       show which model each alias routes to"
	@echo "make logs        tail the agents' logs"
	@echo "make test        run the agent unit tests (needs agent/requirements-dev.txt installed)"
	@echo "make lint        lint and render the chart"

check-tools:
	@for t in docker k3d kubectl helm openssl curl python3; do \
	  command -v $$t >/dev/null || { echo "missing: $$t (run: mise install; docker comes from Docker Desktop)"; exit 1; }; \
	done

lint:
	helm lint $(CHART) -f $(CHART)/values-local.yaml
	helm template $(RELEASE) $(CHART) -n $(NS) -f $(CHART)/values-local.yaml >/dev/null
	helm template $(RELEASE) $(CHART) -n $(NS) --set postgres.persistence.enabled=true >/dev/null
	helm template $(RELEASE) $(CHART) -n $(NS) -f $(CHART)/values-cloud.yaml --set networkPolicy.enabled=false >/dev/null
	helm template $(RELEASE) $(CHART) -n $(NS) -f $(CHART)/values-local.yaml -f $(CHART)/values-ci.yaml >/dev/null
	helm template $(RELEASE) $(CHART) -n $(NS) -f $(CHART)/values-local.yaml \
	  --set-string 'gateway.models[0].alias=agent-default' --set-string 'gateway.models[0].route=openrouter/vendor/model:free' \
	  | grep -A3 'model_name: agent-default' | grep -q 'model: openrouter/vendor/model:free'
	helm template $(RELEASE) $(CHART) -n $(NS) | grep -q 'model_name: haiku-4.5'
	helm template $(RELEASE) $(CHART) -n $(NS) -f $(CHART)/values-cloud.yaml | grep -q 'kind: ScaledObject'
	! helm template $(RELEASE) $(CHART) -n $(NS) | grep -q 'kind: ScaledObject'
	helm template $(RELEASE) $(CHART) -n $(NS) | grep -q '^  replicas: 10'
	! helm template $(RELEASE) $(CHART) -n $(NS) --set agents.autoscaling.enabled=true --set agents.autoscaling.maxReplicas=21 >/dev/null 2>&1

local-up: check-tools
	@k3d cluster list $(CLUSTER) >/dev/null 2>&1 || k3d cluster create --config deploy/local/k3d.yaml
	$(MAKE) images
	$(MAKE) deploy

# The autoscaler, pinned. It is the one component not built in this repo, and
# it is removed with the cluster.
KEDA_VERSION ?= 2.21.0

# Installs or upgrades the stack on whichever cluster ENV selects.
deploy:
	@command -v helm >/dev/null || { echo "helm is not on this terminal's PATH. Run the same command as: mise exec -- make <target>"; exit 1; }
	@[ -n "$(KCTX)" ] || { echo "No cluster context for ENV=$(ENV). For the cloud, run 'make up' first, or 'make kubeconfig' if the cluster already exists."; exit 1; }
	kubectl --context $(KCTX) create namespace $(NS) --dry-run=client -o yaml | kubectl --context $(KCTX) apply -f -
	KUBE_CONTEXT=$(KCTX) NAMESPACE=$(NS) bash scripts/create-secrets.sh
	helm upgrade --install keda keda --repo https://kedacore.github.io/charts --version $(KEDA_VERSION) \
	  --kube-context $(KCTX) -n keda --create-namespace --wait --timeout 5m
	helm upgrade --install $(RELEASE) $(CHART) --kube-context $(KCTX) -n $(NS) \
	  -f $(CHART)/$(VALUES) $(EXTRA_VALUES) $(MODEL_FLAG) $(BUDGET_FLAG) $(IMAGE_FLAGS) \
	  --wait --timeout 15m

# --- the managed cluster -----------------------------------------------------
# `make cloud-<target>` is `make <target> ENV=cloud`: cloud-smoke, cloud-key,
# cloud-open, cloud-status, cloud-deploy, cloud-reset, cloud-report, cloud-logs.
cloud-%:
	@$(MAKE) --no-print-directory $* ENV=cloud

# Deletes one agent's pod with no grace period, as a node failure would.
# `make kill AGENT=3`. The dashboard's Crash control does the same from inside.
kill:
	@[ -n "$(AGENT)" ] || { echo "Say which agent: make kill AGENT=3"; exit 1; }
	kubectl --context $(KCTX) -n $(NS) delete pod agent-$(AGENT) --grace-period=0 --force
	@echo "agent-$(AGENT) is gone. The StatefulSet is recreating it under the same name; a peer adopts its call within about 20 seconds."

# Rewrites the cloud kubeconfig from Terraform state, if it has gone missing.
kubeconfig:
	@mkdir -p .kube && umask 077 && $(TF) output -raw kubeconfig > .kube/do.yaml && echo "Wrote .kube/do.yaml"

# Creates the DigitalOcean cluster and deploys the commit you are on. CI must
# have finished building that commit's images first.
up:
	@command -v terraform >/dev/null || { echo "missing: terraform (run: mise install)"; exit 1; }
	@set -a; [ -f .env ] && . ./.env; set +a; : "$${DIGITALOCEAN_TOKEN:?Set DIGITALOCEAN_TOKEN in .env}"; \
	  $(TF) init -input=false >/dev/null && $(TF) apply -input=false -auto-approve && \
	  mkdir -p .kube && umask 077 && $(TF) output -raw kubeconfig > .kube/do.yaml
	$(MAKE) deploy ENV=cloud
	@echo "Cluster is up and billing. 'make smoke ENV=cloud' verifies it; 'make down' removes it."

# Destroys the managed cluster, then asks DigitalOcean what is still billable.
down:
	@set -a; [ -f .env ] && . ./.env; set +a; : "$${DIGITALOCEAN_TOKEN:?Set DIGITALOCEAN_TOKEN in .env}"; \
	  $(TF) init -input=false >/dev/null && $(TF) destroy -input=false -auto-approve
	@rm -f .kube/do.yaml
	bash scripts/cloud-leftovers.sh

images:
	docker build -q -t $(AGENT_IMAGE) agent
	docker build -q -t $(TOOLS_IMAGE) tools
	docker build -q -t $(API_IMAGE) api
	docker build -q -t $(DASH_IMAGE) dashboard
	k3d image import $(AGENT_IMAGE) $(TOOLS_IMAGE) $(API_IMAGE) $(DASH_IMAGE) -c $(CLUSTER)

# Rebuilds the 40-call evaluation set from dataset/build.py.
dataset:
	python3 dataset/build.py

test:
	cd agent && python -m pytest -q tests
	cd api && python -m pytest -q tests

# Opens the dashboard on http://localhost:8080 until you press Ctrl-C.
# Stops every kubectl port-forward on this machine, including `make open`.
unforward:
	@pkill -f "kubectl.*port-forward" && echo "Stopped all port-forwards." || echo "No port-forwards were running."

open:
	@echo "Cluster:   $(KCTX)"
	@echo "Dashboard: http://localhost:8080"
	@echo "API key:   in another terminal run:  cd $(CURDIR) && make key ENV=$(ENV)"
	kubectl --context $(KCTX) -n $(NS) port-forward svc/$(RELEASE)-dashboard 8080:8080

key:
	@echo "Key for $(KCTX):" >&2
	@kubectl --context $(KCTX) -n $(NS) get secret agent-fleet-secrets -o jsonpath='{.data.CONTROL_API_KEY}' | base64 --decode; echo

# Wipes every task, result, approval and event, and restarts the agents, so
# the dashboard starts from zero. Use before recording.
reset:
	kubectl --context $(KCTX) -n $(NS) exec deploy/$(RELEASE)-redis -- redis-cli FLUSHALL
	kubectl --context $(KCTX) -n $(NS) rollout restart statefulset/agent
	kubectl --context $(KCTX) -n $(NS) rollout status statefulset/agent --timeout=180s
	@echo "Clean slate. Refresh the dashboard."

# For the latest run of the sample set: the score, then every disagreement
# with what the agent filed, what its tools told it, and the end of its reply.
report:
	KUBE_CONTEXT=$(KCTX) NAMESPACE=$(NS) RELEASE=$(RELEASE) bash scripts/report.sh

# Lists every failed review with the reason it failed.
failures:
	@kubectl --context $(KCTX) -n $(NS) exec deploy/$(RELEASE)-redis -- sh -c 'redis-cli --scan --pattern "fleet:task:*" | while read k; do s=$$(redis-cli HGET $$k status); case $$s in failed|dead) echo "$$k  $$(redis-cli HGET $$k agent)  $$(redis-cli HGET $$k error | cut -c1-160)";; esac; done'

logs:
	kubectl --context $(KCTX) -n $(NS) logs -l app.kubernetes.io/name=agent --prefix --tail=50 -f

smoke:
	KUBE_CONTEXT=$(KCTX) NAMESPACE=$(NS) RELEASE=$(RELEASE) SMOKE_SCALE=$(SMOKE_SCALE) bash scripts/smoke.sh

status:
	kubectl --context $(KCTX) -n $(NS) get pods,svc,pvc
	@kubectl --context $(KCTX) -n $(NS) get scaledobject,hpa 2>/dev/null || true

local-down:
	k3d cluster delete $(CLUSTER)

model:
	@kubectl --context $(KCTX) -n $(NS) get configmap $(RELEASE)-gateway-config -o jsonpath='{.data.config\.yaml}' | grep -E 'model_name|model:'
