"""Package install engine for aim.

A package is a directory containing `aim.toml` (manifest) and any source files
referenced by it. Install operations are computed from the manifest, previewed
as a unified diff, then applied transactionally with backups + ledger.
"""

from __future__ import annotations

import difflib
import json
import shutil
import sys
import tomllib
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

HOME = Path.home()
AIM_DIR = HOME / ".aim"
LEDGER = AIM_DIR / "ledger.jsonl"
BACKUPS = AIM_DIR / "backups"


# ---------- target path resolution ----------

# Memory file location per (target, scope). project paths are computed at runtime
# against cwd because they depend on the user's working directory.
_GLOBAL_MEMORY: Dict[str, Path] = {
    "claude":   HOME / ".claude" / "CLAUDE.md",
    "codex":    HOME / ".codex" / "AGENTS.md",
    "gemini":   HOME / "GEMINI.md",
    "aider":    HOME / "CONVENTIONS.md",  # convention; aider has no global default
}

_PROJECT_MEMORY_NAMES: Dict[str, str] = {
    "claude":   "CLAUDE.md",
    "codex":    "AGENTS.md",
    "gemini":   "GEMINI.md",
    "aider":    "CONVENTIONS.md",
    "copilot":  ".github/copilot-instructions.md",
    "windsurf": ".windsurfrules",
    "continue": ".continuerules",
    "cursor":   ".cursorrules",
}


def resolve_memory_path(target: str, scope: str, cwd: Path) -> Path:
    target = target.lower()
    scope = scope.lower()
    if scope == "global":
        if target not in _GLOBAL_MEMORY:
            raise ValueError(f"target {target!r} has no global memory location")
        return _GLOBAL_MEMORY[target]
    if scope == "project":
        if target not in _PROJECT_MEMORY_NAMES:
            raise ValueError(f"target {target!r} has no project memory location")
        return cwd / _PROJECT_MEMORY_NAMES[target]
    raise ValueError(f"unknown scope: {scope!r}")


# Roots for non-memory file/dir installs (skill, agent, rule, command, etc.)
def resolve_root(target: str, scope: str, cwd: Path) -> Path:
    target = target.lower()
    scope = scope.lower()
    if (target, scope) == ("claude", "global"):  return HOME / ".claude"
    if (target, scope) == ("claude", "project"): return cwd / ".claude"
    if (target, scope) == ("codex", "global"):   return HOME / ".codex"
    if (target, scope) == ("codex", "project"):  return cwd
    if (target, scope) == ("cursor", "project"): return cwd / ".cursor"
    if (target, scope) == ("windsurf", "project"): return cwd / ".windsurf"
    if (target, scope) == ("continue", "global"):  return HOME / ".continue"
    if (target, scope) == ("continue", "project"): return cwd
    if (target, scope) == ("gemini", "global"):    return HOME / ".gemini"
    raise ValueError(f"no root configured for {target}/{scope}")


# ---------- manifest model ----------

@dataclass
class InstallStep:
    op: str            # "memory-append" | "file" | "dir" | "mcp"
    target: str
    scope: str
    source: Optional[str] = None    # path within package (file/dir/memory-append)
    dest: Optional[str] = None      # destination relative to target root (file/dir ops)
    section: Optional[str] = None   # markdown header for memory-append
    overwrite: bool = False
    # mcp-specific:
    name: Optional[str] = None      # MCP server name to register/remove
    command: Optional[str] = None
    args: List[str] = field(default_factory=list)
    env: Dict[str, str] = field(default_factory=dict)
    server_type: str = "stdio"       # stdio | http | sse


