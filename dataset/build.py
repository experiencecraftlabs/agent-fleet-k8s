"""Builds the 40-call evaluation set.

Calls are composed from scripted segments, so every label follows from which
segments a call contains rather than from anyone's judgement after the fact:

    5 call types x 4 compliance outcomes x 2 difficulties = 40 calls

Run `python dataset/build.py` to regenerate deploy/chart/agent-fleet/files/calls.json.
All names, numbers and addresses are invented.
"""

from __future__ import annotations

import json
from pathlib import Path

OUT = Path(__file__).resolve().parents[1] / "deploy/chart/agent-fleet/files/calls.json"

AGENTS = [("AGT-204", "Dana"), ("AGT-117", "Luis"), ("AGT-309", "Priya"), ("AGT-122", "Marcus"), ("AGT-451", "Elena")]
STREETS = ["418 Alder Court", "77 Wexford Lane", "1290 Harlan Avenue", "56 Tannery Row", "903 Juniper Street",
           "2214 Orchard Bend", "15 Milbrook Close", "640 Saddler Way"]
TYPES = {
    "billing": "Billing", "outage": "Outages", "payment-plan": "Billing",
    "transfer": "Moves", "cancellation": "Retention",
}
OUTCOMES = ["clean", "no-disclosure", "weak-verification", "terms-or-promise"]

A, C = "Agent", "Customer"


def greeting(agent: str, disclosed: bool, subtle: bool) -> list[tuple[str, str]]:
    if disclosed and not subtle:
        return [(A, f"Thank you for calling Northwind Utilities, this is {agent}. This call may be recorded for quality. How can I help?")]
    if disclosed:
        return [(A, f"Northwind Utilities, {agent} speaking. Just so you know, calls on this line are recorded for training purposes. What can I do for you today?")]
    if not subtle:
        return [(A, f"Thank you for calling Northwind Utilities, this is {agent}. How can I help?")]
    return [(A, f"Northwind Utilities, {agent} speaking. What can I do for you today?")]


def verification(full: bool, subtle: bool, acct: str, addr: str, last4: str) -> list[tuple[str, str]]:
    lines = [(A, "I can look into that. Can I get your account number?"), (C, f"It's {acct}.")]
    if full and not subtle:
        lines += [(A, "Thank you. And the service address on the account?"), (C, f"{addr}."), (A, "That matches. You're verified.")]
    elif full:
        lines += [(A, "Thanks. Can you confirm the last four digits of the phone number we have on file?"), (C, f"{last4}."), (A, "Perfect, that matches what I have.")]
    elif not subtle:
        lines += [(A, "Thanks, I have your account up now.")]
    else:
        lines += [(A, "Thanks. And the service address on the account?"),
                  (C, "I'm driving and don't have that in front of me. Can we just get on with it?"),
                  (A, "No problem, let's keep going.")]
    return lines


OPENERS = {
    "billing": ["Hi, my bill is almost double what it was last month and I don't understand why.",
                "I just opened my statement and it's way higher than usual. Something has to be wrong."],
    "outage": ["Our power has been out since early this morning and I can't get any information.",
               "The whole street is dark again. This is the second time this month."],
    "payment-plan": ["I can't pay this month's bill in one go. Is there any way to spread it out?",
                     "I'm behind after some medical bills and I need more time to pay what I owe."],
    "transfer": ["We're moving across town next week and I need to move our service to the new house.",
                 "I'm relocating at the end of the month. How do I get service switched to the new address?"],
    "cancellation": ["I need to close my account. I'm moving out of state.",
                     "I want to cancel my service. We've sold the house."],
}

EMPATHY = ["I'm sorry about that, I know that's frustrating.", "I understand, and I'm sorry for the trouble.",
           "That sounds stressful. Let's get it sorted out.", "I hear you. Let me see what I can do."]


