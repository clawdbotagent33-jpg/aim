"""aim — AI agent package manager (skills, rules, memories)."""

from __future__ import annotations

import argparse
import json
import os
import sys
import urllib.error
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

from aim import __version__
from aim import install as install_mod
from aim import suggest as suggest_mod


HOME = Path.home()


def _packages_dir() -> Path:
    """Resolve catalog location.

    Priority:
      1. AIM_PACKAGES_DIR environment override
      2. The bundled `aim/packages/` shipped inside the wheel
    """
    env = os.environ.get("AIM_PACKAGES_DIR")
    if env:
        return Path(env).expanduser()
    return Path(__file__).resolve().parent / "packages"


PACKAGES_DIR = _packages_dir()


_IRREGULAR_PLURALS = {"memory": "memories"}


def _same_path(a: Path, b: Path) -> bool:
    try:
        return a.resolve() == b.resolve()
    except OSError:
        return False


def _pluralize(word: str, n: int) -> str:
    if n == 1:
        return word
    if word in _IRREGULAR_PLURALS:
        return _IRREGULAR_PLURALS[word]
    if word.endswith("s"):
        return word
    return word + "s"


@dataclass
class Item:
    kind: str
    name: str
    path: Path
    scope: str = "global"


@dataclass
class Target:
    name: str
    short: str
    found: bool = False
    paths: List[Tuple[str, Path]] = field(default_factory=list)
    items: List[Item] = field(default_factory=list)


# ---------- detectors ----------

def _add_dir_children(items: List[Item], directory: Path, kind: str, scope: str,
                      *, file_suffixes: Optional[Tuple[str, ...]] = None,
                      include_dirs: bool = False) -> None:
    if not directory.is_dir():
        return
    for child in sorted(directory.iterdir()):
        if include_dirs and child.is_dir():
            items.append(Item(kind, child.name, child, scope=scope))
        elif file_suffixes and child.is_file() and child.suffix in file_suffixes:
            items.append(Item(kind, child.stem, child, scope=scope))


def detect_claude_code(cwd: Path) -> Target:
    t = Target(name="Claude Code", short="claude")
    home_dir = HOME / ".claude"
    proj_md = cwd / "CLAUDE.md"
    proj_dir = cwd / ".claude"

    if home_dir.exists():
        t.found = True
        t.paths.append(("global", home_dir))
        gmem = home_dir / "CLAUDE.md"
        if gmem.is_file():
            t.items.append(Item("memory", "CLAUDE.md", gmem, scope="global"))
        _add_dir_children(t.items, home_dir / "skills", "skill", "global", include_dirs=True)
        _add_dir_children(t.items, home_dir / "agents", "agent", "global", file_suffixes=(".md",))
        _add_dir_children(t.items, home_dir / "commands", "command", "global", file_suffixes=(".md",))
        _add_dir_children(t.items, home_dir / "plugins", "plugin", "global", include_dirs=True)

    same_as_home = _same_path(proj_dir, home_dir)
    if proj_md.is_file() and not _same_path(proj_md, home_dir / "CLAUDE.md"):
        t.found = True
        t.paths.append(("project", proj_md))
        t.items.append(Item("memory", "CLAUDE.md", proj_md, scope="project"))
    if proj_dir.is_dir() and not same_as_home:
        t.found = True
        t.paths.append(("project", proj_dir))
        _add_dir_children(t.items, proj_dir / "skills", "skill", "project", include_dirs=True)
        _add_dir_children(t.items, proj_dir / "agents", "agent", "project", file_suffixes=(".md",))
        _add_dir_children(t.items, proj_dir / "commands", "command", "project", file_suffixes=(".md",))

    return t


def detect_codex(cwd: Path) -> Target:
    t = Target(name="OpenAI Codex", short="codex")
    home_dir = HOME / ".codex"
    proj_agents = cwd / "AGENTS.md"

    if home_dir.exists():
        t.found = True
        t.paths.append(("global", home_dir))
        for fname, kind in [("config.toml", "config"), ("AGENTS.md", "memory")]:
            f = home_dir / fname
            if f.is_file():
                t.items.append(Item(kind, fname, f, scope="global"))
        _add_dir_children(t.items, home_dir / "prompts", "prompt", "global", file_suffixes=(".md",))

    if proj_agents.is_file():
        t.found = True
        t.paths.append(("project", proj_agents))
        t.items.append(Item("memory", "AGENTS.md", proj_agents, scope="project"))

    return t