@dataclass
class Package:
    name: str
    version: str
    description: str
    root: Path
    tags: List[str] = field(default_factory=list)
    traits: List[str] = field(default_factory=list)
    targets: List[str] = field(default_factory=list)
    steps: List[InstallStep] = field(default_factory=list)

    @classmethod
    def load(cls, root: Path) -> "Package":
        manifest = root / "aim.toml"
        if not manifest.is_file():
            raise FileNotFoundError(f"no aim.toml in {root}")
        data = tomllib.loads(manifest.read_text(encoding="utf-8"))
        pkg = data.get("package") or {}
        steps = []
        for raw in data.get("install", []):
            steps.append(InstallStep(
                op=raw["op"],
                target=raw["target"],
                scope=raw.get("scope", "global"),
                source=raw.get("source"),
                dest=raw.get("dest"),
                section=raw.get("section"),
                overwrite=bool(raw.get("overwrite", False)),
                name=raw.get("name"),
                command=raw.get("command"),
                args=list(raw.get("args") or []),
                env=dict(raw.get("env") or {}),
                server_type=raw.get("type") or "stdio",
            ))
        # Targets: explicit list, or inferred from install steps.
        targets = list(pkg.get("targets") or [])
        if not targets:
            targets = sorted({s.target for s in steps})
        return cls(
            name=pkg.get("name") or root.name,
            version=str(pkg.get("version", "0.0.0")),
            description=pkg.get("description", ""),
            root=root,
            tags=list(pkg.get("tags") or []),
            traits=list(pkg.get("traits") or []),
            targets=targets,
            steps=steps,
        )


def list_catalog(packages_dir: Path) -> List[Package]:
    if not packages_dir.is_dir():
        return []
    out: List[Package] = []
    for d in sorted(packages_dir.iterdir()):
        if not d.is_dir():
            continue
        if not (d / "aim.toml").is_file():
            continue
        try:
            out.append(Package.load(d))
        except Exception:
            continue
    return out


# ---------- planning ----------

@dataclass
class PlannedOp:
    step: InstallStep
    dest_path: Path
    before: str           # current content ("" if file does not exist)
    after: str            # content after applying op
    existed: bool

    @property
    def diff(self) -> str:
        label = render_path(self.dest_path)
        return "".join(difflib.unified_diff(
            self.before.splitlines(keepends=True),
            self.after.splitlines(keepends=True),
            fromfile=f"{label} (before)",
            tofile=f"{label} (after)",
            n=3,
        )) or "(no change — already in desired state)\n"

    @property
    def changed(self) -> bool:
        return self.before != self.after


def plan(pkg: Package, cwd: Path) -> List[PlannedOp]:
    out: List[PlannedOp] = []
    for step in pkg.steps:
        if step.op == "memory-append":
            out.append(_plan_memory_append(pkg, step, cwd))
        elif step.op == "file":
            out.append(_plan_file(pkg, step, cwd))
        elif step.op == "dir":
            out.append(_plan_dir(pkg, step, cwd))
        elif step.op == "mcp":
            out.append(_plan_mcp(pkg, step, cwd))
        else:
            raise ValueError(f"unknown op: {step.op!r}")
    return out


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""


def _plan_memory_append(pkg: Package, step: InstallStep, cwd: Path) -> PlannedOp:
    if not step.source:
        raise ValueError(f"memory-append step needs `source`: {step}")
    if not step.section:
        raise ValueError(f"memory-append step needs `section`: {step}")
    src_path = pkg.root / step.source
    if not src_path.is_file():
        raise FileNotFoundError(f"source not found: {src_path}")
    payload = src_path.read_text(encoding="utf-8").rstrip() + "\n"
    dest = resolve_memory_path(step.target, step.scope, cwd)
    before = _read(dest)
    after = _splice_section(before, step.section, payload)
    return PlannedOp(step=step, dest_path=dest, before=before, after=after,
                     existed=dest.exists())


def _plan_file(pkg: Package, step: InstallStep, cwd: Path) -> PlannedOp:
    if not step.source or not step.dest:
        raise ValueError(f"file step needs `source` and `dest`: {step}")
    src = pkg.root / step.source
    if not src.is_file():
        raise FileNotFoundError(f"source not found: {src}")
    root = resolve_root(step.target, step.scope, cwd)
    dest = root / step.dest
    before = _read(dest)
    after = src.read_text(encoding="utf-8")
    return PlannedOp(step=step, dest_path=dest, before=before, after=after,
                     existed=dest.exists())


