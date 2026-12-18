# Agent fleet on Kubernetes

A fleet of AI agents with tools, context and guardrails, deployed on Kubernetes, with a dashboard to drive it and a labelled evaluation set to check what the agents decide.

The scenario is contact center quality review. Each task is a call transcript. An agent looks up the interaction record, searches the QA rubric and compliance policy, scores the call, and asks to file a disposition. A human approves or rejects that request before anything is filed.

It runs on a laptop with k3d and on DigitalOcean Kubernetes from the same Helm chart. All call data is synthetic.

## Architecture

```mermaid
flowchart LR
  caller[Browser or REST client] -->|port-forward| dash[Dashboard<br/>React on nginx]
  subgraph cluster[Kubernetes cluster]
    dash --> api[Control API<br/>FastAPI]
    api --> redis[(Redis Streams<br/>queue, live state, events)]
    redis --> agents[Agent fleet<br/>StatefulSet, 3 to 10]
    keda[KEDA autoscaler] -.->|reads queue depth| redis
    keda -.->|sets fleet size| agents
    agents --> tools[MCP tool service]
    agents --> gw[LiteLLM gateway<br/>one key and spend cap per agent]
    tools --> redis
    gw --> pg[(Postgres<br/>gateway keys and spend)]
  end
  gw -->|port 443 only| llm[OpenRouter]
```

| Workload | What it does |
|---|---|
| Dashboard | React app served by nginx, which also proxies `/api` so the browser talks to one origin |
| Control API | The only way in: submit work, read fleet state, follow the event stream, approve or reject writes. API key required |
| Redis | Task queue (Streams with a consumer group), live agent state, event log |
| Agent fleet | StatefulSet `agent-0` to `agent-9`, one image. Each agent pulls tasks, calls the model through the gateway and tools through MCP |
| KEDA | Sizes the fleet from the queue: between 3 and 10 agents. The only component not built in this repo, installed by the same `make` commands |
| MCP tool service | Policy and rubric search, a mock CCaaS interaction lookup, and a write tool that only ever creates an approval request |
| LiteLLM gateway | Maps model aliases to OpenRouter routes. Every agent has its own key with a spend cap, rate limit and model allowlist |
| Postgres | The gateway's keys and spend records |

Agents hold no database credentials and never call the control API. They emit events and results to Redis.

## Guardrails

**Gateway.** Each agent's key carries its own budget, rate limit and list of permitted models. An agent that exhausts its budget is refused by the gateway, hands its task back to the queue, and steps aside while its peers continue.

**Agent.** Each agent's profile limits which tools it can see, how many turns it may take and how long a task may run. The write tool never executes: it creates an approval request, and only a person's approval files the result. Notes containing account-number patterns are rejected. Malformed tool calls from a model provider are repaired and counted rather than failing the task.

**Cluster.** Every pod starts with no network access; one NetworkPolicy opens each path in the diagram. Only the gateway can leave the cluster, and only on port 443. The four services built here run as non-root with read-only root filesystems and no service-account tokens. An init container hands each agent only its own gateway key, so an agent cannot read its peers' keys.

`make smoke` proves the network policy by having an agent pod try, and fail, to reach Postgres and the control API.

## Scaling and recovery

**The fleet follows the queue.** KEDA reads two numbers from the task stream: calls waiting and calls in hand. It adds one agent for every four calls waiting, up to 10, and keeps one agent for every call in hand so that nobody busy is removed. After the queue has been quiet for a minute the fleet returns to 3. An agent that is removed finishes its call first.

**Agents can be killed on purpose.** Each seat on the dashboard has a Crash control that makes that agent exit abruptly, mid-task if it has one. `make kill AGENT=3` deletes the pod outright. Either way Kubernetes brings the agent back under the same name and another agent adopts the call it dropped. The dashboard needs no Kubernetes permissions for this: it leaves a note in Redis that the agent acts on.

- A working agent renews the lease on its task with every heartbeat. A task whose lease lapses for 20 seconds is adopted by another agent.
- A task that keeps failing is dead-lettered after three deliveries.
- If the tool service is unreachable, the agent returns the task to the queue instead of failing it.

## Evaluation set

`deploy/chart/agent-fleet/files/calls.json` holds 40 synthetic calls: 5 call types x 4 compliance outcomes x 2 difficulties. Each has an answer key and a matching record in the mock CCaaS data.

Calls are composed from scripted segments by `api/callgen.py`, so a call's label follows from the segments it contains, not from a judgement made afterwards. A unit test fails if the committed set and the composer disagree.

The dashboard can queue the whole set and reports how many reviews chose the expected disposition, split by difficulty, with each disagreement linked to its review. Reviews are scored on the disposition the agent actually filed for approval. Runs on different models are listed side by side with their agreement, average time and estimated cost.