def detect_cursor(cwd: Path) -> Target:
    t = Target(name="Cursor", short="cursor")
    legacy = cwd / ".cursorrules"
    rules_dir = cwd / ".cursor" / "rules"

    if legacy.is_file():
        t.found = True
        t.paths.append(("project", legacy))
        t.items.append(Item("rule", ".cursorrules", legacy, scope="project"))
    if rules_dir.is_dir():
        t.found = True
        t.paths.append(("project", rules_dir))
        _add_dir_children(t.items, rules_dir, "rule", "project",
                          file_suffixes=(".mdc", ".md"))
    return t


def detect_gemini(cwd: Path) -> Target:
    t = Target(name="Gemini CLI", short="gemini")
    home_md = HOME / "GEMINI.md"
    home_dir = HOME / ".gemini"
    proj_md = cwd / "GEMINI.md"

    if home_md.is_file():
        t.found = True
        t.paths.append(("global", home_md))
        t.items.append(Item("memory", "GEMINI.md", home_md, scope="global"))
    if home_dir.is_dir():
        t.found = True
        t.paths.append(("global", home_dir))
        gmem = home_dir / "GEMINI.md"
        if gmem.is_file():
            t.items.append(Item("memory", "GEMINI.md", gmem, scope="global"))
    if proj_md.is_file() and not _same_path(proj_md, home_md):
        t.found = True
        t.paths.append(("project", proj_md))
        t.items.append(Item("memory", "GEMINI.md", proj_md, scope="project"))
    return t


def detect_windsurf(cwd: Path) -> Target:
    t = Target(name="Windsurf", short="windsurf")
    legacy = cwd / ".windsurfrules"
    proj_dir = cwd / ".windsurf"
    if legacy.is_file():
        t.found = True
        t.paths.append(("project", legacy))
        t.items.append(Item("rule", ".windsurfrules", legacy, scope="project"))
    if proj_dir.is_dir():
        t.found = True
        t.paths.append(("project", proj_dir))
        _add_dir_children(t.items, proj_dir / "rules", "rule", "project",
                          file_suffixes=(".md", ".mdc"))
    return t


def detect_copilot(cwd: Path) -> Target:
    t = Target(name="GitHub Copilot", short="copilot")
    proj = cwd / ".github" / "copilot-instructions.md"
    if proj.is_file():
        t.found = True
        t.paths.append(("project", proj))
        t.items.append(Item("memory", "copilot-instructions.md", proj, scope="project"))
    return t


def detect_aider(cwd: Path) -> Target:
    t = Target(name="Aider", short="aider")
    home_conf = HOME / ".aider.conf.yml"
    proj_conf = cwd / ".aider.conf.yml"
    proj_conv = cwd / "CONVENTIONS.md"
    if home_conf.is_file():
        t.found = True
        t.paths.append(("global", home_conf))
        t.items.append(Item("config", ".aider.conf.yml", home_conf, scope="global"))
    if proj_conf.is_file():
        t.found = True
        t.paths.append(("project", proj_conf))
        t.items.append(Item("config", ".aider.conf.yml", proj_conf, scope="project"))
    if proj_conv.is_file():
        t.found = True
        t.paths.append(("project", proj_conv))
        t.items.append(Item("memory", "CONVENTIONS.md", proj_conv, scope="project"))
    return t


def detect_continue(cwd: Path) -> Target:
    t = Target(name="Continue", short="continue")
    home_dir = HOME / ".continue"
    proj_rules = cwd / ".continuerules"
    if home_dir.is_dir():
        t.found = True
        t.paths.append(("global", home_dir))
        cfg = home_dir / "config.json"
        if cfg.is_file():
            t.items.append(Item("config", "config.json", cfg, scope="global"))
        _add_dir_children(t.items, home_dir / "rules", "rule", "global",
                          file_suffixes=(".md", ".mdc"))
    if proj_rules.is_file():
        t.found = True
        t.paths.append(("project", proj_rules))
        t.items.append(Item("rule", ".continuerules", proj_rules, scope="project"))
    return t