def _plan_dir(pkg: Package, step: InstallStep, cwd: Path) -> PlannedOp:
    # For dir copies we don't render a per-file diff in the preview; we emit a
    # synthesized summary diff so the user sees what will land. Real apply uses
    # shutil.copytree.
    if not step.source or not step.dest:
        raise ValueError(f"dir step needs `source` and `dest`: {step}")
    src = pkg.root / step.source
    if not src.is_dir():
        raise FileNotFoundError(f"source dir not found: {src}")
    root = resolve_root(step.target, step.scope, cwd)
    dest = root / step.dest
    summary_lines = []
    for f in sorted(src.rglob("*")):
        if f.is_file():
            rel = f.relative_to(src)
            summary_lines.append(f"  + {rel}\n")
    before_summary = ""
    if dest.is_dir():
        before_summary = "(directory exists; will overwrite)\n" if step.overwrite else "(directory exists; would skip without --force)\n"
    after_summary = "".join(summary_lines)
    return PlannedOp(step=step, dest_path=dest,
                     before=before_summary,
                     after=after_summary,
                     existed=dest.exists())


# ---------- mcp ops ----------

def _mcp_config_path(target: str, scope: str, cwd: Path) -> Tuple[Path, str]:
    """Return (path, fmt) where fmt is "json" or "toml"."""
    target = target.lower()
    scope = scope.lower()
    table: Dict[Tuple[str, str], Tuple[Path, str]] = {
        ("claude", "global"):  (HOME / ".claude.json", "json"),
        ("claude", "project"): (cwd / ".mcp.json", "json"),
        ("codex", "global"):   (HOME / ".codex" / "config.toml", "toml"),
        ("cursor", "global"):  (HOME / ".cursor" / "mcp.json", "json"),
        ("cursor", "project"): (cwd / ".cursor" / "mcp.json", "json"),
    }
    if (target, scope) not in table:
        raise ValueError(f"no mcp config location for {target}/{scope}")
    return table[(target, scope)]


def _plan_mcp(pkg: Package, step: InstallStep, cwd: Path) -> PlannedOp:
    if not step.name or not step.command:
        raise ValueError(f"mcp step needs `name` and `command`: {step}")
    path, fmt = _mcp_config_path(step.target, step.scope, cwd)
    before = _read(path)
    if fmt == "json":
        after = _patch_json_mcp(before, step)
    else:
        after = _patch_toml_mcp(before, step)
    return PlannedOp(step=step, dest_path=path, before=before, after=after,
                     existed=path.exists())


def _build_mcp_entry(step: InstallStep) -> Dict[str, Any]:
    entry: Dict[str, Any] = {"type": step.server_type, "command": step.command}
    if step.args:
        entry["args"] = list(step.args)
    if step.env:
        entry["env"] = dict(step.env)
    return entry


def _patch_json_mcp(before: str, step: InstallStep) -> str:
    if before.strip():
        try:
            data = json.loads(before)
        except json.JSONDecodeError as e:
            raise ValueError(f"existing config is not valid JSON: {e}")
        if not isinstance(data, dict):
            raise ValueError("existing config is not a JSON object")
    else:
        data = {}
    servers = data.setdefault("mcpServers", {})
    if not isinstance(servers, dict):
        raise ValueError("`mcpServers` in existing config is not an object")
    new_entry = _build_mcp_entry(step)
    existing = servers.get(step.name)
    if existing is not None and _norm_mcp_entry(existing) == _norm_mcp_entry(new_entry):
        return before  # idempotent — no rewrite
    servers[step.name] = new_entry
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def _norm_mcp_entry(entry: Dict[str, Any]) -> Dict[str, Any]:
    """Normalize for equality: drop empty env / args; keep all other keys."""
    out = dict(entry)
    if out.get("env") in (None, {}):
        out.pop("env", None)
    if out.get("args") in (None, []):
        out.pop("args", None)
    return out


def _strip_json_mcp(before: str, name: str) -> str:
    if not before.strip():
        return before
    try:
        data = json.loads(before)
    except json.JSONDecodeError:
        return before
    if not isinstance(data, dict):
        return before
    servers = data.get("mcpServers")
    if not isinstance(servers, dict) or name not in servers:
        return before
    del servers[name]
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def _toml_escape(s: str) -> str:
    return s.replace("\\", "\\\\").replace('"', '\\"')


