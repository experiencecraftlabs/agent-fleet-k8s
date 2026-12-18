import { useCallback, useEffect, useRef, useState } from "react";
import {
  Agent,
  AgentStat,
  Approval,
  Client,
  FleetEvent,
  FleetInfo,
  ModelInfo,
  Score,
  Summary,
  Task,
  TaskDetail,
  Unauthorized,
  makeClient,
} from "./api";

const SAMPLE = `[Synthetic call transcript. All names and numbers are invented.]
Interaction ID: INT-1001
Agent: Thank you for calling Northwind Utilities, this is Dana. This call may be recorded for quality. How can I help?
Customer: Hi, my bill doubled this month and nobody warned me.
Agent: I'm sorry about that. Can I get your account number?
Customer: It's 4471-2209.
Agent: Thanks. I can see a rate change took effect on the first, and your usage was up eleven percent. I can set up a payment plan over three months if that helps.
Customer: I guess. Nobody told me about the rate change though.
Agent: I understand. A notice went out by email in October. I've set up the plan; the first payment of 62 dollars is due on the fifteenth. Anything else?
Customer: No, that's it.
Agent: Thanks for calling Northwind.`;

const KEY_STORE = "fleet-api-key";

const CALL_TYPES: [string, string][] = [
  ["random", "Any call type"],
  ["billing", "Billing dispute"],
  ["outage", "Outage"],
  ["payment-plan", "Payment plan"],
  ["transfer", "Moving service"],
  ["cancellation", "Cancellation"],
];

const PLANTED: [string, string][] = [
  ["random", "Surprise me"],
  ["clean", "A compliant call"],
  ["no-disclosure", "Missing recording disclosure"],
  ["weak-verification", "Weak identity verification"],
  ["terms-or-promise", "Bad payment terms or an improper promise"],
];

function clock(ts: number | string | undefined): string {
  const n = Number(ts);
  if (!n) return "";
  return new Date(n * 1000).toLocaleTimeString([], { hour: "2-digit", minute: "2-digit", second: "2-digit", hour12: false });
}

/** Estimated dollars. Small amounts keep enough digits to be compared. */
function money(v: number | null | undefined): string {
  if (v === null || v === undefined) return "n/a";
  if (v === 0) return "$0";
  if (v >= 1) return `$${v.toFixed(2)}`;
  if (v >= 0.01) return `$${v.toFixed(3)}`;
  return `$${v.toFixed(5)}`;
}

function describe(e: FleetEvent): string {
  const d = e.data as Record<string, string | number | undefined>;
  switch (e.type) {
    case "task.submitted":
      return "Task submitted";
    case "task.started":
      return Number(d.attempt) > 1 ? `Picked up again (attempt ${d.attempt})` : "Picked up";
    case "task.completed":
      return `Completed in ${d.seconds}s, ${d.tool_calls ?? 0} tool calls`;
    case "task.failed":
      return `Failed: ${d.detail ?? d.reason}`;
    case "task.dead":
      return "Gave up after repeated deliveries";
    case "tool.started":
      return `Calling ${d.tool}`;
    case "tool.finished":
      return `${d.tool} returned`;
    case "agent.blocked":
      return `Refused: ${d.reason}. Task handed back`;
    case "agent.crashed":
      return e.task_id ? "Crashed on request, mid-review. A peer will adopt the call" : "Crashed on request";
    case "agent.online":
      return "Came online";
    case "agent.offline":
      return "Went offline";
    case "approval.requested":
      return `Asked to file ${d.interaction_id} as ${d.disposition}`;
    case "approval.approved":
      return `Approved ${d.interaction_id}`;
    case "approval.rejected":
      return `Rejected ${d.interaction_id}`;
    case "model.changed":
      return `Model switched to ${d.model}`;
    case "results.cleared":
      return "All results cleared";
    case "dataset.queued":
      return `Queued ${d.tasks} sample calls`;
    default:
      return e.type;
  }
}