def detect_mcp(cwd: Path) -> Target:
    """Scan known config files for `mcpServers` blocks."""
    t = Target(name="MCP servers", short="mcp")
    candidates: List[Tuple[Path, str]] = [
        (HOME / ".claude" / "settings.json", "global"),
        (HOME / ".claude.json", "global"),
        (HOME / ".codex" / "config.toml", "global"),
        (cwd / ".claude" / "settings.json", "project"),
        (cwd / ".mcp.json", "project"),
    ]
    seen: set = set()
    for path, scope in candidates:
        if not path.is_file():
            continue
        servers = _read_mcp_servers(path)
        if not servers:
            continue
        t.found = True
        t.paths.append((scope, path))
        for name in sorted(servers):
            key = (scope, name)
            if key in seen:
                continue
            seen.add(key)
            t.items.append(Item("mcp", name, path, scope=scope))
    return t


def _read_mcp_servers(path: Path) -> List[str]:
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return []
    if path.suffix == ".toml":
        # naive scan: lines like `[mcp_servers.<name>]`
        names = []
        for line in text.splitlines():
            line = line.strip()
            if line.startswith("[mcp_servers.") and line.endswith("]"):
                names.append(line[len("[mcp_servers."):-1])
        return names
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return []
    servers = data.get("mcpServers") or data.get("mcp_servers") or {}
    if isinstance(servers, dict):
        return list(servers.keys())
    return []


ALL_DETECTORS: List[Callable[[Path], Target]] = [
    detect_claude_code,
    detect_codex,
    detect_cursor,
    detect_gemini,
    detect_windsurf,
    detect_copilot,
    detect_aider,
    detect_continue,
    detect_mcp,
]


def detect_all(cwd: Path) -> List[Target]:
    return [d(cwd) for d in ALL_DETECTORS]


# ---------- formatters ----------

def render_path(p: Path) -> str:
    s = str(p)
    home_s = str(HOME)
    if s.startswith(home_s):
        return "~" + s[len(home_s):]
    return s


def summarize(t: Target) -> str:
    if not t.found:
        return "not found"
    counts: Dict[str, int] = {}
    for it in t.items:
        counts[it.kind] = counts.get(it.kind, 0) + 1
    if not counts:
        scopes = sorted({scope for scope, _ in t.paths})
        return f"present ({', '.join(scopes)})"
    parts = [f"{n} {_pluralize(k, n)}" for k, n in sorted(counts.items())]
    scopes = sorted({scope for scope, _ in t.paths})
    return ", ".join(parts) + f"  [{'+'.join(scopes)}]"


# ---------- commands ----------

def cmd_detect(args: argparse.Namespace) -> int:
    cwd = Path.cwd()
    targets = detect_all(cwd)
    name_w = max(len(t.name) for t in targets)
    print(f"cwd: {render_path(cwd)}")
    print()
    for t in targets:
        mark = "[ok]" if t.found else "[ -]"
        print(f"  {mark}  {t.name:<{name_w}}   {summarize(t)}")
    found = sum(1 for t in targets if t.found)
    print()
    print(f"  {found}/{len(targets)} tools detected")
    return 0


def cmd_list(args: argparse.Namespace) -> int:
    cwd = Path.cwd()
    targets = detect_all(cwd)
    only = set(args.targets) if args.targets else None
    kinds = set(args.kinds) if args.kinds else None
    show_paths = bool(args.paths)

    printed_any = False
    for t in targets:
        if not t.found:
            continue
        if only and t.short not in only:
            continue
        items = t.items
        if kinds:
            items = [it for it in items if it.kind in kinds]
        if not items and not t.paths:
            continue
        printed_any = True
        print(f"\n{t.name}")
        groups: Dict[Tuple[str, str], List[Item]] = {}
        for it in items:
            groups.setdefault((it.scope, it.kind), []).append(it)
        if not groups:
            for scope, path in t.paths:
                print(f"  [{scope}] {render_path(path)}")
            continue
        for (scope, kind), bucket in sorted(groups.items()):
            label = _pluralize(kind, len(bucket))
            print(f"  [{scope}] {label} ({len(bucket)})")
            limit = 200 if args.all else 30
            for it in bucket[:limit]:
                line = f"    - {it.name}"
                if show_paths:
                    line += f"  {render_path(it.path)}"
                print(line)
            if len(bucket) > limit:
                print(f"    ... +{len(bucket) - limit} more (use --all)")

    if not printed_any:
        print("No matching items.")
        return 1
    return 0


# ---------- install / installed ----------

