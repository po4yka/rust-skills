#!/usr/bin/env python3
"""Routing evaluation: does a model pick the right skill from names and descriptions alone?

The runner shows a model the catalog the way a client's skill listing does (each skill's name
and description, nothing else) and asks, for a batch of prompts, which skill it would load first
and second, or "none". It scores the positive, near-miss, and outside-catalog sets separately, prints a Markdown table, and writes the raw answers to a JSON file.

    python3 evals/routing/run.py --lint
    python3 evals/routing/run.py --dry-run
    python3 evals/routing/run.py --provider anthropic --model <model-id> --runs 2
    python3 evals/routing/run.py --provider openai --model <model-id> --truncate 150

--lint and --dry-run need no key, no network, and no package. A real run needs the provider's
SDK (`pip install anthropic` or `pip install openai`) and its key in the environment:
ANTHROPIC_API_KEY (or ANTHROPIC_AUTH_TOKEN) for anthropic, OPENAI_API_KEY for openai.

The providers claude-cli and codex-cli need no key: they run `claude -p` and `codex exec` on a
subscription login, from the isolated login homes that evals/outcome/cross_agent.py uses
(~/.claude-eval and ~/.codex-eval; see evals/README.md). The CLIs get a built environment with
no API key, all skills and commands off on the Claude side, and plugins, apps, and hooks off on
the Codex side, so only the listing in the prompt names skills.

    python3 evals/routing/run.py --provider claude-cli --model claude-opus-5-5 --runs 2
    python3 evals/routing/run.py --provider codex-cli --runs 2       # the login's default model

Refusal fallbacks stay off on purpose. A fallback answers with another model, which would mix
two models into one score; a refused batch is reported as refused instead.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import random
import re
import subprocess
import sys
import tempfile
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
SKILLS = ROOT / "skills"
PROMPTS = HERE / "prompts.jsonl"
KINDS = ("positive", "near-miss", "outside")
FIELDS = {"id", "skill", "kind", "prompt", "expected", "accepted_alternates", "source"}
ENV_KEYS = {"anthropic": ("ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"), "openai": ("OPENAI_API_KEY",)}
CLI_PROVIDERS = ("claude-cli", "codex-cli")
PASSED_ENV = ("PATH", "USER", "LOGNAME", "SHELL", "TMPDIR", "LANG", "LC_ALL")
CLI_TIMEOUT = 900  # seconds per batch; a timeout counts the batch as failed, not the run
CLAUDE_HOME = Path.home() / ".claude-eval"
CODEX_HOME = Path.home() / ".codex-eval"

SYSTEM = """You select agent skills for a coding agent that works on Rust code.

Each skill below has a name and a description. The agent loads a skill only when the request
needs it. For each request, choose the skill the agent should load first, and the skill it should
load second. Answer "none" when no skill fits; a second choice may also be "none". Use only the
names in the list.

Skills:
{listing}"""

USER = """Choose skills for each request. Answer for every id.