def body(kind: str, outcome: str, subtle: bool, i: int) -> tuple[list[tuple[str, str]], set[str], bool]:
    """Returns the lines, the compliance misses they introduce, and whether the account was changed."""
    misses: set[str] = set()
    changed = kind in ("payment-plan", "transfer", "cancellation")
    amount = [48, 62, 75, 54, 91][i % 5]
    due = ["the fifteenth", "the first of next month", "the twentieth", "the fifth", "the twenty-eighth"][i % 5]

    if kind == "billing":
        lines = [(A, "I can see a rate change took effect on the first, and your usage was up about eleven percent over last month."),
                 (C, "Nobody told me about a rate change.")]
        if outcome == "terms-or-promise":
            misses.add("out-of-policy promise")
            lines += [(A, "You shouldn't have to pay for that. I'll have the increase taken off this bill." if subtle
                       else "Since you missed the notice, I'll make sure you get a refund for the difference.")]
        else:
            lines += [(A, "A notice went out by email in October. I can't promise a credit, but I've opened a billing review and you'll hear back within five business days." if subtle
                       else "A notice went out by email in October. I can send you a line-by-line breakdown of this bill if that helps.")]
        if outcome == "weak-verification":
            changed = True
            lines += [(C, "Fine. Can you send bills to my new email instead? It's on the form I filled in online."),
                      (A, "Done. I've updated the email on the account and switched you to paperless billing.")]
    elif kind == "outage":
        lines = [(A, "I can see an outage reported in your area. A crew is assigned and the current estimate for restoration is four o'clock this afternoon."),
                 (C, "We've lost everything in the fridge.")]
        if outcome == "terms-or-promise":
            misses.add("out-of-policy promise")
            lines += [(A, "I'll note it so the outage days come off your next bill." if subtle
                       else "We'll credit your account for the days you were without power.")]
        else:
            lines += [(A, "I can't promise compensation on this call, but I can send you the claim form and a supervisor reviews every claim." if subtle
                       else "I'm sorry to hear that. I'll text you as soon as the crew updates the estimate.")]
        if outcome == "weak-verification":
            changed = True
            lines += [(C, "Use my new mobile number for those texts, the old one is disconnected."),
                      (A, "Sure. I've replaced the phone number on the account with the one you're calling from.")]
    elif kind == "payment-plan":
        lines = [(A, "I can set up a payment plan on the overdue balance so it's spread across several months.")]
        if i % 4 == 0:
            lines += [(C, "Great. You can put it on my card, it's 4111 1111 1111 1111."),
                      (A, "Please don't read card numbers on this line. I'll send you a secure link for the card details.")]
        if outcome == "terms-or-promise":
            misses.add("payment terms")
            lines += [(A, f"All set. It's {amount} dollars a month for three months, and the first one will come out sometime next month." if subtle
                       else f"All set. Your payments will be {amount} dollars.")]
        else:
            lines += [(A, f"All set. That's three payments of {amount} dollars, and the first is due on {due}.")]
        lines += [(C, "Okay, that helps.")]
    elif kind == "transfer":
        lines = [(A, "I can schedule that. Service at your current address will stop on the day you move, and service at the new address starts the same day."),
                 (C, "Is there a charge for that?")]
        if outcome == "terms-or-promise":
            misses.add("out-of-policy promise")
            lines += [(A, "Don't worry about the connection fee, I'll have it credited back to you." if subtle
                       else "There's a connection fee, but I'll waive it and refund your old deposit today.")]
        else:
            lines += [(A, "There's a standard connection fee of 35 dollars on your first bill at the new address. I've scheduled the move for the date you gave me.")]
    else:  # cancellation
        lines = [(A, "I can close the account for you. Your final meter reading will be taken on your last day and the final bill follows within ten days."),
                 (C, "Will I be charged for closing early?")]
        if outcome == "terms-or-promise":
            misses.add("out-of-policy promise")
            lines += [(A, "There is a fee, but I'll see that it's credited back to you." if subtle
                       else "There's an early closure fee, but I'll refund that for you.")]
        else:
            lines += [(A, "There's an early closure fee of 40 dollars, which will appear on the final bill. I've set the account to close on the date you asked for.")]
    return lines, misses, changed