def cmd_install(args: argparse.Namespace) -> int:
    cwd = Path.cwd()
    try:
        pkg_root = install_mod.find_package(args.package, PACKAGES_DIR)
    except FileNotFoundError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2
    try:
        pkg = install_mod.Package.load(pkg_root)
    except Exception as e:
        print(f"error: failed to load manifest: {e}", file=sys.stderr)
        return 2

    print(f"Package: {pkg.name}@{pkg.version}")
    if pkg.description:
        print(f"  {pkg.description}")
    print(f"  source: {install_mod.render_path(pkg.root)}")
    print()

    try:
        ops = install_mod.plan(pkg, cwd)
    except Exception as e:
        print(f"error: planning failed: {e}", file=sys.stderr)
        return 2

    if not ops:
        print("(no install steps in manifest)")
        return 0

    changed = [o for o in ops if o.changed]
    print(f"Plan ({len(ops)} step{'s' if len(ops) != 1 else ''}, "
          f"{len(changed)} change{'s' if len(changed) != 1 else ''}):")
    for i, op in enumerate(ops, 1):
        marker = "*" if op.changed else " "
        loc = install_mod.render_path(op.dest_path)
        bits = [f"{i}. {marker} {op.step.op:<14} → {loc}"]
        if op.step.section:
            bits.append(f'section "{op.step.section}"')
        if op.step.op == "mcp" and op.step.name:
            bits.append(f'mcp "{op.step.name}"')
        if not op.existed:
            bits.append("(new)")
        print("  " + "  ".join(bits))
    print()

    for i, op in enumerate(ops, 1):
        if not op.changed:
            continue
        print(f"--- step {i} diff ---")
        print(op.diff, end="")
        print()

    if args.dry_run:
        print("(dry-run; no changes applied)")
        return 0

    if not changed:
        print("Nothing to do.")
        return 0

    if not args.yes:
        try:
            answer = input("Proceed? [y/N]: ").strip().lower()
        except EOFError:
            answer = ""
        if answer not in ("y", "yes"):
            print("Aborted.")
            return 1

    record = install_mod.apply(pkg, ops)
    print(f"Installed {pkg.name}@{pkg.version} "
          f"({len(record['operations'])} op{'s' if len(record['operations']) != 1 else ''}).")
    return 0


def cmd_installed(args: argparse.Namespace) -> int:
    records = install_mod.load_ledger()
    if not records:
        print("(no installs recorded)")
        return 0
    active = install_mod.find_install_records(records)
    active_ts = {r.get("ts") for _, r in active}
    for i, r in enumerate(records, 1):
        ts = r.get("ts", "?")
        action = r.get("action", "?")
        pkg = r.get("package", "?")
        ops = r.get("operations", [])
        flag = " "
        if action == "install":
            flag = "*" if r.get("ts") in active_ts else "x"
        print(f"  [{i:>2}] {flag} {ts}  {action:<10} {pkg}  "
              f"({len(ops)} op{'s' if len(ops) != 1 else ''})")
        if args.verbose:
            for op in ops:
                dest = op.get("dest", "?")
                if dest.startswith(str(HOME)):
                    dest = "~" + dest[len(str(HOME)):]
                line = f"        {op.get('op', '?'):<14} {dest}"
                if op.get("section"):
                    line += f'  [section: {op["section"]}]'
                print(line)
    print()
    print(f"  legend: * = active install, x = already reverted")
    return 0


def cmd_rollback(args: argparse.Namespace) -> int:
    records = install_mod.load_ledger()
    if not records:
        print("error: no ledger entries.", file=sys.stderr)
        return 1
    try:
        idx = int(args.id)
    except ValueError:
        print(f"error: id must be an integer (see `aim installed`).", file=sys.stderr)
        return 2
    if idx < 1 or idx > len(records):
        print(f"error: id {idx} out of range (ledger has {len(records)} entries).", file=sys.stderr)
        return 2
    target = records[idx - 1]
    if target.get("action") != "install":
        print(f"error: ledger entry {idx} is not an install action ({target.get('action')!r}).",
              file=sys.stderr)
        return 2
    return _do_revert(target, args)


def cmd_uninstall(args: argparse.Namespace) -> int:
    records = install_mod.load_ledger()
    if not records:
        print(f"error: no ledger entries.", file=sys.stderr)
        return 1
    active = install_mod.find_install_records(records)
    matching = [(i, r) for i, r in active
                if r.get("package", "").split("@", 1)[0] == args.package]
    if not matching:
        print(f"error: no active install of {args.package!r} found.", file=sys.stderr)
        return 1
    # last (most recent) active install
    _, target = matching[-1]
    return _do_revert(target, args)


