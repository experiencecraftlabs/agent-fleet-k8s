# agent-fleet-k8s

A fleet of AI agents with tools, context and guardrails on Kubernetes, with a live dashboard and a web page to invoke them. The scenario is contact-center QA and after-call work on synthetic transcripts.

The approved plan and architecture are in [docs/plan.md](docs/plan.md).

## Status

Phase 4 of 6. Running today on a local k3d cluster and in CI, and deployable to DigitalOcean Kubernetes with one command:

- Platform layer: Postgres (pgvector), Redis, and the LiteLLM model gateway in front of OpenRouter.
- Agent fleet: a StatefulSet (`agent-0`, `agent-1`, ...) pulling tasks from a Redis Streams consumer group. Each agent calls the model with its own gateway key, which carries its own budget, rate limit and model allowlist.
- Recovery: a task claimed by an agent that dies is adopted by a peer. An agent the gateway refuses (budget spent, key rejected) hands its task back and steps aside.
- Tools: an MCP service with a policy and rubric search, a mock CCaaS interaction lookup, and a write tool. The write never executes directly; it becomes an approval request for a human. Each agent's profile can restrict which tools it sees.
- Control API and dashboard: a FastAPI service is the only way in (submit work, read fleet state, follow the event stream, approve or reject writes), protected by an API key. A React dashboard is served by nginx, which also proxies `/api` to the control API so the browser talks to one origin.
- Network policy: default deny, with one policy per allowed path.

Not built yet: durable history in Postgres, autoscaling, tracing, a public endpoint with TLS and single sign-on.

## Run it locally

Needs Docker Desktop running, plus k3d, kubectl and Helm at the versions pinned in `mise.toml`. CI runs the same pinned versions.

```bash
brew install mise           # once per machine
mise trust && mise install  # installs the pinned k3d, kubectl and helm
cp .env.example .env        # then put your OpenRouter key in .env
make local-up               # create the cluster and install the platform layer
make smoke                  # verify the stack end to end, including a real review
make open                   # dashboard on http://localhost:8080 (Ctrl-C to stop)
make key                    # print the key the dashboard asks for
make status
make local-down             # delete the cluster
```

`make smoke` checks the gateway (ready, rejects unauthenticated calls, model alias registered, a real completion reaches OpenRouter), then the fleet: agents are sending heartbeats, and a sample transcript put on the queue is picked up, scored through the gateway, and written back as a result.

Other targets: `make logs` tails the agents, `make test` runs the agent unit tests, `make status` shows what is running.

## Run it on managed Kubernetes

`make up` creates a three-node DigitalOcean Kubernetes cluster with Terraform and deploys the commit you are on, using the images CI published for that commit. `make down` destroys the cluster and then asks DigitalOcean what is still billable on the account.

```bash
# once: add DIGITALOCEAN_TOKEN to .env, then
mise install                # adds the pinned terraform
make up                     # about 6 to 8 minutes; billing starts
make smoke ENV=cloud        # same end-to-end checks, against the cloud cluster
make key ENV=cloud
make open ENV=cloud         # dashboard on http://localhost:8080 through a port-forward
make down                   # billing stops
```

Every other target takes `ENV=cloud` the same way (`status`, `logs`, `model`). The cluster's kubeconfig is written to `.kube/do.yaml` inside the repo, which is git-ignored, so your own kubeconfig is never touched. There is no public endpoint: access is by port-forward only.

## Network policy

Every pod starts with no network access. One policy then opens each path on the architecture diagram: agents reach only the queue, the gateway and the tool service; only the gateway may leave the cluster, and only on port 443; only the gateway reaches Postgres; only the dashboard reaches the control API. `make smoke` proves it by having an agent pod try, and fail, to connect to Postgres and the control API.

## The evaluation set

`deploy/chart/agent-fleet/files/calls.json` holds 40 synthetic calls: 5 call types x 4 compliance outcomes x 2 difficulties. Each has an answer key (expected disposition and which checks it misses) and a matching record in the mock CCaaS data.

The calls are composed from scripted segments by `dataset/build.py`, so a call's label follows from the segments it contains. `make dataset` regenerates the file; a unit test fails if the committed file and the builder disagree.

On the dashboard, "Queue all 40 sample calls" runs the set, and "Agreement with the answer key" shows how many finished reviews chose the expected disposition, split by difficulty, with a link to each disagreement.

## Choosing the model

Agents call an alias (`agent-default`), never a provider model. The gateway maps the alias to an OpenRouter route, so changing models never touches agent code.

- Default: `openrouter/free`, which lets OpenRouter pick any free model.
- One-off: `make local-up MODEL=<vendor>/<model>:free` (any model ID from openrouter.ai).
- Lasting, on your machine only: put `MODEL=<vendor>/<model>` in `.env`.
- Lasting, for everyone who clones: set `gateway.models` in `deploy/chart/agent-fleet/values-local.yaml`.
- Per agent: add a second alias under `gateway.models`, allow it in `agents.key.models`, and set `model` for that agent under `agents.profiles.overrides`.

`make model` shows what is live. Free models are capped per OpenRouter account (requests per minute and per day), so use a paid model for load tests and for the budget demo, where spend has to be non-zero.

## Layout

```
agent/                     Agent worker, its image and tests
api/                       Control API and tests
dashboard/                 React dashboard, served by nginx
tools/                     MCP tool service, knowledge documents and mock CCaaS data
deploy/chart/agent-fleet   Helm chart for everything that runs in the cluster
deploy/local/k3d.yaml      Local cluster definition
infra/terraform            The DigitalOcean cluster
dataset/                   Builder for the 40-call evaluation set
scripts/                   Secret creation and smoke test
samples/                   Synthetic call transcripts
docs/plan.md               Approved plan
```

## Secrets

Your OpenRouter key lives only in `.env`, which is git-ignored. `scripts/create-secrets.sh` turns it into one Kubernetes Secret along with a generated gateway master key and Postgres password. A second Secret holds one gateway key per agent. The chart references both and never renders secret values. An init container hands each agent only its own key, so an agent cannot read its peers' keys.