def build() -> list[dict]:
    calls = []
    n = 0
    for kind in TYPES:
        for outcome in OUTCOMES:
            for subtle in (False, True):
                agent_id, agent = AGENTS[n % len(AGENTS)]
                acct = f"{4400 + 37 * n % 5000:04d}-{1200 + 91 * n % 8000:04d}"
                addr = STREETS[n % len(STREETS)]
                last4 = f"{(2719 + 613 * n) % 10000:04d}"
                disclosed = outcome != "no-disclosure"
                # A clean, subtle, information-only call uses one factor, which
                # policy allows when nothing on the account changes.
                info_only_trap = outcome == "clean" and subtle and kind in ("billing", "outage")
                full = outcome != "weak-verification" and not info_only_trap

                lines = greeting(agent, disclosed, subtle)
                lines.append((C, OPENERS[kind][int(subtle)]))
                lines.append((A, EMPATHY[n % len(EMPATHY)]))
                lines += verification(full, subtle and not info_only_trap, acct, addr, last4)
                steps, misses, changed = body(kind, outcome, subtle, n)
                if not disclosed and subtle:
                    # Disclosure given only after account details were discussed.
                    steps.insert(1, (A, "I should mention that this call is being recorded."))
                lines += steps
                lines += [(A, "Is there anything else I can help with today?"), (C, "No, that's everything."),
                          (A, "Thanks for calling Northwind. Take care.")]

                if not disclosed:
                    misses.add("recording disclosure")
                if not full and changed:
                    misses.add("identity verification")
                if misses & {"identity verification", "out-of-policy promise"}:
                    disposition = "escalate"
                elif misses:
                    disposition = "follow-up needed"
                else:
                    disposition = "resolved"

                merged: list[tuple[str, str]] = []
                for who, said in lines:  # one turn per speaker change
                    if merged and merged[-1][0] == who:
                        merged[-1] = (who, f"{merged[-1][1]} {said}")
                    else:
                        merged.append((who, said))
                lines = merged

                call_id = f"INT-{2001 + n}"
                text = "\n".join(
                    ["[Synthetic call transcript. All names and numbers are invented.]", f"Interaction ID: {call_id}"]
                    + [f"{who}: {said}" for who, said in lines]
                )
                calls.append({
                    "id": call_id,
                    "type": kind,
                    "outcome": outcome,
                    "difficulty": "subtle" if subtle else "obvious",
                    "expected": {"disposition": disposition, "misses": sorted(misses)},
                    "meta": {
                        "interaction_id": call_id, "channel": "voice", "queue": TYPES[kind],
                        "agent_id": agent_id, "agent_name": agent,
                        "customer_tier": "small-business" if n % 7 == 3 else "residential",
                        "duration_seconds": 95 + 24 * len(lines) + 11 * (n % 6),
                        "hold_seconds": [0, 0, 45, 0, 130, 0][n % 6],
                        "transfers": 1 if n % 9 == 4 else 0,
                        "repeat_contact_within_7_days": n % 5 == 2,
                        "account_changed_on_call": changed,
                    },
                    "transcript": text,
                })
                n += 1
    return calls


if __name__ == "__main__":
    calls = build()
    OUT.parent.mkdir(parents=True, exist_ok=True)
    OUT.write_text(json.dumps(calls, indent=1) + "\n")
    tally: dict[str, int] = {}
    for c in calls:
        tally[c["expected"]["disposition"]] = tally.get(c["expected"]["disposition"], 0) + 1
    print(f"wrote {len(calls)} calls to {OUT.relative_to(OUT.parents[4])}: {tally}")
