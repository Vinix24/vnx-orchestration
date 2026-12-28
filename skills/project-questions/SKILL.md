---
name: project-questions
description: >
  Ask the operator at most ten critical questions before a plan exists. Use when a new
  project or a large new feature has a spec or a written wish and no plan yet, when
  asked "what did we forget to ask", or with `Mode: questions only` to try it on a
  spec without asking anybody. Not for a repair or a small addition.
user-invocable: true
allowed-tools: [Read, Grep, Glob, Bash]
---

# Project questions

Find what nobody asked while it is still cheap to answer. A heavy defect that stands in no
spec and no plan is often a question that was never put to the operator.

## When

A new project or a large new feature has a spec or a written wish, and no plan yet. Not for
a repair or a small addition. Run it once per spec; after a changed spec, only on what
changed, and reopen an earlier answer that the change contradicts. When you cannot read the
spec, say so and stop: an unread spec has no answered questions.

## Find the questions

First walk the spec as the user, and write down every moment where you have to guess:

1. **One day:** first entry, the normal task, a typo, closing halfway, coming back.
2. **One week:** things pile up, somebody is absent, somebody changes their mind, a colleague
   takes over.
3. **A bad day:** a service is down, data arrives wrong or twice, the user is in a hurry, a
   mistake is found too late.

Then check every angle below. For each, quote the place in the spec that answers it. No
quote, or a half answer (the good case only, "as needed", "later"), counts as **open**.

| Angle | Look in the spec for | A missing answer costs |
|---|---|---|
| Failure | what the user sees, and who hears of it when nobody looks | work lost for weeks in silence |
| Halfway | what happens to work that stops and starts again | things done twice or not at all |
| Together | two people or two runs on the same thing | one silently overwrites the other |
| Incoming data | wrong, late, double or missing input | bad records that spread |
| Limits | how long, large, many, and what happens at the limit | it stops on the busiest day |
| Lifetime | how long things are kept, who may delete, what goes along | loss, or data that may not exist |
| Sight and rights | who may see and change what, also after they leave | a leak between people |
| No way back | what is sent, paid, published or destroyed | harm that no fix undoes |
| Who decides | what the machine does alone and what a person confirms | wrong actions nobody chose |
| Edges | what is explicitly not part of it, and what it replaces | scope grows, old habits break |
| Money and duty | running cost, promises to others, rules that apply | a bill or a claim afterwards |
| Proof | how somebody knows after a month that it works | a dead feature that looks fine |

## Choose what to ask

Ask at most **ten** questions, all in one message, about fifteen minutes of the operator's
time. Ask only what the operator alone can answer: how the user works, what is acceptable,
what it may cost, what is left out. A technical choice is never a question; decide it.

With more than ten open points, rank by what a wrong guess costs, then by whether it can be
changed later: costly and permanent comes first. The rest become assumptions.

## Shape of a question

Ask in the operator's own language. Each question has:

- one plain sentence without jargon;
- two to four choices, each with one sentence on what it means later;
- your advice.

Never ask "is this right?" and never ask what the spec already answers.

## Assumptions

Put everything else you decide in one short list of at most fifteen lines, the most costly
first. The operator only corrects it.

## Where the answers go

Into the spec itself:

- `## Answers of the operator`: per question the date, the question and the answer in the
  operator's own words. A question without an answer stands there as `open`; never fill it
  in with your advice.
- `## Assumptions`: the list above, with the corrections applied.

A plan does not go to the plan-gate while a question is `open`.

## Mode: questions only

For a test, or to try the skill on an old spec. Read the one spec you are given, ask nobody
and change no file of the project. Write the ranked questions, in the shape above, and the
assumptions to your report. Use only the spec: do not search for later plans, reviews or
defect lists.

## Worked example

Invented spec: "Members of a tool library reserve a drill or a ladder online for up to a
week. A volunteer hands it out."

1. *A borrower does not bring the ladder back and the next member has it reserved. What
   happens?* (a) The next one is told the day before: a daily check is needed. (b) The
   volunteer phones: it depends on someone looking. (c) Nothing: people come for nothing.
   Advice: (a).
2. *A tool comes back broken. Who pays?* (a) The borrower: you need proof of its state at
   handout. (b) The library: set money aside. (c) The volunteer decides: expect disputes.
   Advice: (b).
3. *May members see who has the tool they want?* (a) No: the volunteer passes on messages.
   (b) The first name: members arrange it themselves, some will object. Advice: (a).

Dropped, technical: "Which database holds the reservations?" The operator cannot tell, and
you can decide it. Dropped, answered: "How long may somebody borrow?" The spec says "up to a
week".