Single runs so far, on the local cluster:

| Model | Agreed with the answer key | Notes |
|---|---|---|
| Claude Haiku 4.5 | 37 of 40 | No failures |
| gpt-oss-20b | 26 of 39 | One timeout. Before the tool-call repair, 12 of 40 failed on malformed tool names from the provider |

The same composer generates a single new call on demand, with its answer key held server-side until the review is in.

## Dashboard

- A statement of what the fleet does and where it is running, and a strip showing how many calls are waiting, being reviewed, awaiting a person, and filed.
- A seat per agent showing its state, current task, uptime and totals, with a Crash control. Seats the autoscaler has not filled are shown empty.
- Generate a call by type, or paste a transcript, and score it.
- A review view with the call beside the agent's steps, what each tool returned, what it asked to file, the answer key and the approve and reject controls.
- A model picker backed by a curated catalog with list prices and a note for and against each model. A change applies to the next task; no redeploy.
- Model, tokens and estimated cost for every review, each run of the set, and each agent.
- A live activity feed, and a control to clear all results.

Cost is an estimate: tokens multiplied by a list price recorded in `values.yaml`. The gateway holds actual spend.

## Run it locally

Needs Docker Desktop, and [mise](https://mise.jdx.dev) for the pinned k3d, kubectl, Helm and Terraform versions. CI uses the same pinned versions.

```bash
brew install mise
mise trust && mise install
cp .env.example .env        # add your OpenRouter key
make local-up               # create the cluster, build images, deploy
make smoke                  # end-to-end checks, including a real review
make key                    # prints the dashboard key
make open                   # dashboard on http://localhost:8080
make local-down             # delete the cluster
```

If a terminal cannot find `helm`, prefix the command: `mise exec -- make local-up`.

## Run it on managed Kubernetes

`make up` creates a three-node DigitalOcean Kubernetes cluster with Terraform and deploys the commit you have checked out, using the images CI published for that commit. `make down` destroys the cluster and then asks DigitalOcean what is still billable on the account.

```bash
# add DIGITALOCEAN_TOKEN to .env, then
make up                     # about 8 minutes; billing starts
make cloud-smoke
make cloud-key
make cloud-open             # dashboard on http://localhost:8080 through a port-forward
make cloud-deploy           # upgrade the cluster to the current commit
make down                   # billing stops
```

`make cloud-<target>` runs any target against the cloud cluster. The cluster's kubeconfig is written to `.kube/do.yaml` inside the repo, which is git-ignored, so your own kubeconfig is never touched. There is no public endpoint: access is by port-forward.

Postgres runs without a persistent volume and the stack creates no load balancer, so nothing is left behind after `make down`.

## Choosing models

Agents call a gateway alias, never a provider model ID. The catalog in `deploy/chart/agent-fleet/values.yaml` defines the aliases offered in the dashboard. `MODEL=<vendor>/<model>` in `.env` sets a default outside the catalog, and `AGENT_BUDGET_USD` sets the spend cap per agent.

## Tests and CI

- Unit tests for the agent, the tool service and the control API, with the model mocked and the real tool service in the loop.
- A CI job that builds the images, starts a k3d cluster, installs the chart and runs `make smoke`.
- Helm lint, Terraform validation and a typed dashboard build.

```bash
pip install -r agent/requirements-dev.txt -r api/requirements-dev.txt
make test
```

## What this is not

This is a working deployment on managed Kubernetes with synthetic data, not a production service. Known gaps:

- No public endpoint, TLS or single sign-on. Access is a port-forward and one shared API key.
- Redis and Postgres are single instances with no persistence or backup. Run history is lost on restart.
- Autoscaling covers the agents only. The cluster itself is a fixed three nodes, and the other services run one replica each.
- No tracing or metrics stack. The dashboard and the gateway's spend records are the only observability.
- Secrets are created by a script from a local `.env`, not managed by a secret store.
- Image tags are commit SHAs but images are not signed or scanned.
- Knowledge search is keyword matching over two short documents.

## Layout

```
agent/                     Agent worker, its image and tests
api/                       Control API, call composer and tests
dashboard/                 React dashboard, served by nginx
tools/                     MCP tool service, knowledge documents and mock CCaaS data
dataset/                   Rebuilds the evaluation set
deploy/chart/agent-fleet   Helm chart for everything in the cluster
deploy/local/k3d.yaml      Local cluster definition
infra/terraform            The DigitalOcean cluster
scripts/                   Secrets, smoke test, report, post-teardown billing check
docs/design.md             Design decisions and roadmap
```