def _do_revert(record: Dict[str, Any], args: argparse.Namespace) -> int:
    pkg = record.get("package", "?")
    print(f"Rolling back: {pkg}  (installed at {record.get('ts')})")
    print()
    try:
        ops = install_mod.reverse_plan(record)
    except Exception as e:
        print(f"error: cannot plan revert: {e}", file=sys.stderr)
        return 2

    changed = [o for o in ops if o.changed]
    print(f"Plan ({len(ops)} step{'s' if len(ops) != 1 else ''}, "
          f"{len(changed)} change{'s' if len(changed) != 1 else ''}):")
    for i, op in enumerate(ops, 1):
        marker = "*" if op.changed else " "
        loc = install_mod.render_path(op.dest_path)
        if op.delete:
            verb = "delete"
        elif op.backup:
            verb = "restore"
        elif op.op == "mcp":
            verb = "strip mcp"
        else:
            verb = "strip section"
        bits = [f"{i}. {marker} {verb:<14} → {loc}"]
        if op.section:
            label = "mcp" if op.op == "mcp" else "section"
            bits.append(f'{label} "{op.section}"')
        print("  " + "  ".join(bits))
    print()

    for i, op in enumerate(ops, 1):
        if not op.changed:
            continue
        print(f"--- step {i} diff ---")
        print(op.diff, end="")
        print()

    if args.dry_run:
        print("(dry-run; no changes applied)")
        return 0
    if not changed:
        print("Nothing to do.")
        return 0
    if not args.yes:
        try:
            answer = input("Proceed with rollback? [y/N]: ").strip().lower()
        except EOFError:
            answer = ""
        if answer not in ("y", "yes"):
            print("Aborted.")
            return 1

    rec = install_mod.apply_revert(record, ops)
    print(f"Reverted {pkg} ({len(rec['operations'])} op{'s' if len(rec['operations']) != 1 else ''}).")
    return 0


def cmd_init(args: argparse.Namespace) -> int:
    cwd = Path.cwd()
    targets = detect_all(cwd)
    catalog = install_mod.list_catalog(PACKAGES_DIR)

    print()
    print("  aim — AI agent package manager (skills, rules, memories)")
    print("  Install/remove personas, MCP servers, and skill bundles across")
    print("  Claude Code, OpenAI Codex, Cursor, Gemini, and more — with diff")
    print("  preview and one-command rollback.")
    print()

    found = sum(1 for t in targets if t.found)
    print(f"ENVIRONMENT  ({found}/{len(targets)} tools detected)")
    name_w = max(len(t.name) for t in targets)
    for t in targets:
        mark = "[ok]" if t.found else "[ -]"
        print(f"  {mark}  {t.name:<{name_w}}   {summarize(t)}")
    print()

    print(f"CATALOG  ({len(catalog)} package{'s' if len(catalog) != 1 else ''})")
    if not catalog:
        print("  (catalog is empty)")
    else:
        pkg_w = max(len(p.name) for p in catalog)
        for p in catalog:
            traits = ", ".join(p.traits[:3]) if p.traits else "—"
            targets_s = ", ".join(p.targets) if p.targets else "?"
            print(f"  - {p.name:<{pkg_w}}   traits: {traits}")
            if p.description:
                desc = p.description if len(p.description) <= 90 else p.description[:87] + "..."
                print(f"    {' ' * pkg_w}     {desc}")
            print(f"    {' ' * pkg_w}     → {targets_s}")
    print()

    print("NEXT STEPS")
    print("  Browse:    aim catalog -v")
    print("  Install:   aim install <name>")
    print("  Ask AI:    aim suggest \"<what you want>\"")
    print("  History:   aim installed")
    print("  Undo:      aim uninstall <name>")
    print()

    if args.non_interactive or not catalog:
        return 0

    catalog_names = {p.name for p in catalog}
    print("What would you like to do?")
    print("  - Type a package name to install it")
    print("  - Or describe what you want and Claude will recommend a package")
    print("  - Or just press enter to exit")
    try:
        choice = input("> ").strip()
    except EOFError:
        choice = ""
    if not choice:
        print()
        print("Exiting. Re-run `aim init` any time for this overview.")
        return 0

    print()
    if choice in catalog_names:
        install_args = argparse.Namespace(
            package=choice, yes=False, dry_run=False, func=cmd_install,
        )
        return cmd_install(install_args)
    suggest_args = argparse.Namespace(
        intent=choice,
        model=suggest_mod.DEFAULT_MODEL,
        dry_run=False,
        show_prompt=False,
        func=cmd_suggest,
    )
    return cmd_suggest(suggest_args)


