"""AO-1b (ADR-117): every start of an outside provider is behind the envelope's content check, or listed with a reason.

A start is a launch function of ``provider_switch``, a codex start that its ``EXEMPT`` names, or a wrapper of one in
``FOLLOWED``. The callers come from the source: a name, an attribute, a ``getattr`` or a renamed import, and the file
name for a runner's ``main``. A name built at run time and a start from a shell script are not seen.
"""
import ast
from pathlib import Path

from test_provider_switch_coverage import REPO_ROOT, _alias_map, _exempt_reason, iter_python_files, scan_python_source

import provider_switch

LIB = "scripts/lib/"
ENVELOPE = LIB + "dispatch_envelope.py:"
# A caller in these files only passes the prompt on, so it is a start itself and its own callers count.
FOLLOWED = (LIB + "provider_spawns/", LIB + "envelope_adapters_")
TABLES = (ENVELOPE + "LaneRouter", LIB + "adapters/__init__.py:resolve_adapter")  # these hand out a start by name
BEHIND = {  # caller: the call that holds the check, which must stand before the start
    ENVELOPE + "run_envelope": "_refuse_content", ENVELOPE + "run_envelope_plan": "_isolated_worktree",
    ENVELOPE + "run_envelope_headless_plan": "_worktree_with_inputs"}
PART_2, LATER = "open until AO-1b part 2: ", "open, and not in the ADR's list for part 2: "
LOCAL = "a model on this machine: "
KNOWN = """_litellm_agentic_runner:main _litellm_runner:main claude_spawn:spawn_claude codex_adapter:stream_events
codex_spawn:_launch_codex_proc codex_wrapper:codex_exec deep_analyzer:_try_deepseek_harness deep_analyzer:_try_ollama
deepseek_harness_spawn:spawn_deepseek_harness deepseek_provider:classify envelope_adapters_provider:_run_kimi
gate_runner:_run_with_stall_detection gemini_adapter:_execute_legacy gemini_adapter:stream_events gemini_provider:classify
gemini_spawn:_start_gemini_subprocess gemini_wrapper:gemini_exec glm_harness_spawn:spawn_glm_harness
harness_sandbox_probe:spawn_held kimi_spawn:_start_kimi_subprocess kimi_wrapper:kimi_exec
litellm_spawn:_start_litellm_subprocess litellm_spawn:spawn_litellm_agentic llm_benchmark:_ollama_api
llm_benchmark:_ollama_stream llm_decision_router:_call_ollama_adapter ollama_adapter:_drain_http_stream
ollama_provider:classify scorer:_judge_kimi spawn:_run_ollama_fallback spawn:spawn_local_gemma""".split()
LISTED = {
    ENVELOPE + "<module>": "the lane table; only LaneRouter reads it, and that is counted as a start",
    LIB + "provider_dispatch.py:_dispatch_claude_benchmark": PART_2 + "provider_dispatch, a redirected Claude",
    **{LIB + f"provider_dispatch.py:_dispatch_{name}": PART_2 + "provider_dispatch judges its own final text"
       for name in ("codex", "deepseek_harness", "gemini", "glm_harness", "kimi", "litellm")},
    LIB + "provider_dispatch.py:_dispatch_local_gemma": LOCAL + "gemma",
    LIB + "claude_gate_lane.py:run_claude_seat": PART_2 + "the Claude review seat, when it is redirected",
    LIB + "plan_gate_panel.py:_run_claude_headless_seat": PART_2 + "the plan gate starts the envelope's adapter itself",
    "scripts/gate_runner.py:GateRunner._run_in_review_scratch": PART_2 + "the review seats of the gate runner",
    "scripts/conversation_analyzer/deep_analyzer.py:DeepAnalyzer._run_lanes": PART_2 + "the nightly analysis",
    "scripts/conversation_analyzer/deep_analyzer.py:DeepAnalyzer._ollama_lane": LOCAL + "the nightly analysis on ollama",
    LIB + "subprocess_dispatch_internals/delivery.py:deliver_via_subprocess": LATER + "the legacy T1-T3 route, a redirected Claude",
    LIB + "headless_dispatch_daemon.py:_deliver": LATER + "the headless daemon starts an adapter outside the door",
    LIB + "headless_dispatch_daemon.py:_find_capable_terminal": "asks an adapter what it can do and starts nothing",
    **{LIB + f"adapters/{key}Adapter.execute": LATER + "an adapter that the headless daemon starts"
       for key in ("codex_adapter.py:Codex", "gemini_adapter.py:Gemini", "litellm_adapter.py:LiteLLM")},
    **{LIB + f"adapters/ollama_adapter.py:OllamaAdapter.{name}": LOCAL + "ollama" for name in ("execute", "stream_events")},
    LIB + "adapters/litellm_adapter.py:<module>": "the path of the runner; its execute goes through spawn_litellm",
    LIB + "provider_spawns/litellm_spawn.py:<module>": "the paths of the runners; both spawns that use them are starts",
    LIB + "llm_decision_router.py:_decide_ollama": LOCAL + "ollama",
    **{f"scripts/dream/consolidator.py:_dispatch_{name}_consolidation.run_batch": LATER + "the dream cycle filters its input itself"
       for name in ("deepseek", "kimi")},
    **{LIB + key: LATER + "a prompt to the classifier provider, before or beside a dispatch" for key in (
        "receipt_classifier.py:_run_classification", "scout_prepass.py:_invoke_scout_model", "vnx_tagger.py:_llm_tags_with_cost")},
    "scripts/review_calibration_run.py:_call_harness": LATER + "locked calibration cases to DeepSeek",
    "scripts/benchmark/field-tests/runners/scorer.py:_llm_judge_code_quality": LATER + "benchmark output to the kimi judge",
    "scripts/probes/harness_sandbox_probe.py:run_recorded.launch": "the sandbox probe sends its own fixed prompt",
    "scripts/probes/harness_sandbox_probe.py:free_start": "the same fixed prompt, to a closed port on this machine",
    **{f"scripts/llm_benchmark.py:{name}": LOCAL + "ollama, the benchmark's own prompts"
       for name in ("_run_ollama_retry", "check_ollama_available", "list_ollama_models", "run_ollama")},
}


