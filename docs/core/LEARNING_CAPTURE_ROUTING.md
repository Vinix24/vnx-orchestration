# Learning capture routing — snelle referentie

Besluit, motivering en auditcontract: [ADR-067](../governance/decisions/ADR-067-learning-capture-routing.md). Gebruik hieronder alleen de route en handelingen voor een capture.

## Kies één home

| Recordtype | Home | Wanneer |
|---|---|---|
| Open item | `state/open_items.json` | Probleem dat de sessie overleeft en een status nodig heeft. |
| Memory-notitie | `~/.claude/projects/<slug>/memory/<naam>.md` | Duurzame les die toekomstig gedrag verandert. |
| Build-log-nugget | `build-log-bucket/YYYY-MM.md` | Publiceerbare sessie-observatie. |
| Leerlus | `state/quality_intelligence.db` | Afgeleid voorstel; geen bestemming voor een rechtstreekse capture. |

Bij overlap wint open item, dan notitie, dan nugget. Bewaar het record in die home en verwijs vanuit de andere bakken met `OI-<n>` (`OI-[1-9][0-9]*`) of `[[naam]]` (zonder alias). Een nugget is nooit een doel. Een onopgeloste verwijzing blijft `onbekend (<reden>)`.

## Operator memory discovery for injection

When no explicit `memory_dir` is supplied, `scripts/lib/operator_memory_indexer.py`
finds the main checkout through the parent of `git rev-parse --git-common-dir`,
resolving relative Git paths against the caller's working directory. Linked worktrees
and subfolders such as `.claude/terminals/T0` therefore share the main checkout's
memories. Outside Git, or when Git fails, discovery falls back to the resolved cwd.
The slug still replaces only `/` with `-`, under `~/.claude/projects/<slug>/memory/`.
A missing folder returns no memories and logs one warning per process with the cwd,
resolved root and searched folder; intelligence injection continues. The memory
doctor reads explicit source bindings, so its directory selection is unchanged.

## Bronnen binden

Gebruik steeds de state-map van het bedoelde project. Eenmalig binden, met de geheugenmap onder `~/.claude/projects/` en de eigen bucketslug:

```bash
python3 scripts/capture_audit.py bind --state-dir <project-state> --memory-dir <geheugenmap> --bucket-dir <bucketmap> --bucket-slug <slug>
```

Dit schrijft `state/capture_sources.json`. Zonder geldige projectbinding is de bak `unbound`; `open_pairs: null` bewijst geen nul duplicaten.

## Adoptievolgorde

1. De nachtelijke run schrijft `state/capture_audit.json`.
2. Lees de open paren met `python3 scripts/capture_audit.py report --state-dir <project-state> --show`. Namen verschijnen alleen in de terminal; `--show` kan niet samen met `--json`. Ontbreekt het leesmodel of is het onleesbaar, dan stopt `report` met exit 2.
3. Per `open` paar: voeg de home-verwijzing toe aan het niet-home record, of leg de operatorbeslissing vast met `python3 scripts/capture_audit.py dismiss --state-dir <project-state> --pair <id> --reason <tekst>`. Neem de id uit het rapport en geef een niet-lege reden; de beslissing komt in `state/capture_dispositions.ndjson`.
4. De volgende run toont het paar als `linked` of `dismissed`. Een onleesbare dispositieledger telt niets als afgehandeld en wordt door `report` gemeld.