function KeyGate({ onKey, rejected }: { onKey: (k: string) => void; rejected: boolean }) {
  const [value, setValue] = useState("");
  return (
    <main className="gate">
      <h1>Agent fleet</h1>
      <p>Enter the control API key to see the fleet.</p>
      <form
        onSubmit={(e) => {
          e.preventDefault();
          if (value.trim()) onKey(value.trim());
        }}
      >
        <label htmlFor="key">API key</label>
        <input id="key" type="password" autoFocus value={value} onChange={(e) => setValue(e.target.value)} />
        <button type="submit">Open dashboard</button>
      </form>
      {rejected && <p className="problem">That key was not accepted. Run `make key` to print the current one.</p>}
    </main>
  );
}

/** "up 40s", "up 12m", "up 3h": a restarted agent is easy to spot. */
function uptime(since: string | undefined, now: number): string {
  const s = Math.max(0, Math.round(now / 1000 - Number(since)));
  if (!since || Number.isNaN(s)) return "";
  if (s < 90) return `up ${s}s`;
  if (s < 5400) return `up ${Math.round(s / 60)}m`;
  return `up ${Math.round(s / 3600)}h`;
}

const SEAT_NOTE: Record<string, string> = {
  idle: "waiting for work",
  blocked: "refused by the gateway, stepping aside",
  crashed: "crashed, Kubernetes is restarting it",
};

function Seats({
  agents,
  stats,
  onCrash,
  capacity,
}: {
  agents: Agent[];
  stats: AgentStat[];
  onCrash: (name: string) => void;
  capacity: number;
}) {
  if (agents.length === 0) {
    return <p className="empty">No agents are reporting. Check that the fleet is running with `make status`.</p>;
  }
  const done = new Map(stats.map((s) => [s.agent, s]));
  const now = Date.now();
  return (
    <ol className="seats">
      {agents.map((a) => {
        const s = done.get(a.name);
        return (
          <li key={a.name} className={`seat seat-${a.state}`}>
            <span className="seat-name">{a.name}</span>
            <span className="seat-state">
              {a.state}
              {a.state !== "crashed" && <span className="seat-up"> {uptime(a.since, now)}</span>}
            </span>
            <span className="seat-task">{a.task_id || SEAT_NOTE[a.state] || ""}</span>
            <span className="seat-total">{s ? `${s.reviews} done, ${money(s.cost_usd)}` : "none done yet"}</span>
            <button
              type="button"
              className="quiet small seat-crash"
              disabled={a.state === "crashed"}
              title={`Make ${a.name} exit abruptly, to watch the fleet recover`}
              onClick={() => onCrash(a.name)}
            >
              Crash
            </button>
          </li>
        );
      })}
      {Array.from({ length: Math.max(0, capacity - agents.length) }, (_, i) => (
        <li key={`empty-${i}`} className="seat seat-empty">
          <span className="seat-state">not running</span>
          <span className="seat-task">starts when the queue grows</span>
        </li>
      ))}
    </ol>
  );
}

/** Where every call is on its way from sent to filed. */
function Pipeline({ summary, working }: { summary: Summary | null; working: number }) {
  const count = (k: string) => summary?.tasks[k] ?? 0;
  const stages: [string, number, string][] = [
    ["Waiting", summary?.queue.waiting ?? 0, "in the queue"],
    ["Being reviewed", working, "an agent is on it"],
    ["Needs a person", summary?.approvals_pending ?? 0, "agent asked to file"],
    ["Filed", summary?.filed ?? 0, "approved by a person"],
  ];
  return (
    <section className="pipeline" aria-label="Where calls are">
      <ol>
        {stages.map(([label, n, note]) => (
          <li key={label}>
            <span className="stage-n">{n}</span>
            <span className="stage-label">{label}</span>
            <span className="stage-note">{note}</span>
          </li>
        ))}
      </ol>
      <dl className="aside">
        <div>
          <dt>Reviewed</dt>
          <dd>{count("completed")}</dd>
        </div>
        <div>
          <dt>Failed</dt>
          <dd>{count("failed") + count("dead")}</dd>
        </div>
        <div>
          <dt>Rejected</dt>
          <dd>{summary?.rejected ?? 0}</dd>
        </div>
        <div>
          <dt>Tokens</dt>
          <dd>{(summary?.tokens ?? 0).toLocaleString()}</dd>
        </div>
        <div>
          <dt>Est. cost</dt>
          <dd>{money(summary?.cost_usd ?? 0)}</dd>
        </div>
      </dl>
    </section>
  );
}