def _references(tree):
    """``{name: units that refer to it}``. A unit is ``<module>`` or the qualified name of a function."""
    aliases, found = _alias_map(tree), {}

    def walk(node, unit):
        for child in ast.iter_child_nodes(node):
            if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                walk(child, child.name if unit == "<module>" else f"{unit}.{child.name}")
                continue
            names = []
            if isinstance(child, ast.Name):
                names = [aliases.get(child.id, child.id).rsplit(".", 1)[-1]]
            elif isinstance(child, ast.Attribute):
                names = [child.attr]
            elif isinstance(child, ast.ImportFrom):
                names = [alias.name for alias in child.names if alias.asname not in (None, alias.name)]
            elif isinstance(child, ast.Constant) and isinstance(child.value, str) and child.value.endswith(".py"):
                names = [child.value.rsplit("/", 1)[-1]]
            elif isinstance(child, ast.Call) and getattr(child.func, "id", "") == "getattr":
                names = [arg.value for arg in child.args[1:2] if isinstance(arg, ast.Constant)]
            for name in names:
                found.setdefault(name, set()).add(unit)
            walk(child, unit)

    walk(tree, "<module>")
    return found


def _target(key):
    """The name that callers use: the file for a runner's ``main``, the class for an envelope adapter."""
    path, qualname = key.split(":")
    last = 0 if path.startswith(LIB + "envelope_adapters_") else -1
    return Path(path).name if qualname == "main" else qualname.split(".")[last]


def _imported(tree):
    """Every part of every imported module path."""
    nodes = [n for n in ast.walk(tree) if isinstance(n, (ast.Import, ast.ImportFrom))]
    return {part for n in nodes for path in ([n.module or ""] if isinstance(n, ast.ImportFrom) else [a.name for a in n.names])
            for part in path.split(".")}


def base_starts(root=REPO_ROOT):
    """The launch functions, and what the launch detector flags in the codex files of ``EXEMPT``."""
    exempt, found = provider_switch.EXEMPT, set(provider_switch.LAUNCH_FUNCTIONS)
    for path in {entry.split(":")[0] for entry, reason in exempt.items() if "codex" in reason}:
        units = scan_python_source((root / path).read_text(encoding="utf-8"), path)
        found |= {key for key, unit in units.items() if unit.flagged and "codex" in (_exempt_reason(key, exempt) or "")}
    return found