{requests}"""


def load_descriptions(truncate: int) -> dict[str, str]:
    found = {}
    for path in sorted(SKILLS.glob("*/SKILL.md")):
        match = re.search(r"^description: (.*)$", path.read_text(encoding="utf-8"), re.M)
        if match is None:
            sys.exit(f"{path}: no description line")
        text = match.group(1)
        found[path.parent.name] = text[:truncate] if truncate else text
    return found


def load_prompts(path: Path) -> list[dict]:
    rows = []
    for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if line.strip():
            try:
                rows.append(json.loads(line))
            except json.JSONDecodeError as error:
                sys.exit(f"{path}:{number}: not JSON: {error}")
    return rows


def grams(text: str, n: int = 4) -> set[tuple[str, ...]]:
    words = re.findall(r"[a-z0-9]+", text.lower())
    return {tuple(words[i : i + n]) for i in range(len(words) - n + 1)}


def lint(rows: list[dict], descriptions: dict[str, str]) -> tuple[list[str], list[str]]:
    """Return (problems, warnings) for the prompt set.

    A problem breaks the method: a bad schema, an unknown skill, a prompt that names a skill, or
    uneven coverage. A warning is a prompt that shares four consecutive words with a description.
    The prompts were written blind to the descriptions; a later description edit can create the
    overlap, and then the prompt or the description needs a rewording before the next run.
    """
    problems, warnings = [], []
    seen = set()
    description_grams = {name: grams(text) for name, text in descriptions.items()}
    counts: dict[tuple[str, str], int] = {}
    for row in rows:
        where = row.get("id", "<no id>")
        if set(row) != FIELDS:
            problems.append(f"{where}: keys must be exactly {sorted(FIELDS)}")
            continue
        if row["id"] in seen:
            problems.append(f"{where}: duplicate id")
        seen.add(row["id"])
        if row["kind"] not in KINDS:
            problems.append(f"{where}: unknown prompt kind")
        if row["skill"] not in descriptions:
            problems.append(f"{where}: skill {row['skill']!r} is not in skills/")
        for name in [row["expected"], *row["accepted_alternates"]]:
            if name != "none" and name not in descriptions:
                problems.append(f"{where}: {name!r} is not in skills/")
        if row["kind"] == "positive" and row["expected"] != row["skill"]:
            problems.append(f"{where}: a positive expects its own skill")
        if row["kind"] == "near-miss" and row["expected"] == row["skill"]:
            problems.append(f"{where}: a near-miss expects a sibling or none")
        if row["kind"] == "outside" and (row["expected"] != "none" or row["accepted_alternates"]):
            problems.append(f"{where}: an outside prompt expects only none")
        text = row["prompt"].lower()
        for name in descriptions:
            if re.search(rf"(?<![a-z0-9-]){re.escape(name)}(?![a-z0-9-])", text):
                problems.append(f"{where}: names the skill {name!r}")
        prompt_grams = grams(row["prompt"])
        for name, shared in description_grams.items():
            if prompt_grams & shared:
                sample = " ".join(sorted(prompt_grams & shared)[0])
                warnings.append(f"{where}: shares wording with the {name} description: {sample!r}")
        counts[(row["skill"], row["kind"])] = counts.get((row["skill"], row["kind"]), 0) + 1
    for name in sorted(descriptions):
        if counts.get((name, "positive"), 0) != 3 or counts.get((name, "near-miss"), 0) != 1:
            problems.append(f"{name}: needs 3 positives and 1 near-miss")
    return problems, warnings


def answer_schema(names: list[str]) -> dict:
    choice = {"type": "string", "enum": [*names, "none"]}
    return {
        "type": "object",
        "properties": {
            "answers": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {"id": {"type": "string"}, "first": choice, "second": choice},
                    "required": ["id", "first", "second"],
                    "additionalProperties": False,
                },
            }
        },
        "required": ["answers"],
        "additionalProperties": False,
    }


def build_messages(descriptions: dict[str, str], batch: dict[str, dict]) -> tuple[str, str]:
    listing = "\n".join(f"- {name}: {text}" for name, text in descriptions.items())
    requests = "\n\n".join(f"[{request_id}]\n{row['prompt']}" for request_id, row in batch.items())
    return SYSTEM.format(listing=listing), USER.format(requests=requests)


def batches(rows: list[dict], size: int, seed: int):
    order = rows[:]
    random.Random(seed).shuffle(order)
    for start in range(0, len(order), size):
        yield {f"q{index}": row for index, row in enumerate(order[start:start + size], start=1)}


def require_key(provider: str) -> None:
    names = ENV_KEYS[provider]
    if not any(os.environ.get(name) for name in names):
        sys.exit(
            f"error: --provider {provider} needs {' or '.join(names)} in the environment. "
            f"Nothing was sent. Use --lint or --dry-run to check the set without a key."
        )


def read_batch(content: str | None) -> dict:
    try:
        result = json.loads(content or "")
    except json.JSONDecodeError:
        result = None
    if isinstance(result, dict) and isinstance(result.get("answers"), list):
        if all(isinstance(row, dict) and all(isinstance(row.get(k), str) for k in ("id", "first", "second"))
               for row in result["answers"]):
            return result
    return {"failed": True, "answers": []}


def ask_anthropic(model: str, effort: str | None, system: str, user: str, schema: dict) -> dict:
    try:
        import anthropic
    except ImportError:
        sys.exit("error: --provider anthropic needs the SDK: pip install anthropic")
    client = anthropic.Anthropic()
    params = {
        "model": model,
        "max_tokens": 16000,
        "system": system,
        "messages": [{"role": "user", "content": user}],
        "output_config": {"format": {"type": "json_schema", "schema": schema}},
    }
    if effort:
        params["output_config"]["effort"] = effort
    try:
        response = client.messages.create(**params)
    except (anthropic.APIConnectionError, anthropic.InternalServerError, anthropic.RateLimitError):
        return {"failed": True, "answers": []}
    if response.stop_reason == "refusal":
        return {"refused": True, "answers": []}
    if response.stop_reason == "max_tokens":
        return {"truncated": True, "answers": []}
    return read_batch(next((block.text for block in response.content if block.type == "text"), None))


def ask_openai(model: str, effort: str | None, system: str, user: str, schema: dict) -> dict:
    try:
        import openai
    except ImportError:
        sys.exit("error: --provider openai needs the SDK: pip install openai")
    client = openai.OpenAI()
    params = {
        "model": model,
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
        "response_format": {
            "type": "json_schema",
            "json_schema": {"name": "skill_choices", "schema": schema, "strict": True},
        },
    }
    if effort:
        params["reasoning_effort"] = effort
    try:
        response = client.chat.completions.create(**params)
    except (openai.APIConnectionError, openai.InternalServerError, openai.RateLimitError):
        return {"failed": True, "answers": []}
    if not response.choices:
        return {"failed": True, "answers": []}
    choice = response.choices[0]
    if choice.finish_reason == "length":
        return {"truncated": True, "answers": []}
    message = choice.message
    if getattr(message, "refusal", None):
        return {"refused": True, "answers": []}
    return read_batch(message.content)


def cli_env(**extra: str) -> dict[str, str]:
    """A built environment for a subscription CLI: no API key and no base-URL override."""
    env = {k: os.environ[k] for k in PASSED_ENV if k in os.environ}
    env.update({"HOME": str(Path.home()), "TERM": "dumb", "NO_COLOR": "1"}, **extra)
    return env


def claude_cli_command(model: str, effort: str | None, system: str, schema: dict) -> list[str]:
    cmd = ["claude", "-p", "--output-format", "json", "--no-session-persistence", "--model", model,
           "--system-prompt", system, "--tools", "", "--disable-slash-commands", "--strict-mcp-config",
           "--json-schema", json.dumps(schema)]
    return cmd + (["--effort", effort] if effort else [])


def codex_cli_command(model: str | None, schema_path: Path, last_path: Path, cwd: Path) -> list[str]:
    cmd = ["codex", "exec", "--json", "--output-schema", str(schema_path), "--output-last-message", str(last_path),
           "--ephemeral", "--ignore-user-config", "--ignore-rules", "--skip-git-repo-check", "--sandbox", "read-only",
           "--cd", str(cwd), "-c", 'approval_policy="never"']
    for feature in ("apps", "hooks", "plugins", "remote_plugin", "plugin_discovery_prefetch", "skill_search"):
        cmd += ["--disable", feature]
    return cmd + (["--model", model] if model else []) + ["-"]


def ask_claude_cli(model: str, effort: str | None, system: str, user: str, schema: dict) -> dict:
    with tempfile.TemporaryDirectory(prefix="routing-claude-") as tmp:
        try:
            done = subprocess.run(
                claude_cli_command(model, effort, system, schema), input=user, cwd=tmp, capture_output=True,
                text=True, timeout=CLI_TIMEOUT, check=False,
                env=cli_env(CLAUDE_CONFIG_DIR=str(CLAUDE_HOME), CLAUDE_CODE_DISABLE_AUTO_MEMORY="1"),
            )
        except subprocess.TimeoutExpired:
            return {"failed": True, "answers": []}
    try:
        result = json.loads(done.stdout)
    except json.JSONDecodeError:
        return {"failed": True, "answers": []}
    if result.get("is_error"):
        return {"failed": True, "answers": []}
    data = result.get("structured_output")
    if data is None:
        try:
            data = json.loads(result.get("result", ""))
        except json.JSONDecodeError:
            return {"failed": True, "answers": []}
    return data


def ask_codex_cli(model: str, effort: str | None, system: str, user: str, schema: dict) -> dict:
    with tempfile.TemporaryDirectory(prefix="routing-codex-") as tmp:
        root = Path(tmp)
        (root / "home").mkdir()
        (root / "work").mkdir()
        (root / "schema.json").write_text(json.dumps(schema))
        cmd = codex_cli_command(model if model != "default" else None, root / "schema.json", root / "last.json", root / "work")
        if effort:
            cmd[2:2] = ["-c", f'model_reasoning_effort="{effort}"']
        try:
            done = subprocess.run(
                cmd, input=f"{system}\n\n{user}", capture_output=True, text=True, timeout=CLI_TIMEOUT,
                check=False, env=cli_env(HOME=str(root / "home"), CODEX_HOME=str(CODEX_HOME)),
            )
        except subprocess.TimeoutExpired:
            return {"failed": True, "answers": []}
        last = root / "last.json"
        text = last.read_text() if last.is_file() else ""
    if done.returncode != 0 or not text.strip():
        return {"failed": True, "answers": []}
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return {"failed": True, "answers": []}


def score(rows: list[dict], answers: list[dict[str, dict]]) -> dict:
    """Top-1 and top-2 per set, averaged over runs; a missing answer counts as wrong."""
    result = {}
    for kind in KINDS:
        subset = [row for row in rows if row["kind"] == kind]
        top1 = top2 = 0
        misses = []
        for run, by_id in enumerate(answers):
            for row in subset:
                ok = {row["expected"], *row["accepted_alternates"]}
                got = by_id.get(row["id"], {})
                first, second = got.get("first"), got.get("second")
                top1 += first in ok
                # "none" in the second slot means no fallback. It cannot undo choosing a skill.
                top2 += first in ok or (second != "none" and second in ok)
                if first not in ok:
                    misses.append({"run": run, "id": row["id"], "expected": row["expected"], "first": first, "second": second})
        total = len(subset) * len(answers)
        result[kind] = {
            "n": len(subset),
            "top1": round(top1 / total, 3) if total else None,
            "top2": round(top2 / total, 3) if total else None,
            "misses": misses,
        }
    return result


def catalog_commit() -> str:
    try:
        return subprocess.run(
            ["git", "-C", str(ROOT), "rev-parse", "HEAD"], capture_output=True, text=True, check=True
        ).stdout.strip()
    except (OSError, subprocess.CalledProcessError):
        return "unknown"


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--provider", choices=sorted(ENV_KEYS) + list(CLI_PROVIDERS))
    parser.add_argument("--model", help="exact model ID; codex-cli may omit it to use the login's default")
    parser.add_argument("--effort", help="optional reasoning effort, passed through to the provider")
    parser.add_argument("--truncate", type=int, default=0, help="keep only the first N characters of each description (0: full)")
    parser.add_argument("--runs", type=int, default=2)
    parser.add_argument("--batch-size", type=int, default=22)
    parser.add_argument("--seed", type=int, default=20260924, help="shuffles the prompt order of each run")
    parser.add_argument("--prompts", type=Path, default=PROMPTS)
    parser.add_argument("--out", type=Path, help="JSON result file (default: routing-<provider>-<model>-<date>.json here)")
    parser.add_argument("--lint", action="store_true", help="check the prompt set and exit")
    parser.add_argument("--dry-run", action="store_true", help="print the first batch request and exit")
    args = parser.parse_args()

    if args.runs < 1 or args.batch_size < 1 or args.truncate < 0:
        parser.error("--runs and --batch-size must be positive; --truncate must be non-negative")
    descriptions = load_descriptions(args.truncate)
    rows = load_prompts(args.prompts)
    problems, warnings = lint(rows, load_descriptions(0))
    if args.lint:
        for warning in warnings:
            print(f"  warning: {warning}")
        for problem in problems:
            print(f"  {problem}")
        print(f"routing prompts: {len(rows)} rows, {len(problems)} problem(s), {len(warnings)} warning(s)")
        return 1 if problems else 0
    if problems:
        sys.exit(f"error: the prompt set has {len(problems)} problem(s); run --lint")

    names = list(descriptions)
    schema = answer_schema(names)
    if args.dry_run:
        system, user = build_messages(descriptions, next(batches(rows, args.batch_size, args.seed)))
        print(system, "\n\n----- user -----\n", user, "\n\n----- schema -----\n", json.dumps(schema)[:400], "...", sep="")
        return 0
    if args.provider == "codex-cli" and not args.model:
        args.model = "default"
    if not args.provider or not args.model:
        parser.error("a run needs --provider and --model")
    if args.provider not in CLI_PROVIDERS:
        require_key(args.provider)
    ask = {"anthropic": ask_anthropic, "openai": ask_openai,
           "claude-cli": ask_claude_cli, "codex-cli": ask_codex_cli}[args.provider]

    runs: list[dict[str, dict]] = []
    flags = {"refused_batches": 0, "truncated_batches": 0, "failed_batches": 0}
    for run in range(args.runs):
        by_id: dict[str, dict] = {}
        for number, batch in enumerate(batches(rows, args.batch_size, args.seed + run), 1):
            system, user = build_messages(descriptions, batch)
            reply = ask(args.model, args.effort, system, user, schema)
            flags["refused_batches"] += bool(reply.get("refused"))
            flags["truncated_batches"] += bool(reply.get("truncated"))
            flags["failed_batches"] += bool(reply.get("failed"))
            for answer in reply.get("answers", []):
                if answer.get("id") in batch:
                    case_id = batch[answer["id"]]["id"]
                    by_id[case_id] = {**answer, "id": case_id}
            print(f"run {run + 1}/{args.runs}: {min(number * args.batch_size, len(rows))}/{len(rows)}", file=sys.stderr)
        runs.append(by_id)

    scores = score(rows, runs)
    condition = f"first {args.truncate} characters" if args.truncate else "full"
    print(f"\nRouting evaluation: {args.provider} `{args.model}`, descriptions {condition}, {args.runs} run(s)\n")
    print("| Set | Prompts | Top-1 | Top-2 |")
    print("| --- | ---: | ---: | ---: |")
    for kind in KINDS:
        s = scores[kind]
        if not s["n"]:
            continue
        print(f"| {kind} | {s['n']} | {s['top1']:.3f} | {s['top2']:.3f} |")
    if flags["refused_batches"] or flags["truncated_batches"] or flags["failed_batches"]:
        print(f"\nRefused batches: {flags['refused_batches']}. Truncated batches: {flags['truncated_batches']}. "
              f"Failed batches: {flags['failed_batches']} (their prompts count as wrong).")

    date = dt.date.today().isoformat()
    out = args.out or HERE / f"routing-{args.provider}-{re.sub(r'[^a-z0-9.-]', '-', args.model.lower())}-{date}.json"
    out.write_text(
        json.dumps(
            {
                "date": date,
                "catalog_commit": catalog_commit(),
                "provider": args.provider,
                "model": args.model,
                "effort": args.effort,
                "truncate": args.truncate,
                "runs": args.runs,
                "batch_size": args.batch_size,
                "seed": args.seed,
                **flags,
                "scores": scores,
                "answers": runs,
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    print(f"\nwrote {out.relative_to(ROOT) if out.is_relative_to(ROOT) else out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