def _serialize_toml_mcp(step: InstallStep) -> str:
    lines = [f"[mcp_servers.{step.name}]"]
    lines.append(f'command = "{_toml_escape(step.command or "")}"')
    if step.args:
        items = ", ".join(f'"{_toml_escape(a)}"' for a in step.args)
        lines.append(f"args = [{items}]")
    if step.env:
        env_pairs = ", ".join(f'{k} = "{_toml_escape(v)}"' for k, v in step.env.items())
        lines.append(f"env = {{ {env_pairs} }}")
    return "\n".join(lines) + "\n"


def _norm_toml_block(s: str) -> str:
    return "\n".join(line.rstrip() for line in s.strip().splitlines())


def _patch_toml_mcp(before: str, step: InstallStep) -> str:
    block = _serialize_toml_mcp(step)
    header = f"[mcp_servers.{step.name}]"
    lines = before.splitlines(keepends=True)
    start: Optional[int] = None
    for i, line in enumerate(lines):
        if line.rstrip() == header:
            start = i
            break
    if start is None:
        # append
        prefix = before
        if prefix and not prefix.endswith("\n"):
            prefix += "\n"
        if prefix and not prefix.endswith("\n\n"):
            prefix += "\n"
        return prefix + block
    end = len(lines)
    for j in range(start + 1, len(lines)):
        if lines[j].lstrip().startswith("["):
            end = j
            break
    existing_block = "".join(lines[start:end])
    if _norm_toml_block(existing_block) == _norm_toml_block(block):
        return before
    return "".join(lines[:start]) + block + "".join(lines[end:])


def _strip_toml_mcp(before: str, name: str) -> str:
    header = f"[mcp_servers.{name}]"
    lines = before.splitlines(keepends=True)
    start: Optional[int] = None
    for i, line in enumerate(lines):
        if line.rstrip() == header:
            start = i
            break
    if start is None:
        return before
    end = len(lines)
    for j in range(start + 1, len(lines)):
        if lines[j].lstrip().startswith("["):
            end = j
            break
    return "".join(lines[:start] + lines[end:])


# ---------- section splicing for memory-append ----------

def _splice_section(existing: str, section: str, payload: str) -> str:
    """Replace the `section` block in `existing` with `payload`, or append it if missing.

    A "section" starts at a line equal to `section` (a markdown header line)
    and ends at the next header line of the same or shallower depth, or EOF.
    `payload` should already start with the header line.
    """
    lines = existing.splitlines(keepends=True)
    section_line = section.rstrip() + "\n"
    # find header
    start = None
    for i, line in enumerate(lines):
        if line.rstrip() == section.rstrip():
            start = i
            break
    if start is None:
        sep = "" if not existing or existing.endswith("\n") else "\n"
        if existing and not existing.endswith("\n\n"):
            sep += "\n" if existing.endswith("\n") else "\n\n"
        return existing + sep + (payload if payload.endswith("\n") else payload + "\n")
    # determine header depth
    depth = len(section) - len(section.lstrip("#"))
    # find end: next header with depth <= our depth
    end = len(lines)
    for j in range(start + 1, len(lines)):
        stripped = lines[j].lstrip()
        if stripped.startswith("#"):
            other_depth = len(stripped) - len(stripped.lstrip("#"))
            if other_depth <= depth:
                end = j
                break
    new_block = payload if payload.endswith("\n") else payload + "\n"
    # ensure trailing blank line between sections
    if end < len(lines) and not new_block.endswith("\n\n"):
        new_block += "\n"
    return "".join(lines[:start]) + new_block + "".join(lines[end:])


def _remove_section(existing: str, section: str) -> str:
    """Inverse of _splice_section: drop the named section block from `existing`.
    Returns the original text if the section is not present."""
    lines = existing.splitlines(keepends=True)
    start = None
    for i, line in enumerate(lines):
        if line.rstrip() == section.rstrip():
            start = i
            break
    if start is None:
        return existing
    depth = len(section) - len(section.lstrip("#"))
    end = len(lines)
    for j in range(start + 1, len(lines)):
        stripped = lines[j].lstrip()
        if stripped.startswith("#"):
            other_depth = len(stripped) - len(stripped.lstrip("#"))
            if other_depth <= depth:
                end = j
                break
    return "".join(lines[:start] + lines[end:])