function Submit({ client, onSubmitted, setSize }: { client: Client; onSubmitted: (id: string) => void; setSize: number }) {
  const [text, setText] = useState("");
  const [busy, setBusy] = useState(false);
  const [problem, setProblem] = useState("");
  const [note, setNote] = useState("");
  const [kind, setKind] = useState("random");
  const [planted, setPlanted] = useState("random");

  async function generate() {
    setBusy(true);
    setProblem("");
    setNote("");
    try {
      const made = await client.generate(kind, planted);
      setText(made.transcript);
      setNote(`New ${made.type} call ${made.interaction_id}. Its answer key stays hidden until the review is in.`);
    } catch (err) {
      setProblem(err instanceof Error ? err.message : "A call could not be generated.");
    } finally {
      setBusy(false);
    }
  }

  async function sendSet() {
    setBusy(true);
    setProblem("");
    try {
      const { queued } = await client.queueSet();
      setNote(`Queued ${queued} sample calls.`);
    } catch (err) {
      setProblem(err instanceof Error ? err.message : "The sample calls could not be queued.");
    } finally {
      setBusy(false);
    }
  }

  async function send() {
    setBusy(true);
    setProblem("");
    try {
      const { task_id } = await client.submit(text);
      setText("");
      setNote("");
      onSubmitted(task_id);
    } catch (err) {
      setProblem(err instanceof Error ? err.message : "The task could not be queued.");
    } finally {
      setBusy(false);
    }
  }

  return (
    <section className="panel">
      <h2>Send a call for review</h2>
      <p className="help">Generate a synthetic call or paste a transcript. The next free agent picks it up.</p>
      <div className="row">
        <label>
          Call type
          <select value={kind} onChange={(e) => setKind(e.target.value)}>
            {CALL_TYPES.map(([v, l]) => (
              <option key={v} value={v}>
                {l}
              </option>
            ))}
          </select>
        </label>
        <label>
          What is planted in it
          <select value={planted} onChange={(e) => setPlanted(e.target.value)}>
            {PLANTED.map(([v, l]) => (
              <option key={v} value={v}>
                {l}
              </option>
            ))}
          </select>
        </label>
        <button type="button" className="quiet generate" onClick={generate} disabled={busy}>
          Generate a call
        </button>
      </div>
      <textarea
        aria-label="Call transcript"
        placeholder="Generate a call above, or paste a transcript that includes its Interaction ID."
        value={text}
        onChange={(e) => setText(e.target.value)}
        rows={7}
      />
      <div className="row">
        <button type="button" onClick={send} disabled={busy || !text.trim()}>
          Score this call
        </button>
        <button type="button" className="quiet" onClick={() => setText(SAMPLE)}>
          Use the sample call
        </button>
        {setSize > 0 && (
          <button type="button" className="quiet" onClick={sendSet} disabled={busy}>
            Queue all {setSize} sample calls
          </button>
        )}
      </div>
      {note && <p className="note">{note}</p>}
      {problem && <p className="problem">{problem}</p>}
    </section>
  );
}