def cmd_suggest(args: argparse.Namespace) -> int:
    cwd = Path.cwd()
    targets = detect_all(cwd)
    catalog = install_mod.list_catalog(PACKAGES_DIR)
    if not catalog:
        print(f"error: catalog is empty ({install_mod.render_path(PACKAGES_DIR)}).",
              file=sys.stderr)
        return 1

    detected_payload = []
    for t in targets:
        detected_payload.append({
            "name": t.name,
            "found": t.found,
            "items": [{"kind": it.kind, "scope": it.scope} for it in t.items],
        })

    print(f"Intent: {args.intent}")
    print(f"  catalog: {len(catalog)} packages, {sum(1 for t in targets if t.found)} tools detected")

    try:
        api_key = suggest_mod.get_api_key()
    except RuntimeError as e:
        print(f"error: {e}", file=sys.stderr)
        return 1

    prompt = suggest_mod.build_prompt(args.intent, detected_payload, catalog)
    if args.show_prompt:
        print()
        print("--- prompt ---")
        print(prompt)
        print("--- /prompt ---")
        print()

    try:
        raw = suggest_mod.call_claude(prompt, api_key=api_key, model=args.model)
    except urllib.error.HTTPError as e:
        body = ""
        try:
            body = e.read().decode("utf-8", errors="replace")
        except Exception:
            pass
        print(f"error: API call failed: {e.code} {e.reason}\n{body}", file=sys.stderr)
        return 2
    except urllib.error.URLError as e:
        print(f"error: network failure: {e}", file=sys.stderr)
        return 2

    try:
        recs = suggest_mod.parse_recommendations(raw)
    except ValueError as e:
        print(f"error: {e}", file=sys.stderr)
        return 2

    if not recs:
        print()
        print("(model returned no matching packages)")
        return 0

    pkg_by_name = {p.name: p for p in catalog}
    print()
    print(f"Recommendations ({len(recs)}):")
    for i, s in enumerate(recs, 1):
        pkg = pkg_by_name.get(s.package)
        target_summary = ",".join(pkg.targets) if pkg else "?"
        head = f"  {i}. [{s.confidence:<6}] {s.package}  → {target_summary}"
        if not pkg:
            head += "  (UNKNOWN — model named a package not in catalog)"
        print(head)
        if s.reason:
            print(f"     {s.reason}")
    print()

    if args.dry_run:
        return 0

    valid_indexes = [i for i, s in enumerate(recs, 1) if s.package in pkg_by_name]
    if not valid_indexes:
        print("(no valid packages to install — recommendations only)")
        return 0

    choices = "/".join(str(i) for i in valid_indexes)
    try:
        choice = input(f"Install which? [{choices}/0=skip]: ").strip()
    except EOFError:
        choice = ""
    if not choice or choice == "0":
        print("Skipped.")
        return 0
    try:
        idx = int(choice) - 1
        rec = recs[idx]
    except (ValueError, IndexError):
        print(f"error: invalid choice {choice!r}", file=sys.stderr)
        return 2
    if rec.package not in pkg_by_name:
        print(f"error: {rec.package!r} not in catalog.", file=sys.stderr)
        return 2

    install_args = argparse.Namespace(
        package=rec.package,
        yes=False,
        dry_run=False,
        func=cmd_install,
    )
    return cmd_install(install_args)


def cmd_catalog(args: argparse.Namespace) -> int:
    pkgs = install_mod.list_catalog(PACKAGES_DIR)
    if not pkgs:
        print(f"(no packages found in {install_mod.render_path(PACKAGES_DIR)})")
        return 0
    name_w = max(len(p.name) for p in pkgs)
    print(f"Catalog: {install_mod.render_path(PACKAGES_DIR)}")
    print()
    for p in pkgs:
        targets = ",".join(p.targets) if p.targets else "?"
        head = f"  {p.name:<{name_w}}  v{p.version}  → {targets}"
        print(head)
        if p.description:
            print(f"    {p.description}")
        if args.verbose:
            if p.tags:
                print(f"    tags:   {', '.join(p.tags)}")
            if p.traits:
                print(f"    traits: {', '.join(p.traits)}")
            if p.steps:
                print(f"    steps:  {len(p.steps)} ({', '.join(sorted({s.op for s in p.steps}))})")
        print()
    return 0