def callers(root, starts):
    """``{caller: starts it refers to}`` over ``scripts/`` and ``vnx_cli/`` below ``root``; a followed caller is a start."""
    trees = {rel: ast.parse(path.read_text(encoding="utf-8")) for path, rel in iter_python_files(root)}
    references = {rel: _references(tree) for rel, tree in trees.items()}
    imported = {rel: _imported(tree) for rel, tree in trees.items()}
    defined = {(n.name, rel) for rel, tree in trees.items() for n in ast.walk(tree)
               if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef))}
    found, todo, done = {}, sorted(starts), set()
    while todo:
        done.add(start := todo.pop())
        home, name = start.split(":")[0], _target(start)
        near = {Path(home).stem, Path(home).parent.name} - {"lib", "scripts", "__init__"}
        near |= {Path(rel).stem for rel in trees if Path(home).stem in imported[rel]}
        shared = {rel for n, rel in defined if n == name} - {key.split(":")[0] for key in starts | done if _target(key) == name}
        for rel, unit in ((rel, unit) for rel, units in references.items() for unit in units.get(name, ())):
            caller = f"{rel}:{unit}"
            # A shared name in a file that does not import this one is another function.
            if not shared or rel == home or near & imported[rel]:
                if rel.startswith(FOLLOWED) and unit != "<module>":
                    todo += [caller] if caller not in done and caller not in todo else []
                elif caller not in starts:
                    found.setdefault(caller, set()).add(start)
    return found


def problems(starts, found):
    """Every start or caller without an answer, and every answer that matches nothing."""
    short = {f"{Path(key.split(':')[0]).stem}:{key.rsplit('.', 1)[-1].rsplit(':', 1)[-1]}" for key in starts}
    said = [f"start {name} is new or gone: answer its callers, then change KNOWN" for name in sorted(short ^ set(KNOWN))]
    answer = {caller: next((key for key in BEHIND if f"{caller}.".startswith(f"{key}.")), caller) for caller in found}
    said += [f"{caller} starts {sorted(found[caller])} without an answer" for caller in sorted(found)
             if answer[caller] not in BEHIND and not LISTED.get(caller, "").strip()]
    said += [f"{key} matches nothing" for key in sorted({*BEHIND, *LISTED} - set(answer.values()))]
    return said + [f"{caller} starts more than a local model" for caller in sorted(found) if LISTED.get(caller, "").startswith(LOCAL)
                   and not all("ollama" in key or "local_gemma" in key for key in found[caller])]


def test_every_start_is_behind_the_check_or_listed():
    starts = base_starts()
    assert problems(starts, found := callers(REPO_ROOT, starts | set(TABLES))) == []
    assert "without an answer" in problems(starts, {**found, "scripts/new.py:run": {"x"}})[0]
    assert "is new or gone" in problems(starts | {"scripts/new.py:spawn_new"}, found)[0]
    assert problems(starts, {k: v for k, v in found.items() if "scout" not in k}) == [LIB + "scout_prepass.py:_invoke_scout_model matches nothing"]


def test_an_invented_module_that_starts_a_provider_is_found(tmp_path):
    (tmp_path / "scripts").mkdir()
    (tmp_path / "scripts/new.py").write_text(
        "from provider_spawns.codex_spawn import spawn_codex as go\nimport provider_spawns.kimi_spawn as k\n"
        "def direct():\n    go(prompt='x')\ndef by_attribute():\n    return k.spawn_kimi\n"
        "def by_name():\n    getattr(k, 'spawn_gemini')()\ndef clean():\n    return 'spawn_codex'\n")
    starts = {LIB + f"provider_spawns/{name}_spawn.py:spawn_{name}" for name in ("codex", "kimi", "gemini")}
    found = callers(tmp_path, starts)
    assert {caller.split(":")[1] for caller in found} == {"<module>", "direct", "by_attribute", "by_name"}
    assert sum("without an answer" in line for line in problems(set(), found)) == 4


def test_the_check_stands_before_the_start_in_the_envelope():
    tree = ast.parse((REPO_ROOT / ENVELOPE[:-1]).read_text(encoding="utf-8"))
    calls = {node.name: [(call.lineno, getattr(call.func, "id", getattr(call.func, "attr", ""))) for call in ast.walk(node)
                         if isinstance(call, ast.Call)] for node in tree.body if isinstance(node, ast.FunctionDef)}
    for caller, check in BEHIND.items():
        mine = calls[caller.split(":")[1]]
        assert min(line for line, name in mine if name == check) < min(line for line, name in mine if name == "run"), caller
    assert "_isolated_worktree" in dict(map(reversed, calls["_worktree_with_inputs"]))
    lines = dict(map(reversed, calls["_isolated_worktree"]))
    assert lines["_refuse_content"] < lines["create_dispatch_worktree"] and "work_refusal" in dict(map(reversed, calls["_refuse_content"]))