function Tasks({ tasks, selected, onSelect }: { tasks: Task[]; selected: string; onSelect: (id: string) => void }) {
  return (
    <section className="panel">
      <h2>Reviews</h2>
      {tasks.length === 0 ? (
        <p className="empty">Nothing has been sent yet. Generate a call above and score it to watch an agent work.</p>
      ) : (
        <>
          <p className="help">Open a review to see the call, each step the agent took, and what it asked to file.</p>
          <table>
            <thead>
              <tr>
                <th>Call</th>
                <th>Status</th>
                <th>Agent decided</th>
                <th>Agent</th>
                <th>Model</th>
                <th className="num">Seconds</th>
                <th className="num">Est. cost</th>
              </tr>
            </thead>
            <tbody>
              {tasks.map((t) => (
                <tr key={t.task_id} className={t.task_id === selected ? "selected" : ""}>
                  <td>
                    <button type="button" className="link" onClick={() => onSelect(t.task_id)}>
                      {t.interaction_id || t.task_id}
                    </button>
                  </td>
                  <td>
                    <span className={`status status-${t.status}`}>{t.status}</span>
                  </td>
                  <td>
                    {t.decision}
                    {t.agrees === true && <span className="mark mark-yes"> matches key</span>}
                    {t.agrees === false && <span className="mark mark-no"> differs from key</span>}
                  </td>
                  <td>{t.agent || ""}</td>
                  <td>{t.model_name || ""}</td>
                  <td className="num">{t.seconds ?? ""}</td>
                  <td className="num">{t.tokens_in ? money(t.cost_usd) : ""}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </>
      )}
    </section>
  );
}

const TOOL_STEP: Record<string, string> = {
  get_interaction: "Looked up the interaction record",
  search_knowledge: "Searched the rubric and policy",
  file_disposition: "Asked to file the result",
};

function Transcript({ text }: { text: string }) {
  const lines = text.split("\n").filter((l) => l.trim());
  return (
    <div className="transcript">
      {lines.map((line, i) => {
        const turn = /^(Agent|Customer):\s*(.*)$/.exec(line);
        if (!turn) {
          return (
            <p key={i} className="meta">
              {line}
            </p>
          );
        }
        return (
          <p key={i} className={turn[1] === "Agent" ? "turn turn-agent" : "turn"}>
            <span className="speaker">{turn[1]}</span>
            {turn[2]}
          </p>
        );
      })}
    </div>
  );
}

function Detail({
  detail,
  client,
  refresh,
  onClose,
}: {
  detail: TaskDetail;
  client: Client;
  refresh: () => void;
  onClose: () => void;
}) {
  const [problem, setProblem] = useState("");

  useEffect(() => {
    const onKey = (e: KeyboardEvent) => e.key === "Escape" && onClose();
    window.addEventListener("keydown", onKey);
    return () => window.removeEventListener("keydown", onKey);
  }, [onClose]);

  async function decide(decision: "approve" | "reject") {
    if (!detail.approval) return;
    setProblem("");
    try {
      await client.decide(detail.approval.approval_id, decision);
    } catch (err) {
      setProblem(err instanceof Error ? err.message : "The decision was not saved.");
    }
    refresh();
  }

  const steps = detail.events.filter((e) => e.type !== "tool.started");
  const agree = detail.expected && detail.got ? detail.expected.disposition === detail.got : null;

  return (
    <div className="review-backdrop" onClick={onClose}>
      <section className="review" role="dialog" aria-modal="true" aria-label={`Review ${detail.task_id}`} onClick={(e) => e.stopPropagation()}>
        <div className="row spread">
          <h2>
            {detail.interaction_id ?? detail.task_id}
            <span className={`status status-${detail.status}`}> {detail.status}</span>
          </h2>
          <button type="button" className="quiet" onClick={onClose}>
            Close
          </button>
        </div>

        {(detail.got || detail.expected) && (
          <dl className={agree === null ? "verdict" : agree ? "verdict verdict-agree" : "verdict verdict-differ"}>
            <div>
              <dt>Agent chose</dt>
              <dd>{detail.got || "no disposition"}</dd>
            </div>
            {detail.expected && (
              <div>
                <dt>Answer key</dt>
                <dd>
                  {detail.expected.disposition}
                  <span className="because">
                    {detail.expected.misses.length > 0 ? ` (missed: ${detail.expected.misses.join(", ")})` : " (no compliance misses)"}
                  </span>
                </dd>
              </div>
            )}
            {agree !== null && (
              <div>
                <dt>Result</dt>
                <dd>{agree ? "Agrees" : "Differs"}</dd>
              </div>
            )}
          </dl>
        )}

        <div className="review-cols">
          <div>
            <h3>The call</h3>
            {detail.input ? <Transcript text={detail.input} /> : <p className="empty">This task was queued without its transcript being kept.</p>}
          </div>

          <div>
            <h3>What the agent did</h3>
            <ol className="steps">
              {steps.map((e) => {
                const tool = String(e.data.tool ?? "");
                if (e.type === "tool.finished") {
                  return (
                    <li key={e.id}>
                      <details>
                        <summary>
                          <time>{clock(e.ts)}</time> {TOOL_STEP[tool] ?? `Used ${tool}`}
                        </summary>
                        <pre className="tool-result">{String(e.data.result ?? "")}</pre>
                      </details>
                    </li>
                  );
                }
                return (
                  <li key={e.id}>
                    <time>{clock(e.ts)}</time> {describe(e)}
                    {e.agent ? ` (${e.agent})` : ""}
                  </li>
                );
              })}
            </ol>

            {detail.approval && (
              <div className="filed">
                <h3>What it asked to file</h3>
                <p className="ask">
                  <strong>{detail.approval.disposition}</strong>, QA score {detail.approval.qa_score} of 5
                </p>
                <p className="notes">{detail.approval.notes}</p>
                {detail.approval.status === "pending" ? (
                  <div className="row">
                    <button type="button" onClick={() => decide("approve")}>
                      Approve
                    </button>
                    <button type="button" className="quiet" onClick={() => decide("reject")}>
                      Reject
                    </button>
                    <span className="empty">Nothing is filed until you approve.</span>
                  </div>
                ) : (
                  <p>
                    <span className={`status status-${detail.approval.status}`}>{detail.approval.status}</span> by the operator
                  </p>
                )}
                {problem && <p className="problem">{problem}</p>}
              </div>
            )}

            {detail.error && <p className="problem">{detail.error}</p>}
            {detail.output && (
              <>
                <h3>Its written review</h3>
                <pre>{detail.output}</pre>
              </>
            )}
            <p className="footnote">
              {detail.model_name ? `${detail.model_name}: ` : ""}
              {detail.tool_calls ?? 0} tool calls, {(Number(detail.tokens_in ?? 0) + Number(detail.tokens_out ?? 0)).toLocaleString()} tokens (
              {Number(detail.tokens_in ?? 0).toLocaleString()} in, {Number(detail.tokens_out ?? 0).toLocaleString()} out), estimated{" "}
              {money(detail.cost_usd)}, {detail.seconds ?? "?"} seconds
              {detail.agent ? `, by ${detail.agent}` : ""}
              {Number((detail as Record<string, unknown>).repaired_tool_names ?? 0) > 0 ? ", malformed tool call repaired" : ""}
            </p>
          </div>
        </div>
      </section>
    </div>
  );
}

function Approvals({ approvals, client, refresh }: { approvals: Approval[]; client: Client; refresh: () => void }) {
  const [problem, setProblem] = useState("");
  const pending = approvals.filter((a) => a.status === "pending");
  const decided = approvals.filter((a) => a.status !== "pending").slice(0, 5);

  async function decide(id: string, decision: "approve" | "reject") {
    setProblem("");
    try {
      await client.decide(id, decision);
    } catch (err) {
      setProblem(err instanceof Error ? err.message : "The decision was not saved.");
    }
    refresh();
  }

  return (
    <section className="panel">
      <h2>Needs a person</h2>
      <p className="help">Agents can only ask. Nothing is filed until someone approves it, here or inside the review.</p>
      {pending.length === 0 && <p className="empty">Nothing is waiting.</p>}
      <ul className="approvals">
        {pending.slice(0, 3).map((a) => (
          <li key={a.approval_id}>
            <p className="ask">
              File <strong>{a.interaction_id}</strong> as <strong>{a.disposition}</strong>, QA score {a.qa_score} of 5
            </p>
            <p className="notes">{a.notes}</p>
            <div className="row">
              <button type="button" onClick={() => decide(a.approval_id, "approve")}>
                Approve
              </button>
              <button type="button" className="quiet" onClick={() => decide(a.approval_id, "reject")}>
                Reject
              </button>
            </div>
          </li>
        ))}
      </ul>
      {pending.length > 3 && <p className="empty">and {pending.length - 3} more waiting.</p>}
      {problem && <p className="problem">{problem}</p>}
      {decided.length > 0 && (
        <>
          <h3>Recent decisions</h3>
          <ul className="decided">
            {decided.map((a) => (
              <li key={a.approval_id}>
                <span className={`status status-${a.status}`}>{a.status}</span> {a.interaction_id} as {a.disposition}
              </li>
            ))}
          </ul>
        </>
      )}
    </section>
  );
}

function Accuracy({ score, runs, onSelect }: { score: Score | null; runs: Score[]; onSelect: (id: string) => void }) {
  if (!score || score.total === 0) return null;
  const wrong = score.wrong ?? [];
  return (
    <section className="panel">
      <h2>How well the agents decide</h2>
      <p className="help">The 40 sample calls carry an answer key. This compares what the agents decided with it.</p>
      <p className="empty">
        Latest run, on {score.model_name || "an unnamed model"}: estimated {money(score.cost_usd)}, {score.avg_seconds} seconds a review.
      </p>
      {score.scored === 0 ? (
        <p className="empty">Sample calls are queued. Results appear as reviews finish.</p>
      ) : (
        <p className="agreement">
          <strong>
            {score.correct} of {score.scored}
          </strong>{" "}
          finished reviews chose the expected disposition
          {score.unfinished > 0 ? `, with ${score.unfinished} still to finish` : ""}.
        </p>
      )}
      {score.failed > 0 && (
        <p className="problem">
          {score.failed} reviews failed and are not scored:{" "}
          {Object.entries(score.failure_reasons)
            .map(([why, n]) => `${n} ${why}`)
            .join("; ")}
        </p>
      )}
      {Object.keys(score.by_difficulty).length > 0 && (
        <ul className="decided">
          {Object.entries(score.by_difficulty).map(([level, s]) => (
            <li key={level}>
              {level} calls: {s.correct} of {s.total}
            </li>
          ))}
        </ul>
      )}
      {runs.length > 1 && (
        <>
          <h3>Runs so far</h3>
          <table>
            <thead>
              <tr>
                <th>Model</th>
                <th className="num">Agreed</th>
                <th className="num">Failed</th>
                <th className="num">Avg seconds</th>
                <th className="num">Est. cost</th>
              </tr>
            </thead>
            <tbody>
              {runs.map((r) => (
                <tr key={r.run}>
                  <td>{r.model_name || "unnamed"}</td>
                  <td className="num">
                    {r.correct} of {r.scored}
                  </td>
                  <td className="num">{r.failed || ""}</td>
                  <td className="num">{r.avg_seconds}</td>
                  <td className="num">{money(r.cost_usd)}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </>
      )}
      {wrong.length > 0 && (
        <>
          <h3>Where the agents disagreed</h3>
          <ul className="decided">
            {wrong.slice(0, 12).map((w) => (
              <li key={w.task_id}>
                <button type="button" className="link" onClick={() => onSelect(w.task_id)}>
                  {w.interaction_id}
                </button>{" "}
                expected {w.expected}, agent chose {w.got}
              </li>
            ))}
          </ul>
        </>
      )}
    </section>
  );
}

function ModelPicker({ models, current, onChoose }: { models: ModelInfo[]; current: string; onChoose: (id: string) => void }) {
  if (models.length === 0) return null;
  const chosen = models.find((m) => m.id === current);
  return (
    <section className="panel model">
      <label className="model-select">
        Model the fleet uses next
        <select value={current} onChange={(e) => onChoose(e.target.value)}>
          {models.map((m) => (
            <option key={m.id} value={m.id}>
              {m.name}
              {m.configured ? " (set in .env)" : ""}
            </option>
          ))}
        </select>
      </label>
      {chosen && (
        <dl className="model-facts">
          <div>
            <dt>List price per million tokens</dt>
            <dd>
              {chosen.input_per_m === null ? "not listed" : `$${chosen.input_per_m} in, $${chosen.output_per_m} out`}
            </dd>
          </div>
          {chosen.plus && (
            <div>
              <dt>For</dt>
              <dd>{chosen.plus}</dd>
            </div>
          )}
          {chosen.minus && (
            <div>
              <dt>Against</dt>
              <dd>{chosen.minus}</dd>
            </div>
          )}
        </dl>
      )}
    </section>
  );
}

function AgentStats({ stats }: { stats: AgentStat[] }) {
  if (stats.length === 0) return null;
  return (
    <section className="panel">
      <h2>By agent</h2>
      <table>
        <thead>
          <tr>
            <th>Agent</th>
            <th className="num">Reviews</th>
            <th className="num">Failed</th>
            <th className="num">Avg tokens</th>
            <th className="num">Avg seconds</th>
            <th className="num">Est. cost</th>
          </tr>
        </thead>
        <tbody>
          {stats.map((a) => (
            <tr key={a.agent}>
              <td>{a.agent}</td>
              <td className="num">{a.reviews}</td>
              <td className="num">{a.failed || ""}</td>
              <td className="num">{a.avg_tokens.toLocaleString()}</td>
              <td className="num">{a.avg_seconds}</td>
              <td className="num">{money(a.cost_usd)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </section>
  );
}

function Feed({ events, live }: { events: FleetEvent[]; live: boolean }) {
  return (
    <section className="panel">
      <div className="row spread">
        <h2>Activity</h2>
        <span className={live ? "live on" : "live"}>{live ? "live" : "reconnecting"}</span>
      </div>
      {events.length === 0 && <p className="empty">Activity appears here as agents work.</p>}
      <ol className="feed">
        {events.map((e) => (
          <li key={e.id}>
            <time>{clock(e.ts)}</time>
            <span className="who">{e.agent || "control"}</span>
            <span>
              {describe(e)}
              {e.task_id && !e.type.startsWith("approval") ? ` (${e.task_id})` : ""}
            </span>
          </li>
        ))}
      </ol>
    </section>
  );
}

function Dashboard({ client, onUnauthorized }: { client: Client; onUnauthorized: () => void }) {
  const [agents, setAgents] = useState<Agent[]>([]);
  const [tasks, setTasks] = useState<Task[]>([]);
  const [approvals, setApprovals] = useState<Approval[]>([]);
  const [summary, setSummary] = useState<Summary | null>(null);
  const [score, setScore] = useState<Score | null>(null);
  const [runs, setRuns] = useState<Score[]>([]);
  const [stats, setStats] = useState<AgentStat[]>([]);
  const [models, setModels] = useState<ModelInfo[]>([]);
  const [model, setModel] = useState("");
  const [info, setInfo] = useState<FleetInfo | null>(null);
  const [setSize, setSetSize] = useState(0);
  const [events, setEvents] = useState<FleetEvent[]>([]);
  const [live, setLive] = useState(false);
  const [selected, setSelected] = useState("");
  const [detail, setDetail] = useState<TaskDetail | null>(null);
  const [problem, setProblem] = useState("");
  const selectedRef = useRef(selected);
  selectedRef.current = selected;

  const refresh = useCallback(async () => {
    try {
      const [a, t, p, s, sc, rn, st, md] = await Promise.all([
        client.agents(),
        client.tasks(),
        client.approvals(),
        client.summary(),
        client.score(),
        client.runs(),
        client.agentStats(),
        client.models(),
      ]);
      setScore(sc);
      setRuns(rn);
      setStats(st);
      setModels(md.models);
      setModel(md.current);
      setAgents(a);
      setTasks(t);
      setApprovals(p);
      setSummary(s);
      setProblem("");
      if (selectedRef.current) setDetail(await client.task(selectedRef.current));
    } catch (err) {
      if (err instanceof Unauthorized) onUnauthorized();
      else setProblem("The control API is not answering. Retrying.");
    }
  }, [client, onUnauthorized]);

  useEffect(() => {
    client.dataset().then((d) => setSetSize(d.calls)).catch(() => setSetSize(0));
    client.info().then(setInfo).catch(() => setInfo(null));
  }, [client]);

  useEffect(() => {
    refresh();
    const timer = setInterval(refresh, 2000);
    return () => clearInterval(timer);
  }, [refresh]);

  useEffect(() => {
    const stop = new AbortController();
    let cancelled = false;
    (async () => {
      while (!cancelled) {
        try {
          setLive(true);
          await client.follow((e) => setEvents((prev) => [e, ...prev.filter((x) => x.id !== e.id)].slice(0, 80)), stop.signal);
        } catch (err) {
          if (err instanceof Unauthorized) return onUnauthorized();
        }
        setLive(false);
        if (!cancelled) await new Promise((r) => setTimeout(r, 2000));
      }
    })();
    return () => {
      cancelled = true;
      stop.abort();
    };
  }, [client, onUnauthorized]);

  async function select(id: string) {
    setSelected(id);
    history.replaceState(null, "", `#review=${encodeURIComponent(id)}`);
    try {
      setDetail(await client.task(id));
    } catch {
      setDetail(null);
    }
  }

  const closeDetail = useCallback(() => {
    setSelected("");
    setDetail(null);
    history.replaceState(null, "", location.pathname);
  }, []);

  useEffect(() => {
    const id = decodeURIComponent(location.hash.replace(/^#review=/, ""));
    if (id && location.hash.startsWith("#review=")) select(id);
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, []);

  async function chooseModel(id: string) {
    setModel(id);
    try {
      await client.chooseModel(id);
    } catch {
      setProblem("The model could not be changed.");
    }
    refresh();
  }

  async function crash(name: string) {
    try {
      await client.crash(name);
      await refresh();
    } catch {
      setProblem(`${name} could not be told to crash.`);
    }
  }

  async function clearAll() {
    if (!window.confirm("Clear every review, approval and event? Agents and the chosen model are kept.")) return;
    closeDetail();
    try {
      await client.reset();
      setEvents([]);
    } catch {
      setProblem("Results could not be cleared.");
    }
    refresh();
  }

  const working = agents.filter((a) => a.state === "working").length;

  const scales = info !== null && info.max_agents > 0;

  return (
    <main className="dash">
      <header>
        <div className="title">
          <h1>Agent fleet</h1>
          <p className="purpose">
            AI agents review contact center calls for quality and compliance. Every agent works through the same tools and spending
            limits, and nothing an agent decides is filed until a person approves it.
          </p>
          <p className="where">
            {agents.length} {agents.length === 1 ? "agent" : "agents"} running on {info?.environment || "Kubernetes"}
            {scales && `, scaling between ${info.min_agents} and ${info.max_agents} with the queue`}
            <button type="button" className="quiet small" onClick={clearAll}>
              Clear all results
            </button>
          </p>
        </div>
      </header>

      {problem && <p className="problem banner">{problem}</p>}

      <Pipeline summary={summary} working={working} />

      <section className="fleet">
        <div className="row spread">
          <h2>The fleet</h2>
          <p className="help">
            Each seat is one agent in its own pod.
            {scales && " Seats fill as the queue grows and empty again once it has been quiet for a while."} Crash one while it
            works: Kubernetes restarts it and another agent finishes its call.
          </p>
        </div>
        <Seats agents={agents} stats={stats} onCrash={crash} capacity={scales ? info.max_agents : 0} />
        <ModelPicker models={models} current={model} onChoose={chooseModel} />
      </section>

      {detail && <Detail detail={detail} client={client} refresh={refresh} onClose={closeDetail} />}

      <div className="columns">
        <div className="col">
          <Submit client={client} onSubmitted={select} setSize={setSize} />
          <Tasks tasks={tasks} selected={selected} onSelect={select} />
        </div>
        <div className="col">
          <Approvals approvals={approvals} client={client} refresh={refresh} />
          <Accuracy score={score} runs={runs} onSelect={select} />
          <AgentStats stats={stats} />
          <Feed events={events} live={live} />
        </div>
      </div>
    </main>
  );
}

export default function App() {
  const [key, setKey] = useState(() => sessionStorage.getItem(KEY_STORE) ?? "");
  const [rejected, setRejected] = useState(false);
  const [client, setClient] = useState<Client | null>(() => (key ? makeClient(key) : null));

  const accept = (k: string) => {
    sessionStorage.setItem(KEY_STORE, k);
    setKey(k);
    setRejected(false);
    setClient(makeClient(k));
  };

  const unauthorized = useCallback(() => {
    sessionStorage.removeItem(KEY_STORE);
    setKey("");
    setClient(null);
    setRejected(true);
  }, []);

  if (!client) return <KeyGate onKey={accept} rejected={rejected} />;
  return <Dashboard client={client} onUnauthorized={unauthorized} />;
}
