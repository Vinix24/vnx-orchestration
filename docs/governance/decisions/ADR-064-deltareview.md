# ADR-064 - De deltareview: een vers oordeel op de exacte kop, de ouderketen in het grootboek, schaduw eerst en één profielschakelaar terug

**Status:** Aangenomen 2026-11-10 (PR #2604, d3c285690). Voorgesteld 10-11-2026 (T0, track `deltareview-met-ouderketen`, levering DR-0).
**Datum:** 2026-11-10
**Besloten door:** de operator ("zo snel mogelijk, want daar profiteren alle volgende tracks van", 09-11-2026); het plan `claudedocs/2026-11-07-naar-1-9/plannen/deltareview-met-ouderketen.md` (revisie 2) voor de besluiten 1 tot en met 6 en de tien eisen; de plan-gate van 09-11 (codex REVISE, tiebreaker deepseek-v4-pro START) voor de eisen V en C1 tot en met C8. ADR-064 was vrij op `origin/main` (10-11-2026): ADR-065 en ADR-066 bestaan al, 064 was overgeslagen.
**Cross-refs:** ADR-060 (poortprofiel; dit ADR voegt daar de sleutel `VNX_REVIEW_SCOPE` aan toe, zie het amendement in dat ADR), ADR-007 (project_id in elke sleutel), ADR-046 (één poortmotor), ADR-061 (de deur is afgedwongen), ADR-065 (leren is voorstellen).

## Context

Een vervolgronde kost vandaag evenveel als de eerste. Na een fix krijgt de codex-stoel de volle diff van `origin/main...branch` opnieuw, zonder te weten wat hij in de vorige ronde vond en wat er sindsdien veranderde. Hij leest alles opnieuw en vindt soms iets nieuws in code die al goedgekeurd was. Dat geeft een nieuwe ronde.

Gemeten op 09-11-2026 van 00:00Z tot 19:45Z (`scripts/pr_grootte_meting.py`, 42 gemergde PR's): 79 codex-rondes, 5,38 rondes per 1000 regels (nulmeting 08-11: 4,23). In de klasse 300-450 regels gemiddeld 1,59 rondes per PR, in de klasse 451 en hoger 4,20. Het panel van 08-11 zag hetzelfde: rondes en wachten domineren de uren, niet de poort zelf.

Een vervolgronde moet de vraag beantwoorden die er ligt: zijn de open bevindingen opgelost en heeft de fix iets gebroken? Dat kan met de delta als focus, op voorwaarde dat het oordeel een vers oordeel op de exacte kop blijft. Het deterministische deel (diff, patch-id, ankers, ids, boeking) staat in code. Het enige modeldeel is de beoordeling zelf door de codex-stoel: open natuurlijke taal over code, daar is geen regel voor. Dat deel krijgt een vangnet: de parser dwingt statussen af, een id zonder antwoord telt als `open`, en elke uitvoering staat in een request-record.

## Uitgangspunten

### U1. Het mechanisme overnemen, niet de code

- Handhaving blijft bij GitHub en de deur: branch protection, verplichte checks, `vnx-gate/door` en PASS per stoel op de exacte kop (`review_seat_evaluation.on_head`). Deze track verandert die eis niet.
- Een beslisregel over de geldigheid van een review wordt een declaratieve regel in het poortprofiel (`gate_profile.resolve`, ADR-060), met geleende semantiek en bron (zie "Geleende semantiek").
- Pure berekening gebruikt git-primitieven: `git patch-id --stable`, `git range-diff`, `git merge-tree`, `git merge-base`. Geen framework wordt geïmporteerd. Code van buiten komt er alleen na een licentiecheck.

### U2. De audit trail beslist

De harde toets: een auditor herleidt uit het grootboek alleen waarom de PR gemerged is, anders gaat het mechanisme er niet in. Per mechanisme:

| Mechanisme | Wat het receipt vastlegt | Waar |
|---|---|---|
| Deltareview (fase 1) | `scope: delta` of `full`, `parent_head_sha`, `parent_round_ref`, `delta_base`, de open finding-ids die meegingen, `changekind`, de patch-id van beide koppen, de reden van een gedwongen volle review | velden op de bestaande verdictregel in `review_gates/rounds.ndjson` plus het request-record per kop |
| Overgeërfde PASS (fase 2, schaduw) | `verdict_origin: carried`, `carried_from`, `carry_rule`, `carry_rule_version`, beide patch-ids, `security_paths_touched`, `plan_scope_rule_version` | velden op de verdictregel |
| Pruning (fase 2, schaduw) | `unchanged: true` plus de finding-set-hash | veld op de bestaande ronde |

Een overgeërfde PASS staat nooit als verse PASS in het receipt en een beveiligingspad erft nooit.

De audit-impactstap (`20261108-res-graafaudit`) oordeelde: `changekind` met input-set en beveiligingspadlijst (mechanisme 1) en pruning (mechanisme 3) zijn herleidbaar onder voorwaarden. De reuse-sleutel met ouderketen (mechanisme 2) is dat niet, want het grootboek kent geen stapel: nul regels noemen een lagere PR. Mechanisme 2 valt buiten deze track tot er een veld `stack_parents` bestaat. De reconstructietoets op #2457 beantwoordde vier van de zes vragen. De twee gaten: welke boom gemerged is (`pr_merged` draagt geen merge- of squash-sha) en wat de tweede ronde zag (geen request-record voor die kop). Besluit 4 en eis 9 dichten ze.

## Besluit

### Besluit 1. Een deltareview is een vers oordeel op de exacte kop

De codex-stoel krijgt op een vervolgkop dezelfde worktree op de exacte kop als vandaag, met volle leestoegang tot de repo. Wat verandert is de opdracht. Bovenaan staan de ouderketen (vorige kop, vorig verdict, open bevindingen met hun stabiele id), de interdiff tussen de eigen diff van de vorige kop en die van de nieuwe kop, en de vraag per open bevinding: opgelost, nog open of geregresseerd. Daarna beoordeelt hij de delta én elke aanroeper van wat de delta raakt, niet alleen de gewijzigde regels. Een gewijzigde aanroeper kan ongewijzigde code verkeerd gebruiken.

Het verdict geldt voor de kop, zoals nu. De deur erft niets en houdt kop-gelijkheid. Op het productiepad (fase 2) draait de codex-stoel in `gate_obligation_runner` de beslissende deltaronde zelf, via dezelfde opdrachtbouwer als de schaduwrun (eis V uit de plan-gate).

*Reden:* een verdict dat niet op de exacte kop is gevormd, is een geërfd verdict. Dat mag alleen onder besluit 6 en eis 2 en nooit via de leesruimte van de reviewer.

### Besluit 2. Wanneer de volle review gedwongen is

Een vervolgronde is alleen delta wanneer al deze voorwaarden gelden. Anders is het een volle review met de reden in het record (`full_review_reason`):

- er is een verdictregel van dezelfde stoel op een eerdere kop van dezelfde PR (de ouder), met een request-record;
- de merge-base is gelijk, of `changekind` van de rebase is `NO_CODE_CHANGE` of `TRIVIAL_REBASE` volgens eis 1 en 2;
- de interdiff raakt geen beveiligingspad (eis 3);
- elk anker van een open bevinding bestaat nog (pad plus symbool). Een verdwenen anker maakt die bevinding `unverifiable` en dwingt de volle review af;
- het aantal deltarondes op rij is kleiner dan `VNX_REVIEW_DELTA_MAX_CHAIN` (standaard 2). De derde vervolgronde is weer vol, zodat de ketting niet onbeperkt op de eerste volle lezing leunt.

De tweede stoel (tweede-stoel-op-signaal) blijft in fase 1 en 2 altijd een volle review.

De delta is alleen bewijsbaar voor een bestandstype met een symboolprovider, en dat is nu alleen Python (`.py`). Een pad zonder provider in de eigen diff, de interdiff of de basisverschuiving geeft `REWORK` met `full_review_reason: no_symbol_provider`. Het record noemt het pad en de suffix (`no_provider_paths`) en de prompt zegt `symbols not computed for this file type (<suffix>)`. Zo blijft het tot er een provider per inhoudstype is: één regel in `SYMBOL_PROVIDERS` in `scripts/lib/review_changekind.py` (OI-2784). Eén type is inert en geldt als bekend: een changelog-fragment, alleen `changelog.d/<naam>.md` direct onder de repo-root, want het heeft geen aanroepers en kan geen gedrag van code veranderen; het dwingt geen volle ronde af, telt in de basisverschuiving niet als aanraking van de input-set en de prompt zegt `changelog fragment (no callers)`.

*Reden:* bij elke twijfel kiest de regel de duurdere en veiligere uitkomst. Dat is dezelfde richting als fail-expand bij Turborepo en als `gate_reanchor`.

### Besluit 3. Stabiele finding-ids

`finding_id = sha256(seat, pad, symbolische context, genormaliseerde tekst)[:16]`, zonder regelnummers. De symbolische context is de omsluitende functie of klasse uit de bestaande parse van `gate_reanchor`, anders het pad alleen. Status per id: `open`, `fixed`, `waived`, `regressed`, `unverifiable`. De codex-uitvoer van een deltaronde noemt per meegegeven id zijn status. Een id zonder antwoord telt als `open`. Een bevinding sluit nooit stil.

De finding-ids van elke volle ronde staan op de verdictregel (C2). Een deltaverdict kan geen PASS zijn zolang een meegegeven blocker-id `open`, `regressed` of `unverifiable` is: de parser zet het verdict dan op FAIL.

*Reden:* een regelnummer verschuift bij elke fix, een tekst-hash zonder context botst. Pad plus symbool is het stabielste anker dat deterministisch te berekenen is.

### Besluit 4. De ouderketen leeft in het grootboek, niet ernaast

Alle nieuwe gegevens zijn optionele velden op de bestaande `RoundLine` (`scripts/lib/review_rounds.py`) en op het request-record. Een lezer die ze negeert gedraagt zich als vandaag. Geen nieuwe `kind`, geen nieuw bestand voor productieve gegevens (eis 6).

Per uitvoering schrijft de aanvraagkant een request-record dat nooit overschreven wordt (`requests/<pr>-<seat>-<head>-<n>.json`), op elk aanvraagpad: de runner, `gate_request_handler` en de overname (C1). Dat dicht het tweede gat van #2457. De schaduwronde van fase 1 boekt in `review_gates/shadow/delta.ndjson`; carry en pruning boeken alleen in `review_gates/shadow/`. De deur, `read_ledger` en `codex_rounds` lezen die map nooit (C4).

*Reden:* de reconstructie moet uit één grootboek kunnen. Een tweede bron is precies de drift die het grootboek moet voorkomen.

### Besluit 5. Schaduw eerst, dan de schakelaar

Fase 1 draait de deltaronde naast de volle ronde op dezelfde kop: de volle ronde beslist, de delta wordt alleen geboekt. Na minstens 20 paren vergelijkt `vnx review delta-compare` de finding-sets. De drempel staat onder "Drempel". Pas dan zet de profielsleutel `VNX_REVIEW_SCOPE` de delta aan, met een approval-id. De schakelaar staat onder "De schakelaar". Rollback is die sleutel op `full`.

De schaduw kost tijdelijk een extra codex-run per vervolgronde. Met codex op 65% van het weekquotum draait de schaduw alleen op vervolgrondes van medium-PR's en stopt hij zodra 20 paren geteld zijn.

*Reden:* een poortwijziging bewijst zichzelf niet. De meting naast de lopende poort kost quotum maar niets aan veiligheid.

### Besluit 6. Overname en overerving blijven gescheiden

Een overname vult een stoel op dezelfde kop met een andere reviewer (`takeover_from`). Een deltaronde is een nieuw oordeel van die stoel op een nieuwe kop. Een overgeërfde PASS (fase 2, schaduw) neemt stoel en reviewer van de bronregel over en vult nooit een andere stoel. Een overname vult nooit een stoel met een oordeel van een andere kop. Beide krijgen een test (DR-3 en DR-8a).

*Reden:* wie de twee vermengt, kan achteraf niet meer zeggen of een PASS is gevormd, overgenomen of geërfd.

## De tien eisen

Deze eisen komen uit de audit-impactstap en zijn bindend voor elke levering van de track.

1. **Eis 1.** Bewijs is `git patch-id --stable` per kop, door VNX berekend en opgelost vóór de lock op het grootboek (OI-2202). `contract_hash` is nooit het bewijs.
2. **Eis 2.** `changekind` in {`NO_CODE_CHANGE`, `TRIVIAL_REBASE`} op de eigen diff, plus een lege doorsnede met de input-set van de stoel, plus geen beveiligingspad. Al het andere is `REWORK`. De input-set is de eigen diff plus de bestanden die op diepte 1 een symbool uit die diff bereiken, berekend met de bestaande bereikbaarheid van `gate_reanchor` (C3). `cannot_prove` is `REWORK`.
3. **Eis 3.** De beveiligingspadlijst is de bestaande plan-scope-tabel (`smart_router.security_path_kind`). `plan_scope_rule_version()` staat op de regel.
4. **Eis 4.** Elke carry draagt de zeven carry-velden: `verdict_origin`, `carried_from`, `carry_rule`, `carry_rule_version`, de patch-id van bron en eigen kop, `security_paths_touched` en `plan_scope_rule_version`. Ontbreekt er één, dan is de regel ongeldig en weigert de deur.
5. **Eis 5.** Een carried regel telt niet als ronde en is door een verse PASS te vervangen (append-only, de laatste wint).
6. **Eis 6.** Geen nieuwe `kind`, alleen velden op de bestaande verdictregel. Een onbekende `kind` laat de lezer de hele PR weigeren. Dit gaat vóór advies 5 van het research-rapport, dat een nieuwe `kind` voorstelde.
7. **Eis 7.** `stack_parents` komt er pas als er een stapel is. Tot dan vervalt mechanisme 2.
8. **Eis 8.** `unchanged` is een veld op een bestaande ronde en mag alleen de volgende aanvraag overslaan.
9. **Eis 9.** De `pr_merged`-receipt draagt ook de merge- of squash-sha en de geteste boom (DR-7, met een reconstructietest die de zes vragen van #2457 beantwoordt).
10. **Eis 10.** Schaduw eerst: delta, carry en pruning boeken naast de volle ronde. De terugweg is één profielschakelaar die fail-closed naar volle review leest.

De failure modes F1 tot en met F5 van het audit-rapport zijn de testcases van DR-8a: een carry zonder herkomst, een carry die als ronde telt, een carry die een verse ronde op dezelfde kop blokkeert, een apart opgeslagen reuse-sleutel en een rebase die niet van een inhoudswijziging te onderscheiden is. De laatste telt op de patch-id en nooit op de `head_sha`.

## Geleende semantiek en wat we niet overnemen

| Bron | Wat is geleend | Licentie | Waar het landt |
|---|---|---|---|
| Gerrit `copyCondition` en `changekind` | een stem overleeft een triviale rebase; `changekind` onderscheidt `NO_CODE_CHANGE`, `TRIVIAL_REBASE` en `REWORK` | Apache-2.0 | eis 2, berekend op de eigen diff en niet op kop-gelijkheid |
| LUCI CV | een eigen stem per CL; reuse-sleutel op het laagste equivalente patchset | Apache-2.0 | besluit 2 en 6; de ouderketen in de sleutel valt weg tot `stack_parents` bestaat (eis 7) |
| Prow Tide | een resultaat geldt alleen voor de refs waarmee het gebouwd is | Apache-2.0 | kop-gelijkheid blijft bij de deur (besluit 1) |
| Turborepo | een te ondiepe historie maakt alles gewijzigd (fail-expand) | MIT | `cannot_prove` is `REWORK`; onbekend is volle review |
| Nx `affected` | gedeclareerde inputs bepalen wat geraakt is | MIT | de input-set van eis 2 |
| Bazel en Buck2 | change pruning: gelijke herberekende waarde stopt de golf | Apache-2.0 | `unchanged` in eis 8 |
| git | `patch-id --stable`, `range-diff`, `merge-tree`, `merge-base` | GPL-2.0, aangeroepen als proces | alle pure berekening |

Niet overgenomen: **Kodiak** (AGPL-3.0, en VNX rebaset de PR doelbewust niet) en **bors-ng** (gearchiveerd en deprecated; alleen het bisect-idee blijft genoteerd, buiten deze track). Merge queues als geheel ordenen en testen integratie, maar invalideren geen review-oordelen. Bron: `20261108-res-graafpoort`.

## Drempel

De delta gaat pas aan wanneer `vnx review delta-compare` (DR-5) over minstens 20 paren het volgende meldt (C6):

- **0 gemiste echte blockers in 20 paren.** Elk paar uit het venster telt, er is geen keuze. Ketens van diepte 2 tellen apart. Een paar is een volle en een deltaronde op dezelfde kop; een gemiste blocker is een blocker die de volle ronde vond en de delta niet.
- **10 van 10 geplante blockers gevonden** in een set van tien synthetische vervolgkoppen met een bekende geplante blocker.
- Het 95%-interval staat in het meetdocument. Bij 0 missers in 20 is de bovengrens van het tweezijdige exacte interval 16,8%. Dat is de onzekerheid die dit ADR aanvaardt (open vraag 1). Een ander resultaat dan 0 in 20 laat de schakelaar op `delta_shadow`.

## De schakelaar

`VNX_REVIEW_SCOPE` is een profielsleutel met drie waarden:

| Waarde | Gedrag |
|---|---|
| `full` | vandaag: elke ronde is een volle review. Standaard. |
| `delta_shadow` | de volle ronde beslist; de deltaronde draait ernaast en boekt alleen in `review_gates/shadow/delta.ndjson` |
| `delta` | de deltaronde is de beslissende ronde voor een vervolgkop die aan besluit 2 voldoet |

De lezing is fail-closed: een onbekende waarde, een lege waarde en elke leesfout geven `full`. Een `delta` zonder approval-id geeft ook `full`. Het amendement op ADR-060 legt vast wie de sleutel zet en onder welke voorwaarden.

## Rollback

De rollback is de sleutel `VNX_REVIEW_SCOPE` op `full`, zonder revert en zonder migratie. Open verplichtingen blijven staan en geen record wordt herschreven; de volgende aanvraag is weer een volle review. De velden op de verdictregel blijven staan en zijn voor een lezer die ze negeert onschadelijk (eis 6).

## Wat gelijk blijft

- PASS per stoel op de exacte kop is de eis van de deur. De deur erft in fase 1 en 2 niets.
- De tweede stoel is in fase 1 en 2 altijd een volle review.
- Een overname (`takeover_from`) en een overgeërfde PASS blijven gescheiden (besluit 6).
- Een deltaverdict is geen PASS zolang een meegegeven blocker niet gesloten is (besluit 3).

## Open vragen, als genomen besluit

Beantwoord volgens het advies van het plan. Alle drie zijn herzienbaar na de meting.

1. **Drempel:** 20 paren met het interval erbij, daarna meten na 50 actieve deltarondes. Niet 40 paren vooraf.
2. **Tweede stoel:** de delta geldt er niet voor, ook niet zodra tweede-stoel-op-signaal actief is, in fase 1 en 2.
3. **`VNX_REVIEW_DELTA_MAX_CHAIN`:** 2. Omhoog na de meting.

## Wat dit ADR niet doet

Het verandert geen code en geen gedrag. Het bouwt de tien leveringen DR-1 tot en met DR-8b niet; het legt vast waartegen ze bouwen. Het activeert `VNX_REVIEW_SCOPE` niet: de sleutel bestaat pas na DR-6.

## Consequenties

- **Positief:** een vervolgronde stelt de vraag die ligt in plaats van de hele diff opnieuw, en elke ronde is herleidbaar uit het grootboek met de reden van de scope.
- **Positief:** de terugweg is één sleutel. Een mislukte meting kost niets behalve het schaduwquotum.
- **Negatief:** de schaduw kost een extra codex-run per medium-vervolgronde totdat 20 paren geteld zijn.
- **Negatief:** de deltaruns vragen eerst DR-3 (request-record op elk pad). Tot dan is de ouderketen niet te reconstrueren en blijft de schakelaar op `full`.
- **Open:** mechanisme 2 (reuse-sleutel met ouderketen) wacht op `stack_parents`. Een stapel van PR's erft dus niets.

## Amendment 2026-12-20 (dispatch dlv-e24d0ac0180f, track `b3-cap-round-reachable`, OI-3438): a granted PASS past the B3 cap survives a merge of main

This amendment is in English (operator decision 2026-11-19). The text above stays as it is (ADR-079 § 83). It lifts one rule of "Wat gelijk blijft" ("the door inherits nothing in phase 1 and 2") for one case, under one switch, and builds on `changekind` (eis 2), the carry fields (eis 4) and shadow first (eis 10). It invents no parallel classification.

### Case

Mission-control #1601 (20-12): the codex seat was granted one round past the B3 cap (ADR-041 § 3) and PASSed on head `ebedc70c`. Mission-control requires an up-to-date branch (`strict: true`). Updating the branch merged main into it and moved the head. Measured on v1.13.0:

- `review_rounds.round_granted_past_cap` is true only on the head of the verdict that consumed the grant, so on the new head codex is refused `b3_cap`;
- `review_seat_evaluation.on_head` needs `commit_sha == head`, so the PASS of the old head is no evidence on the new one;
- `gate_reanchor_cli.DIFF_DERIVED_HASH_GATES` holds only `glm_gate` and `kimi_gate`, so `gate_reanchor` refuses codex and deepseek;
- a second `verkleinen` on one PR is refused (ADR-041 § 3).

Only `--override-b3` got the PR merged. The tree reviewed was the tree merged, minus a merge of main that the evidence cannot see.

### Decision 1. The route: carry, decided by the door on tree facts (option a)

**Chosen (a): automatic carry.** A head that differs from the granted PASS head only by a merge of main, with an identical PR diff and no touch of the seat's input set, carries the PASS of the codex seat and of the deepseek seat. The carry is the carried line of eis 4 and 5, `verdict_origin: carried`, never a fresh PASS.

**Rejected (b): re-run only the seats whose input set main touched, or one named operator command.**
- A codex re-run on the new head is a second round past the cap. ADR-041 § 3 allows one granted round and refuses a second `verkleinen`; (b) would need that second grant, or another `--override-b3`, for a diff the seat already approved.
- A named operator command is the override with a different name: a manual step that asserts "main changed nothing that matters" without proof. In the case the door can prove from git trees, a human assertion is weaker evidence than the proof, and mission-control hits it on every `strict: true` update.
- (b) stays as the fallback when (a) refuses: see decision 4.

**Also rejected: add codex and deepseek to `DIFF_DERIVED_HASH_GATES`.** `gate_reanchor` relocates a recorded contract hash that is derived from the full diff. A codex or deepseek verdict is not a diff-hash record; reanchoring it would mint a PASS on a head with no proof about that head.

### Decision 2. Proof per seat, with provenance, fail-closed

The carry is decided per seat, from the source line: the fresh PASS line of that seat that is on a head of this PR (for codex: the line that holds `granted_by`; `consumed_by`). A carried line is never a source (no chains): every carry proves against the original fresh PASS head, so a second update of the branch carries again from the same source.

The proof is `review_changekind.classify_change(repo, base_ref, source_head, head, seat_input_set)` and nothing else:

1. `TRIVIAL_REBASE` or `NO_CODE_CHANGE`. The tree rule of eis 2 holds: the source's own diff replayed with `git merge-tree` onto the new merge-base equals exactly `head^{tree}`. A merge of main that touched a file the PR also touches, or any conflict resolution, makes the replay differ: `REWORK`.
2. The base move (what main brought) has an empty intersection with the seat's input set (`seat_input_set`: own diff plus depth-1 callers). An inert changelog fragment does not count (`is_inert`).
3. No security path (`smart_router.security_path_kind`) in the changed paths or the base move, with `plan_scope_rule_version` on the line.
4. Additionally, and only as a further necessary condition, the `git patch-id --stable` of `merge-base..head` is equal on both heads (`review_changekind.patch_id`). Equal patch-ids never prove a carry (a patch-id ignores hunk location); unequal ones always refuse it.
5. The per-seat provenance that `review_carry_shadow.decide_carry` already validates: `carried_from` (source seat and old head), `carry_rule`, `carry_rule_version`, `source_patch_id`, `head_patch_id`, `security_paths_touched`, `plan_scope_rule_version`, plus the new head. Which PASS, which old head, which new head, which proof: all on the line.

Refused, fail-closed, with the reason named (`CarryDecision.reason`): any input the proof cannot read (a git failure, an unreadable ledger, an unknown import edge, a path without a symbol provider, a conflict resolution in the merge, a security path, a missing or unknown `changekind`, a missing patch-id). `None`, empty and unknown values are never a carry. A takeover line is never a source (`source_is_takeover`), and a seat never carries another seat's PASS.

Per seat means per seat: the input set of the codex seat and the input set of the deepseek seat are computed separately from the same function, and one seat can carry while the other refuses.

### Decision 3. Single consumption, and an interrupted carry

The ADR-041 lifecycle is unchanged: one granted round, consumed once, by the first codex-seat verdict on a qualified head. Carrying does not open a second round because:

- a carried line has no `granted_by` and is not a round (eis 5): `cap_state`, `codex_rounds` and `consumed_by` do not see it, so the cap count and the consumption are exactly what they were;
- the door counts a carried PASS past the cap only if its `carried_from` resolves to the one line that holds `granted_by` for a stored `verkleinen` verdict of this PR, and only on the head of the carry itself. It adds no grant and does not move the grant;
- a carry never asks the codex seat for a run, so `_check_append` and the grant resolver are not asked either.

An interrupted carry holds no half-accepted evidence:

- the carry is one validated line, written in one append under the ledger lock (as `review_carry_shadow.book_carry`). A torn or invalid line fails `validate_carry` and the door ignores it as no evidence;
- order is receipt first, then line (OI-2201, ADR-041 § 1): a crash between the two leaves a receipt and no line, and the next run of the same carry (idempotent on pr, seat, head and source) books the missing line from the receipt, without proving again from a moved world;
- the door never decides on a line alone: it re-proves the carry on the exact head it is about to merge (`_do_merge(..., head_sha)`), so a head that moved after the carry is a new head with no carry;
- the seats are independent: if the codex carry lands and the deepseek carry does not, the door names the seat that has no evidence and refuses. It never merges on one seat of two.

### Decision 4. `strict: true` end to end

Mission-control, from granted PASS to merged PR, without override:

1. Codex PASS (the granted round, consumed) and deepseek PASS on head H0.
2. The branch is updated with main (merge commit): head H1. Required checks are red or missing on H1 only because evidence is per head.
3. The merge door (`pr_merge.merge_pr`) and the publisher of `vnx-gate/door` (`gate_recorder.publish_forge_check_run`) evaluate H1. For each seat without a fresh PASS on H1 they run decision 2 against that seat's source line. A carry that passes is booked (decision 3) and counts as that seat's evidence on H1; the door answer carries `verdict_origin: carried` and the provenance into the `pr_merged` receipt.
4. `vnx-gate/door` is published green on H1; GitHub's up-to-date requirement is met by the same head the door evaluated; the merge goes with `head_sha = H1`.

When main brought a real change into the seat's input set (or a security path, a conflict resolution, an unreadable fact), decision 2 refuses that seat with the reason (`input_set_touched`, `security_path`, `rebase_with_rework`, `cannot_prove`, `no_symbol_provider`) and the paths. The door then merges nothing on that seat. The grant is consumed and a second `verkleinen` is refused, so the remaining routes are the ones that exist today: a fresh round with `--override-b3 --reason` (recorded, as now), or the operator's decision. The amendment does not widen them. This is the honest limit: it removes the override for the case the door can prove, not for the case it cannot.

### Decision 5. Activation and rollback

Shadow first, one switch, per project, default off.

- **Key:** `VNX_REVIEW_CARRY` in `config_registry` (category `gate`, `approval=True`), read per project like `VNX_REVIEW_SCOPE` (`config_registry.get_for_project`). Values `off` (default), `shadow`, `on`. Unset, empty, unknown and unreadable read as `off`; `on` without an approval id on the project's row reads as `off` (the pattern of `review_scope.active_review_scope`).
- **In shadow** the door still demands a fresh PASS per seat and decides exactly as today. For every head that has a source line and no fresh PASS, it computes the decision of decision 2 and logs, in `review_gates/shadow/carry.ndjson`, the carried line it would have booked (`review_carry_shadow.book_carry`) or, in `review_gates/shadow/carry_refused.ndjson`, the refusal with seat, reason, source head, new head and paths. Neither file is read by the door, `read_ledger` or `codex_rounds`.
- **Switch on** after the shadow log of mission-control holds at least three head moves from a merge of main, each decision checked by the operator against the PR (a would-carry where the diff really was equal, a refusal where main touched the input set), with zero disagreement. The operator sets the key with an approval id, as for `VNX_REVIEW_SCOPE`.
- **Rollback:** set the key to `off`. No revert, no migration. The door ignores carried lines; nothing is rewritten (append-only); a PR with a carry that is not merged goes back to "fresh PASS per seat on the exact head", and a capped PR to `--override-b3`, as today.

### Decision 6. What becomes obsolete

With `on` and a provable carry:

- the `--override-b3` use for "the head moved by an update of main under `strict: true`" (the #1601 case) and the reason text the operator typed for it;
- the manual steps in the mission-control flow: re-requesting codex on the new head and getting `b3_cap`, trying `gate_reanchor` for codex or deepseek, and asking for a second `verkleinen`.

Not obsolete: `--override-b3` itself, `gate_reanchor` for glm and kimi, the cap, the single grant. Nothing is removed from the code by this amendment.

### Decision 7. The B3-3 build

No code in this amendment. B3-3 is built after it is merged. It does not fit in 300 changed lines with tests, so it is three parts; each is safe alone because the key defaults to `off` and each part only adds behaviour behind it.

| Part | Content | Estimate |
|---|---|---|
| B3-3.1 | `VNX_REVIEW_CARRY` in `config_registry` and `review_scope.active_review_carry` (fail-closed read, approval id for `on`) | about 90 |
| B3-3.2 | Shadow: a `review_carry_door` helper that finds the source line per seat, runs `classify_change`, `decide_carry` and writes `carry.ndjson` or `carry_refused.ndjson`; called from the door and the publisher when the key is `shadow` | about 200 |
| B3-3.3 | `on`: book the carried line (receipt, then line), `review_seat_evaluation` reads it as seat evidence on the head, past the cap only via `carried_from` to the `granted_by` line; `pr_merged` receipt carries the provenance | about 260 |

Acceptance tests (each branch that passes gets one case each with the field missing, `None`, malformed and unknown, all staying a refusal):

- B3-3.1: unset, empty, unknown, unreadable, `on` without approval id all read `off`; `shadow` and `on` with an id read as set.
- B3-3.2: a merge of main outside the input set logs a would-carry; a main change in the input set, a security path, a conflict resolution, a path without a symbol provider and a git failure each log a refusal with its reason; the door decision and the rounds ledger are byte-identical with and without shadow.
- B3-3.3: (1) mission-control case end to end: granted PASS on H0, merge of main, H1 merges with no override and the receipt holds the provenance; (2) the same with a main change in the input set: refused, no PASS counted; (3) the cap count and `consumed_by` are the same before and after the carry, and a second `verkleinen` is still refused; (4) a carry source that is a carried line, a takeover line, a FAIL or another seat's line is refused; (5) an invalid or torn carried line is no evidence; (6) a crash between receipt and line is repaired by the same command with no second line; (7) a carry on H1 does not count on H2; (8) one seat carrying and the other refusing refuses the merge; (9) key `off` ignores a booked carried line; (10) F1 to F5 of the audit report (eis 4 and 5).