# ---------- apply ----------

def apply(pkg: Package, ops: List[PlannedOp]) -> Dict[str, Any]:
    AIM_DIR.mkdir(parents=True, exist_ok=True)
    BACKUPS.mkdir(parents=True, exist_ok=True)
    record_ops: List[Dict[str, Any]] = []
    for op in ops:
        backup = _make_backup(op.dest_path) if op.existed else None
        if op.step.op in ("memory-append", "file", "mcp"):
            op.dest_path.parent.mkdir(parents=True, exist_ok=True)
            op.dest_path.write_text(op.after, encoding="utf-8")
        elif op.step.op == "dir":
            src = pkg.root / (op.step.source or "")
            if op.dest_path.is_dir() and op.step.overwrite:
                shutil.rmtree(op.dest_path)
            op.dest_path.parent.mkdir(parents=True, exist_ok=True)
            if not op.dest_path.exists():
                shutil.copytree(src, op.dest_path)
            else:
                # merge copy: copy files that don't exist yet
                for f in src.rglob("*"):
                    if f.is_file():
                        rel = f.relative_to(src)
                        target = op.dest_path / rel
                        if not target.exists():
                            target.parent.mkdir(parents=True, exist_ok=True)
                            shutil.copy2(f, target)
        record_ops.append({
            "op": op.step.op,
            "target": op.step.target,
            "scope": op.step.scope,
            "dest": str(op.dest_path),
            "section": op.step.section,
            "mcp_name": op.step.name if op.step.op == "mcp" else None,
            "backup": str(backup) if backup else None,
        })
    record = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "action": "install",
        "package": f"{pkg.name}@{pkg.version}",
        "package_root": str(pkg.root),
        "operations": record_ops,
    }
    with LEDGER.open("a", encoding="utf-8") as f:
        f.write(json.dumps(record, ensure_ascii=False) + "\n")
    return record


# ---------- reverse / uninstall ----------

@dataclass
class RevertOp:
    op: str                # "memory-append" | "file" | "dir" — original op kind
    dest_path: Path
    before: str            # current actual content on disk
    after: str             # post-revert target content (empty string + delete=True → file removed)
    delete: bool = False
    section: Optional[str] = None
    backup: Optional[Path] = None

    @property
    def changed(self) -> bool:
        if self.delete:
            return self.dest_path.exists()
        return self.before != self.after

    @property
    def diff(self) -> str:
        label = render_path(self.dest_path)
        if self.delete:
            return (
                f"--- {label} (current)\n"
                f"+++ {label} (after rollback)\n"
                f"  (file will be removed)\n"
            )
        return "".join(difflib.unified_diff(
            self.before.splitlines(keepends=True),
            self.after.splitlines(keepends=True),
            fromfile=f"{label} (current)",
            tofile=f"{label} (after rollback)",
            n=3,
        )) or "(no change)\n"


