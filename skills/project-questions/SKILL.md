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

Walk in the real place, not only through the screens. Write down for each walk:

- where the user is, on which device, and whose device that is;
- what lies or sounds around it, and what else is open;
- what the user does when they are done and walk away;
- what happens when the device is closed, shared, lost or replaced.

A spec seldom says this. What you had to fill in yourself is an open point.

Then make two lists. A line without an answer in the spec is an open point too:

- **Copies:** each kind of data, with every place where a copy comes to rest, also outside
  the system (paper, a mailbox, a download, a backup, another party), and who can still read
  it there after the period in the spec.
- **Started things:** each thing that starts, with what ends it when the user forgets it.

Last, check every angle below, with the walks and the lists beside you. For each, quote the
place in the spec that answers it. No quote, or a half answer (the good case only, "as
needed", "later"), counts as **open**.

| Angle | Look in the spec for | A missing answer costs |
|---|---|---|
| Failure | what the user sees, and who hears of it when nobody looks | work lost for weeks in silence |
| Halfway | what ends or resumes each started thing that is left alone | it runs on, or is done twice or never |
| Together | two people or two runs on the same thing | one silently overwrites the other |
| Incoming data | wrong, late, double or missing input | bad records that spread |
| Limits | how long, large, many, and what happens at the limit | it stops on the busiest day |
| Lifetime | how long each copy is kept, also outside, and who removes it | loss, or data that may not exist |
| Sight and rights | who may see and change what, at the device too, also after they leave | a leak between people |
| No way back | what is sent, paid, published or destroyed | harm that no fix undoes |
| Who decides | what the machine does alone and what a person confirms | wrong actions nobody chose |
| Edges | what is not part of it, what it replaces, what people keep doing beside it | scope grows, two truths |
| Money and duty | running cost, promises to others, rules that apply | a bill or a claim afterwards |
| Proof | how somebody knows after a month that it works | a dead feature that looks fine |

## Choose what to ask

A technical choice is never a question; decide it. Sort every other open point:

- **Question:** the operator can answer it from daily work in one sentence, and a wrong guess
  costs lost work, data in the wrong hands or a rebuild.
- **Assumption:** the operator would have to look it up, or it can be changed later in a
  setting.

Ask at most **ten** questions, all in one message, about fifteen minutes of the operator's
time. With more, rank by what a wrong guess costs, permanent harm first. Keep a spread:

- At least one question from each of the three walks.
- At most three about law, contracts and permission together. The rest of that kind goes into
  one line: "a lawyer must look at: ...".

The operator is the only one who knows the daily work; others can answer the law.

**Last check, before you ask.** For each assumption: "if this is wrong, who notices, and
when?" Nobody, or only after weeks: it moves up to the questions, also when a setting could
change it. With ten already, the weakest question moves down; the spread still holds.

## Shape of a question

Ask in the operator's own language. Each question has:

- one plain sentence without jargon;
- two to four choices, each with one sentence on what it means later;
- your advice.

Never ask "is this right?" and never ask what the spec already answers.

## Assumptions

Put everything else you decide in one short list of at most fifteen lines, the most costly
first, and the lawyer line below it. The operator only corrects it.

## Where the answers go

Into the spec itself:

- `## Answers of the operator`: per question the date, the question and the answer in the
  operator's own words. A question without an answer stands there as `open`; never fill it
  in with your advice.
- `## Assumptions`: the list and the lawyer line, with the corrections applied.

A plan does not go to the plan-gate while a question is `open`.

## Mode: questions only

For a test, or to try the skill on an old spec. Read the one spec you are given, ask nobody
and change no file of the project. Write the ranked questions, in the shape above, the
assumptions and the lawyer line to your report. Use only the spec: do not search for later
plans, reviews or defect lists.

## Worked example

Invented spec: "Members of a tool library reserve a drill or a ladder online for up to a
week. A volunteer hands it out."

1. *One week. A borrower does not bring the ladder back and the next member has it reserved.
   What happens?* (a) The next one is told the day before: a daily check is needed. (b) The
   volunteer phones: it depends on someone looking. Advice: (a).
2. *A bad day. A tool comes back broken. Who pays?* (a) The borrower: you need proof of its
   state at handout. (b) The library: set money aside. Advice: (b).
3. *One day. Four people stand at the counter and a drill comes back. When does the volunteer
   record it?* (a) At once: the queue waits. (b) After closing time: tools must wait in one
   fixed place until then. Advice: (b).

**Moved up by the last check:** 3 was the assumption "the volunteer records a return at once".
If that is wrong, the drill hangs on the rack and stays "lent out" for weeks, and nobody
notices. **Moved down for it:** "May members see who has a tool?" became the assumption
"no": a setting can change it, and a member who misses it says so the same day.

Dropped, technical: "Which database holds the reservations?" Dropped, answered: "How long may
somebody borrow?" The spec says "up to a week".
