# Review calibration

How to measure review seats on a locked set of cases, and how that says whether one vendor may read a security path twice. The set and what it may decide: [ADR-103](../governance/decisions/ADR-103-calibration-set-semantics.md). The bar: [ADR-131](../governance/decisions/ADR-131-from-install-to-first-result.md), decision 8.

## The bar

Two readings of one vendor share their blind spots. They are enough for a security path only when the seats of that vendor together catch at least as many known faults as seat 2 of today, on the same cases. `configs/single_vendor_bar.json` holds that measurement per vendor. A vendor without an entry, or with an entry for another set, is below the bar. The file is empty today: no vendor is measured. Nothing asks for the bar yet; the reviews under `single` come in a later part.

## Run the set

```
python3 scripts/review_calibration_run.py run-set --seat <seat> --repeats 1
```

This calls a real reviewer and costs money for a paid seat. `--seat` can stand more than once. Today it knows `deepseek-flash` and stubs; the seats of one vendor, and `deepseek-v4-pro` of seat 2, still have to be added. A stub answers from a file, so a comparison with a stub measures nothing. The records go to `<state dir>/review_calibration/runs.ndjson`, under the running UTC month.

A finding counts only after a person read it. `python3 scripts/review_calibration_score.py score --month <YYYY-MM>` lists each `candidate`, and `confirm <result id> <index> right` or `wrong` records the reading.

## Compare

```
python3 scripts/review_calibration_score.py compare --month <YYYY-MM> --stack <seat>,<seat> --seat2 <seat>
```

It counts the records of this month on the set that `CURRENT` names, repeat 1 only, over the cases that both sides completed. The stack completed a case when each of its seats did, and caught a fault when one of them did. Exit 0 is `met` or `not_met`, exit 1 is `no_result` or a refusal (`REFUSED: <code>` on stderr).

`no_result` says nothing about the vendor, so the vendor stays below the bar. The reason:

| Reason | What to do |
|---|---|
| `stack_invalid` | The stack is empty, has an empty name, names a seat twice, or holds seat 2: correct the command |
| `record_unscored` | A record of this month cannot be scored or placed: `score` lists it under `unscored`, or its seat or repeat is not valid |
| `too_few_completed` | Both sides completed fewer than 80% of the cases: run the rest |
| `findings_open` | A candidate could still change a count: read it and `confirm` it |
| `seat2_caught_nothing` | A seat 2 that caught nothing is no bar |

## Who writes the file

A person, through a pull request. No command writes it. `compare` prints the entry with the measured numbers and leaves `models` and `decision` open. Put it under the name of the vendor (`anthropic` or `openai`), fill in the model of each seat of the stack and the decision of the person who accepts the measurement. As long as one of the two is open, the entry reads as `bar_unreadable`. The entry holds for those models only, and for this set only.