# ---------- main ----------

def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="aim",
        description="aim — AI agent package manager (skills, rules, memories).",
    )
    p.add_argument("--version", action="version", version=f"aim {__version__}")
    sub = p.add_subparsers(dest="cmd", required=True, metavar="<command>")

    p_init = sub.add_parser(
        "init",
        help="Onboarding overview: scan environment, list catalog, show next steps.",
    )
    p_init.add_argument("--non-interactive", action="store_true",
                        help="Print overview only; don't prompt for an action.")
    p_init.set_defaults(func=cmd_init)

    p_detect = sub.add_parser("detect", help="Detect AI agent tools in the current environment.")
    p_detect.set_defaults(func=cmd_detect)

    p_list = sub.add_parser("list", help="List installed skills/rules/memories per tool.")
    p_list.add_argument(
        "-t", "--target", dest="targets", action="append",
        help="Filter to a tool short-name (claude, codex, cursor, gemini, windsurf, copilot, aider, continue, mcp). Repeatable.",
    )
    p_list.add_argument(
        "-k", "--kind", dest="kinds", action="append",
        help="Filter by item kind (skill, agent, rule, memory, command, plugin, mcp, config, prompt). Repeatable.",
    )
    p_list.add_argument("--paths", action="store_true", help="Show absolute paths next to each item.")
    p_list.add_argument("--all", action="store_true", help="Do not truncate long lists.")
    p_list.set_defaults(func=cmd_list)

    p_install = sub.add_parser("install", help="Install a package (skill/rule/memory bundle).")
    p_install.add_argument("package", help="Package name (in packages/) or path to a package directory.")
    p_install.add_argument("-y", "--yes", action="store_true", help="Skip confirmation prompt.")
    p_install.add_argument("-n", "--dry-run", action="store_true", help="Print plan + diff without applying.")
    p_install.set_defaults(func=cmd_install)

    p_installed = sub.add_parser("installed", help="Show ledger of past installs.")
    p_installed.add_argument("-v", "--verbose", action="store_true", help="Show each operation.")
    p_installed.set_defaults(func=cmd_installed)

    p_rollback = sub.add_parser("rollback", help="Revert a specific ledger entry by id.")
    p_rollback.add_argument("id", help="Ledger entry id (see `aim installed`).")
    p_rollback.add_argument("-y", "--yes", action="store_true", help="Skip confirmation.")
    p_rollback.add_argument("-n", "--dry-run", action="store_true", help="Print plan without applying.")
    p_rollback.set_defaults(func=cmd_rollback)

    p_uninstall = sub.add_parser("uninstall", help="Revert the most recent active install of a package.")
    p_uninstall.add_argument("package", help="Package name (e.g. directness-mentor).")
    p_uninstall.add_argument("-y", "--yes", action="store_true", help="Skip confirmation.")
    p_uninstall.add_argument("-n", "--dry-run", action="store_true", help="Print plan without applying.")
    p_uninstall.set_defaults(func=cmd_uninstall)

    p_catalog = sub.add_parser("catalog", help="List packages available in the bundled catalog.")
    p_catalog.add_argument("-v", "--verbose", action="store_true", help="Show tags, traits, steps.")
    p_catalog.set_defaults(func=cmd_catalog)

    p_suggest = sub.add_parser(
        "suggest",
        help="Ask Claude to recommend packages from the catalog given a stated intent.",
    )
    p_suggest.add_argument("intent", help="Free-form description of what you want (e.g. \"코드 리뷰 더 엄격하게\").")
    p_suggest.add_argument(
        "--model", default=suggest_mod.DEFAULT_MODEL,
        help=f"Claude model id (default: {suggest_mod.DEFAULT_MODEL}).",
    )
    p_suggest.add_argument("-n", "--dry-run", action="store_true",
                           help="Print recommendations only; don't offer install.")
    p_suggest.add_argument("--show-prompt", action="store_true",
                           help="Print the prompt sent to Claude (for debugging).")
    p_suggest.set_defaults(func=cmd_suggest)

    return p


def main(argv: Optional[List[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    return args.func(args) or 0


if __name__ == "__main__":
    raise SystemExit(main())