def reverse_plan(record: Dict[str, Any]) -> List[RevertOp]:
    out: List[RevertOp] = []
    for op in record.get("operations", []):
        kind = op.get("op")
        dest = Path(op["dest"])
        backup = Path(op["backup"]) if op.get("backup") else None
        section = op.get("section")
        before = _read(dest)

        if backup is not None:
            if not backup.is_file():
                raise FileNotFoundError(f"backup missing for revert: {backup}")
            after = backup.read_text(encoding="utf-8")
            out.append(RevertOp(op=kind, dest_path=dest, before=before, after=after,
                                section=section, backup=backup))
            continue

        # No backup → file did not exist before install (memory-append/file new files).
        if kind == "memory-append":
            if not section:
                raise ValueError(f"memory-append revert needs section: {op}")
            after = _remove_section(before, section).rstrip()
            if after == "":
                out.append(RevertOp(op=kind, dest_path=dest, before=before, after="",
                                    delete=True, section=section))
            else:
                # leave a trailing newline like the rest of the codebase expects
                out.append(RevertOp(op=kind, dest_path=dest, before=before,
                                    after=after + "\n", section=section))
        elif kind == "file":
            out.append(RevertOp(op=kind, dest_path=dest, before=before, after="",
                                delete=True))
        elif kind == "mcp":
            mcp_name = op.get("mcp_name")
            if not mcp_name:
                raise ValueError(f"mcp revert needs mcp_name in ledger: {op}")
            fmt = "toml" if dest.suffix == ".toml" else "json"
            stripped = _strip_json_mcp(before, mcp_name) if fmt == "json" \
                else _strip_toml_mcp(before, mcp_name)
            # if stripping leaves an effectively empty config, drop the file
            empty_after = False
            if fmt == "json":
                try:
                    parsed = json.loads(stripped) if stripped.strip() else {}
                except json.JSONDecodeError:
                    parsed = {}
                if isinstance(parsed, dict) and not parsed:
                    empty_after = True
                elif isinstance(parsed, dict) and list(parsed.keys()) == ["mcpServers"] \
                        and not parsed["mcpServers"]:
                    empty_after = True
            else:
                empty_after = stripped.strip() == ""
            if empty_after:
                out.append(RevertOp(op=kind, dest_path=dest, before=before, after="",
                                    delete=True, section=mcp_name))
            else:
                out.append(RevertOp(op=kind, dest_path=dest, before=before,
                                    after=stripped, section=mcp_name))
        elif kind == "dir":
            raise NotImplementedError("rollback of dir ops is not implemented")
        else:
            raise ValueError(f"unknown op in ledger record: {kind!r}")
    return out


def apply_revert(record: Dict[str, Any], ops: List[RevertOp]) -> Dict[str, Any]:
    AIM_DIR.mkdir(parents=True, exist_ok=True)
    record_ops: List[Dict[str, Any]] = []
    for op in ops:
        if op.delete:
            if op.dest_path.is_file():
                op.dest_path.unlink()
        else:
            op.dest_path.parent.mkdir(parents=True, exist_ok=True)
            op.dest_path.write_text(op.after, encoding="utf-8")
        record_ops.append({
            "op": "revert",
            "original_op": op.op,
            "dest": str(op.dest_path),
            "section": op.section,
            "deleted": op.delete,
            "restored_from_backup": str(op.backup) if op.backup else None,
        })
    rec = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "action": "uninstall",
        "package": record.get("package"),
        "reverted_ts": record.get("ts"),
        "operations": record_ops,
    }
    with LEDGER.open("a", encoding="utf-8") as f:
        f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    return rec


def find_install_records(records: List[Dict[str, Any]]) -> List[Tuple[int, Dict[str, Any]]]:
    """Return install entries that have not been reverted yet, with their 1-based ids
    in the underlying full ledger."""
    reverted_ts: set = set()
    for r in records:
        if r.get("action") == "uninstall" and r.get("reverted_ts"):
            reverted_ts.add(r["reverted_ts"])
    out = []
    for i, r in enumerate(records, 1):
        if r.get("action") != "install":
            continue
        if r.get("ts") in reverted_ts:
            continue
        out.append((i, r))
    return out


def _make_backup(path: Path) -> Optional[Path]:
    if not path.exists():
        return None
    BACKUPS.mkdir(parents=True, exist_ok=True)
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    rel = str(path).lstrip("/").replace("/", "__")
    backup = BACKUPS / f"{rel}.{ts}.bak"
    shutil.copy2(path, backup)
    return backup


# ---------- ledger reading ----------

def load_ledger() -> List[Dict[str, Any]]:
    if not LEDGER.is_file():
        return []
    out = []
    for line in LEDGER.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            out.append(json.loads(line))
        except json.JSONDecodeError:
            continue
    return out


# ---------- helpers ----------

def render_path(p: Path) -> str:
    s = str(p)
    home_s = str(HOME)
    if s.startswith(home_s):
        return "~" + s[len(home_s):]
    return s


def find_package(name_or_path: str, packages_dir: Path) -> Path:
    p = Path(name_or_path).expanduser()
    if p.is_dir() and (p / "aim.toml").is_file():
        return p.resolve()
    candidate = packages_dir / name_or_path
    if candidate.is_dir() and (candidate / "aim.toml").is_file():
        return candidate.resolve()
    raise FileNotFoundError(
        f"package {name_or_path!r} not found "
        f"(looked in {packages_dir} and as a path)"
    )
