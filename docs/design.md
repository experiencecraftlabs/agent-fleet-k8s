# Design decisions and roadmap

## Decisions

**One image, a StatefulSet, stable identities.** Agents are `agent-0` to `agent-9` rather than anonymous replicas, so the dashboard, the gateway keys and the spend records can all refer to a specific agent. Per-agent overrides (tools, turn limits, budget) are keyed by pod name.

**A queue between the front door and the agents.** Tasks go onto a Redis Stream with a consumer group. That gives at-least-once delivery, adoption of work abandoned by a dead pod, and a queue depth to scale on.

**Agents never see a provider model ID.** They call a gateway alias. Changing models is a gateway mapping, and a task can name the alias it should run on, which is how the dashboard switches models without a redeploy.

**Spend is capped where the money is spent.** Budgets live on per-agent gateway keys, not in agent code, so a misbehaving agent cannot exceed its cap.

**Writes are requests, not actions.** The tool the model can call to file a result only creates an approval request. The control API performs the write, and only when a person approves.

**Agents hold no database credentials.** They write events and results to Redis only. Postgres is reachable from the gateway alone, enforced by NetworkPolicy.

**Postgres, Redis and the gateway are templated in this chart.** No third-party charts, so the stack does not depend on another project's chart or image policy.

**No persistent volumes and no load balancer.** Tearing the cluster down leaves nothing billable behind. The cost is that state does not survive a restart, which is acceptable for a deployment that is rebuilt on demand.

**Labels by construction.** Evaluation calls are composed from scripted segments, so each answer key follows from what the call contains. The alternative, model-written calls, gives more variety and no trustworthy key.

**Kubernetes Agent Sandbox was left out deliberately.** It targets isolated agents that execute untrusted code. These agents call a fixed set of tools and execute nothing.

## Roadmap

1. Autoscale the fleet on queue lag with KEDA, and a load test to show it.
2. Persist events to Postgres for durable run history; move knowledge search to pgvector.
3. Tracing with Phoenix and cluster metrics with Prometheus and Grafana.
4. A public endpoint with TLS and single sign-on.
5. GitOps delivery with Argo CD.
6. Model-reworded evaluation calls that keep the label-bearing lines verbatim, for variety without losing the answer key.
