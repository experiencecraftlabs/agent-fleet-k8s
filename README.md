# agent-fleet-k8s

A fleet of AI agents with tools, context and guardrails on Kubernetes, with a live dashboard and a web page to invoke them. The scenario is contact-center QA and after-call work on synthetic transcripts.

The approved plan and architecture are in [docs/plan.md](docs/plan.md).

## Status

Phase 1 of 6: the platform layer. Postgres (pgvector), Redis and the LiteLLM model gateway run on a local k3d cluster. Agents, tools, the control API and the dashboard come next.

## Run it locally

Needs Docker Desktop running, plus k3d, kubectl and Helm at the versions pinned in `mise.toml`. CI runs the same pinned versions.

```bash
brew install mise           # once per machine
mise trust && mise install  # installs the pinned k3d, kubectl and helm
cp .env.example .env        # then put your OpenRouter key in .env
make local-up               # create the cluster and install the platform layer
make smoke                  # verify the gateway end to end, including one model call
make status
make local-down             # delete the cluster
```

`make smoke` checks four things: the gateway is ready, an unauthenticated call is rejected, the `agent-default` model alias is registered, and a real completion travels gateway to OpenRouter and back.

## Layout

```
deploy/chart/agent-fleet   Helm chart for everything that runs in the cluster
deploy/local/k3d.yaml      Local cluster definition
scripts/                   Secret creation and smoke test
docs/plan.md               Approved plan
```

## Secrets

Your OpenRouter key lives only in `.env`, which is git-ignored. `scripts/create-secrets.sh` turns it into one Kubernetes Secret along with a generated gateway master key and Postgres password. The chart references that Secret and never renders secret values.
