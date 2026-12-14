#!/usr/bin/env python3
"""Export a Conan 2 build tree as a source-only, offline-buildable snapshot.

Unlike the binary proof of concept, this exporter never puts Conan binary
packages into the snapshot.  It forces Conan to build every dependency from
source once, captures each package's source tree, Conan-generated CMake files,
and exact CMake commands, and then emits a standalone ``build.sh`` which
rebuilds all dependencies and the main project in topological order.

At export time Conan and network access may be used.  At build time only the
snapshot is needed: no Conan, no network, no binary package cache.

Tested with Conan 2.28 and C++/CMake recipes that fetch sources from git in
``source()`` and derive versions from git tags.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from collections import defaultdict
from pathlib import Path

from export_conan_build_tree import (
    copy_optional_tree,
    copy_tree,
    dir_size,
    git_info,
    log,
    read_profile_conf,
    resolve_profile,
    safe_name,
)

HOOK_PY = r'''# Conan hook used only during snapshot export.
import json
import os
import shutil
from pathlib import Path


def _safe(text):
    for ch in '/#:@ ':
        text = text.replace(ch, '_')
    return text


def post_build(conanfile):
    stage = os.environ.get("CONAN_EXPORT_STAGE")
    if not stage:
        return
    name = conanfile.name
    version = conanfile.version
    context = getattr(conanfile, "context", "host")
    key = _safe(f"{name}_{version}_{context}")
    out = Path(stage) / key
    out.mkdir(parents=True, exist_ok=True)

    source = Path(conanfile.source_folder).resolve() if conanfile.source_folder else None
    build = Path(conanfile.build_folder).resolve() if conanfile.build_folder else None
    generators = Path(conanfile.generators_folder).resolve() if conanfile.generators_folder else None
    package = Path(conanfile.package_folder).resolve() if conanfile.package_folder else None

    meta = {
        "ref": str(conanfile.ref),
        "name": name,
        "version": version,
        "context": context,
        "recipe_folder": str(conanfile.recipe_folder),
        "export_sources_folder": str(conanfile.export_sources_folder) if getattr(conanfile, "export_sources_folder", None) else None,
        "source_folder": str(source) if source else None,
        "build_folder": str(build) if build else None,
        "generators_folder": str(generators) if generators else None,
        "package_folder": str(package) if package else None,
    }
    (out / "meta.json").write_text(json.dumps(meta, indent=2))

    if source and source.is_dir():
        top_build_dir = None
        if build:
            try:
                rel = build.relative_to(source)
                if rel.parts:
                    top_build_dir = rel.parts[0]
            except ValueError:
                pass

        def ignore(directory, names):
            ignored = set()
            for item in names:
                if item in {".git", "CMakeUserPresets.json", "conaninfo.txt", "conanmanifest.txt"}:
                    ignored.add(item)
                if Path(directory).resolve() == source and item == top_build_dir:
                    ignored.add(item)
            return ignored

        dst = out / "source"
        if dst.exists():
            shutil.rmtree(dst)
        shutil.copytree(source, dst, symlinks=True, ignore=ignore)

    if generators and generators.is_dir():
        dst = out / "generators"
        if dst.exists():
            shutil.rmtree(dst)
        shutil.copytree(generators, dst, symlinks=True)
'''

RELOCATE_PY = r'''#!/usr/bin/env python3
"""Recreate Conan-generated directories for the current snapshot location."""
from __future__ import annotations
import os
import shutil
import sys
from pathlib import Path

PLACEHOLDER = b"@@SNAPSHOT@@"


def main() -> int:
    if len(sys.argv) != 2:
        print("usage: relocate.py <snapshot-root>", file=sys.stderr)
        return 2
    root = Path(sys.argv[1]).resolve()
    templates = sorted(root.rglob("generators.template"))
    if not templates:
        print(f"error: no generators.template found under {root}", file=sys.stderr)
        return 1
    replacement = os.fsencode(root.as_posix())
    total = 0
    for template in templates:
        target = template.parent / "generators"
        if target.exists():
            shutil.rmtree(target)
        shutil.copytree(template, target, symlinks=True)
        rewritten = 0
        for path in target.rglob("*"):
            if not path.is_file():
                continue
            try:
                data = path.read_bytes()
            except OSError:
                continue
            if PLACEHOLDER not in data:
                continue
            path.write_bytes(data.replace(PLACEHOLDER, replacement))
            rewritten += 1
        total += rewritten
        print(f"relocated {rewritten} file(s) to {target}")
    print(f"relocated {total} generated file(s) total")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''


def conan_cmd(args: argparse.Namespace) -> str:
    if args.conan:
        return args.conan
    return os.environ.get("CONAN", "conan")


def run_checked(cmd: list[str], *, env=None, stdout=None, stderr=None):
    log("+ " + " ".join(cmd))
    return subprocess.run(cmd, check=True, env=env, stdout=stdout, stderr=stderr)


def strip_ansi(text: str) -> str:
    return re.sub(r"\x1b\[[0-9;]*[A-Za-z]", "", text)


def _path_basename(token: str) -> str:
    token = token.replace("\\", "/")
    return token.rsplit("/", 1)[-1].lower()


def command_basename(command: str) -> str:
    """Return the executable basename for commands with Unix or Windows paths."""
    text = command.strip()
    if text.startswith('"'):
        end = text.find('"', 1)
        token = text[1:end] if end != -1 else text[1:]
    elif text.startswith("'"):
        end = text.find("'", 1)
        token = text[1:end] if end != -1 else text[1:]
    else:
        token = text.split(None, 1)[0]
    return _path_basename(token)


def normalize_ref(ref: str) -> str:
    """Drop revision/package-id decorations from a recipe reference."""
    return ref.split("#", 1)[0].split(":", 1)[0].strip()


def parse_configure(cmd: str):
    parts = shlex.split(cmd)
    if not parts or _path_basename(parts[0]) not in {"cmake", "cmake.exe"}:
        return None
    parts = parts[1:]
    generator = None
    extra: list[str] = []
    source = None
    i = 0
    while i < len(parts):
        arg = parts[i]
        if arg == "-G":
            if i + 1 < len(parts):
                generator = parts[i + 1]
                i += 2
                continue
        if arg.startswith("-DCMAKE_TOOLCHAIN_FILE="):
            i += 1
            continue
        if arg.startswith("-DCMAKE_INSTALL_PREFIX="):
            i += 1
            continue
        if arg in ("-S", "--source-dir"):
            if i + 1 < len(parts):
                source = parts[i + 1]
                i += 2
                continue
        if arg.startswith("-S") and len(arg) > 2:
            source = arg[2:]
            i += 1
            continue
        if arg in ("-B", "--build-dir"):
            i += 2
            continue
        if arg.startswith("-B") and len(arg) > 2:
            i += 1
            continue
        if arg.startswith("-"):
            extra.append(arg)
            i += 1
            continue
        if source is None:
            source = arg
        else:
            extra.append(arg)
        i += 1
    return generator, extra, source


def parse_build(cmd: str):
    parts = shlex.split(cmd)
    if "--build" not in parts:
        return None
    target = None
    extras: list[str] = []
    i = parts.index("--build") + 1
    if i < len(parts):
        i += 1  # build dir
    while i < len(parts):
        arg = parts[i]
        if arg == "--":
            break
        if arg in ("--target", "-t"):
            if i + 1 < len(parts):
                target = parts[i + 1]
                i += 2
                continue
        if arg in ("--config", "--parallel", "-j"):
            # The generated script always uses --parallel; --config is handled
            # separately only for multi-config generators.
            i += 2 if arg in ("--config", "-j") else 1
            continue
        if arg.startswith("--config=") or arg.startswith("-j"):
            i += 1
            continue
        extras.append(arg)
        i += 1
    return target, extras


def parse_install(cmd: str):
    parts = shlex.split(cmd)
    if "--install" not in parts:
        return None
    i = parts.index("--install") + 1
    if i < len(parts):
        i += 1  # build dir
    extras: list[str] = []
    while i < len(parts):
        arg = parts[i]
        if arg == "--prefix":
            i += 2
            continue
        if arg.startswith("--prefix="):
            i += 1
            continue
        extras.append(arg)
        i += 1
    return extras


def parse_commands(log_text: str) -> dict[str, list[str]]:
    """Parse both Conan logging formats used around 2.32-2.35.

    Old format (Conan <= 2.33 for build commands):
        helper/1.0.0: RUN: cmake ...
    New sectioned format (Conan >= 2.32 markers, >= 2.34 unprefixed build RUN):
        >>> Build step for helper/1.0.0
        RUN: cmake ...
    """
    commands: dict[str, list[str]] = defaultdict(list)
    current_ref = None

    step_pattern = re.compile(
        r"^>>>\s+(?:Generate|Build)\s+step\s+for\s+(?P<ref>\S+)\s*$"
    )
    package_step_pattern = re.compile(
        r"^>>>\s+Package\s+step\s+for\s+(?P<ref>[^\s:]+/[^\s:]+)"
    )
    source_step_pattern = re.compile(r"^>>>\s+Source\s+step\b")
    scoped_pattern = re.compile(
        r"^(?P<ref>[^\s:]+/[^\s:]+):\s+"
        r"(?:Calling|Running|Generating|Getting|Packaging)\b"
    )
    run_pattern = re.compile(
        r"^(?:(?P<ref>[^\s:]+/[^\s:]+):\s+)?RUN:\s+(?P<cmd>.+)$"
    )

    for line in strip_ansi(log_text).splitlines():
        line = line.strip()
        match = step_pattern.match(line)
        if match:
            current_ref = normalize_ref(match.group("ref"))
            continue
        match = package_step_pattern.match(line)
        if match:
            current_ref = normalize_ref(match.group("ref"))
            continue
        if source_step_pattern.match(line):
            current_ref = None
            continue
        match = scoped_pattern.match(line)
        if match:
            current_ref = normalize_ref(match.group("ref"))
            continue
        match = run_pattern.match(line)
        if not match:
            continue
        ref = normalize_ref(match.group("ref")) if match.group("ref") else current_ref
        cmd = match.group("cmd")
        if ref and command_basename(cmd) in {"cmake", "cmake.exe"}:
            commands[ref].append(cmd)
    return commands


def command_meta(ref_commands: list[str], node: dict, profile_generator: str | None):
    configure_cmd = None
    build_cmd = None
    install_cmd = None
    for command in ref_commands:
        parts = shlex.split(command)
        if "--build" in parts:
            build_cmd = command
        elif "--install" in parts:
            install_cmd = command
        else:
            configure_cmd = command

    generator = profile_generator
    extra: list[str] = []
    if configure_cmd:
        parsed = parse_configure(configure_cmd)
        if parsed:
            parsed_gen, parsed_extra, _source = parsed
            generator = parsed_gen or generator
            extra = parsed_extra
    build_type = (node.get("settings") or {}).get("build_type")
    if build_type and not any(x.startswith("-DCMAKE_BUILD_TYPE=") for x in extra):
        extra.append(f"-DCMAKE_BUILD_TYPE={build_type}")

    target = None
    if build_cmd:
        parsed_build = parse_build(build_cmd)
        if parsed_build:
            target, _ = parsed_build
    install_extra = parse_install(install_cmd) if install_cmd else []
    return {
        "configure": configure_cmd,
        "build": build_cmd,
        "install": install_cmd,
        "generator": generator or "",
        "configure_extra": extra,
        "build_target": target,
        "install_extra": install_extra or [],
        "commands_found": bool(ref_commands),
        "has_build": build_cmd is not None,
    }


def topo_order(nodes: dict, selected_ids: set[str], root_id: str) -> list[str]:
    indegree = {node_id: 0 for node_id in selected_ids}
    children: dict[str, set[str]] = {node_id: set() for node_id in selected_ids}
    for node_id in selected_ids:
        node = nodes[node_id]
        for dep_id in (node.get("dependencies") or {}):
            if dep_id in selected_ids:
                children[dep_id].add(node_id)
                indegree[node_id] += 1

    ready = sorted([n for n in selected_ids if indegree[n] == 0], key=lambda x: int(x))
    order: list[str] = []
    while ready:
        node_id = ready.pop(0)
        order.append(node_id)
        for child in sorted(children[node_id], key=lambda x: int(x)):
            indegree[child] -= 1
            if indegree[child] == 0:
                ready.append(child)
                ready.sort(key=lambda x: int(x))
    if len(order) != len(selected_ids):
        remaining = sorted(selected_ids - set(order), key=lambda x: int(x))
        raise RuntimeError(f"dependency cycle detected among nodes: {remaining}")
    if root_id in order:
        order.remove(root_id)
        order.append(root_id)
    return order


def sq(value: str) -> str:
    return shlex.quote(str(value))


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Export a source-only Conan 2 build tree snapshot."
    )
    parser.add_argument("--project", required=True,
                        help="Main project directory or path to its conanfile.py.")
    parser.add_argument("--profile", required=True,
                        help="Host profile: a path or a profile name from CONAN_HOME/profiles.")
    parser.add_argument("--build-profile", default=None,
                        help="Build profile: a path or a profile name from CONAN_HOME/profiles.")
    parser.add_argument("--output", required=True,
                        help="Snapshot directory to create.")
    parser.add_argument("--conan", default=None,
                        help="Conan executable (default: $CONAN or 'conan').")
    parser.add_argument("--conan-home", default=None,
                        help="Value for CONAN_HOME while exporting.")
    parser.add_argument("--build", default="*",
                        help="Conan --build policy (default: '*', rebuild all).")
    parser.add_argument("--lockfile", default=None,
                        help="Use an existing lockfile instead of creating a new one.")
    parser.add_argument("--no-remote", action="store_true",
                        help="Resolve exclusively from the local Conan cache.")
    parser.add_argument("--skip-build-context", action="store_true",
                        help="Do not rebuild tool_requires/build-context packages; "
                             "assume the environment provides those tools.")
    parser.add_argument("--include-build-context", action="store_true",
                        help=argparse.SUPPRESS)  # backwards-compatible no-op (now default)
    parser.add_argument("--strip-git", action="store_true",
                        help="Do not copy .git directories of the main source.")
    parser.add_argument("--cmake-arg", action="append", default=[],
                        help="Extra argument passed to the main CMake configure (repeatable).")
    parser.add_argument("--force", action="store_true",
                        help="Delete an existing output directory.")
    parser.add_argument("--keep-temp", action="store_true",
                        help="Keep the temporary export directory inside the output.")
    args = parser.parse_args()

    conan = conan_cmd(args)
    if shutil.which(conan) is None and not Path(conan).is_file():
        log(f"error: Conan executable not found: {conan}")
        return 2

    conan_env = os.environ.copy()
    conan_env["NO_COLOR"] = "1"
    if args.conan_home:
        conan_home = Path(args.conan_home).expanduser().resolve()
        conan_env["CONAN_HOME"] = str(conan_home)
    else:
        conan_home = Path(subprocess.check_output(
            [conan, "config", "home"], text=True, env=conan_env
        ).strip()).resolve()

    project = Path(args.project).expanduser().resolve()
    if project.is_file():
        project = project.parent
    if not (project / "conanfile.py").is_file():
        log(f"error: no conanfile.py in {project}")
        return 2

    try:
        profile = resolve_profile(args.profile, conan_home)
        build_profile = (
            resolve_profile(args.build_profile, conan_home)
            if args.build_profile else profile
        )
    except FileNotFoundError as exc:
        log(f"error: {exc}")
        return 2

    output = Path(args.output).expanduser().resolve()
    if output.exists():
        if not args.force:
            log(f"error: output already exists: {output} (use --force)")
            return 2
        shutil.rmtree(output)
    output.mkdir(parents=True)

    tmp = output / ".export-tmp"
    tmp.mkdir()
    lockfile = tmp / "conan.lock"
    install_json_path = tmp / "install.json"
    build_log_path = tmp / "conan-build.log"
    stage_dir = tmp / "stage"

    hooks_dir = conan_home / "extensions" / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    hook_path = hooks_dir / "hook_zzzz_conan_export_stage.py"
    hook_backup = None
    if hook_path.exists():
        hook_backup = hook_path.with_suffix(".bak")
        shutil.move(hook_path, hook_backup)
    hook_path.write_text(HOOK_PY, encoding="utf-8")

    try:
        if args.lockfile:
            shutil.copy2(Path(args.lockfile).expanduser().resolve(), lockfile)
        else:
            cmd = [
                conan, "lock", "create", str(project),
                "-pr:h", str(profile), "-pr:b", str(build_profile),
                "--lockfile-out", str(lockfile), "--build", args.build,
            ]
            if args.no_remote:
                cmd.append("--no-remote")
            run_checked(cmd, env=conan_env)

        install_cmd = [
            conan, "install", str(project),
            "-pr:h", str(profile), "-pr:b", str(build_profile),
            "--lockfile", str(lockfile), "--lockfile-out", str(lockfile),
            "--build", args.build, "--format=json", "-vstatus",
        ]
        if args.no_remote:
            install_cmd.append("--no-remote")
        stage_env = conan_env.copy()
        stage_env["CONAN_EXPORT_STAGE"] = str(stage_dir)
        with install_json_path.open("w", encoding="utf-8") as out, \
                build_log_path.open("w", encoding="utf-8") as err:
            run_checked(install_cmd, env=stage_env, stdout=out, stderr=err)
    finally:
        if hook_path.exists():
            hook_path.unlink()
        if hook_backup and hook_backup.exists():
            shutil.move(hook_backup, hook_path)
        if not args.keep_temp:
            # The stage is needed only while this function runs.
            pass

    install = json.loads(install_json_path.read_text(encoding="utf-8"))
    graph = install["graph"]
    nodes = graph["nodes"]
    root_id = next(iter(graph["root"]))
    root = nodes[root_id]

    root_source = root.get("source_folder")
    if not root_source or not Path(root_source).is_dir():
        log("error: main source folder was not resolved by Conan")
        log("       For a recipe that fetches its own sources, run 'conan source' first")
        log("       or point --project to a consumer conanfile.py in the source tree.")
        return 1
    root_source = Path(root_source).resolve()
    root_generators = root.get("generators_folder")
    if not root_generators or not Path(root_generators).is_dir():
        log("error: Conan did not generate CMake files for the main project")
        return 1
    root_generators = Path(root_generators).resolve()
    root_build = Path(root["build_folder"]).resolve() if root.get("build_folder") else None

    stages: dict[tuple, dict] = {}
    if stage_dir.is_dir():
        for meta_path in stage_dir.glob("*/meta.json"):
            meta = json.loads(meta_path.read_text(encoding="utf-8"))
            key = (meta.get("name"), meta.get("version"), meta.get("context", "host"))
            meta["stage_dir"] = str(meta_path.parent)
            stages[key] = meta

    logs = build_log_path.read_text(encoding="utf-8", errors="replace")
    commands = parse_commands(logs)
    profile_generator = read_profile_conf(profile, "tools.cmake.cmaketoolchain:generator")

    skippable_context = args.skip_build_context
    selected_ids: set[str] = set()
    skipped: list[dict] = []
    for node in nodes.values():
        node_id = node["id"]
        if node_id == root_id:
            continue
        if not node.get("package_folder"):
            log(f"error: no package folder resolved for {node.get('ref')}")
            return 1
        if skippable_context and node.get("context") == "build":
            skipped.append(node)
            continue
        selected_ids.add(node_id)

    try:
        order = topo_order(nodes, selected_ids, root_id)
    except RuntimeError as exc:
        log(f"error: {exc}")
        return 1

    manifest: dict = {
        "format": 1,
        "mode": "source-only",
        "created_at_utc": __import__("datetime").datetime.now(
            __import__("datetime").timezone.utc).isoformat(),
        "project": str(project),
        "profile": str(profile),
        "build_profile": str(build_profile),
        "build_policy": args.build,
        "lockfile": "lockfile.json",
        "contains_prebuilt_binaries": False,
        "root": {},
        "nodes": [],
        "skipped_build_context": [
            {"ref": n.get("ref"), "context": n.get("context")} for n in skipped
        ],
        "build_order": [],
        "mapping": {},
        "cmake_args": args.cmake_arg,
    }

    # Main source
    def main_ignore(directory: str, names: list[str]):
        ignored = set()
        for name in names:
            if name in {"build", "CMakeUserPresets.json", ".cache"}:
                ignored.add(name)
            candidate = (Path(directory) / name).resolve()
            if candidate == output or output.is_relative_to(candidate):
                ignored.add(name)
        return ignored

    if args.strip_git:
        ignore = lambda d, n: main_ignore(d, n) | ({".git"} if ".git" in n else set())
    else:
        ignore = main_ignore
    copy_tree(root_source, output / "sources" / "main", ignore=ignore)
    manifest["mapping"][str(root_source)] = "sources/main"
    manifest["mapping"][str(root_generators)] = "build/main/generators"
    if root_build:
        manifest["mapping"][str(root_build)] = "build/main/build"
    copy_tree(root_generators, output / "build" / "main" / "generators.template")
    manifest["root"] = {
        "ref": root.get("ref"),
        "name": root.get("name"),
        "version": root.get("version"),
        "package_id": root.get("package_id"),
        "recipe": root.get("recipe"),
        "source_folder_original": str(root_source),
        "source_commit": git_info(root_source),
        "source_path": "sources/main",
        "build_folder_original": str(root_build) if root_build else None,
        "generators_folder_original": str(root_generators),
        "settings": root.get("settings") or {},
        "options": root.get("options") or {},
    }

    node_by_id = {node["id"]: node for node in nodes.values()}
    build_plan: list[dict] = []
    for node_id in order:
        if node_id == root_id:
            continue
        node = node_by_id[node_id]
        ref = node.get("ref") or f"{node.get('name')}/{node.get('version')}"
        rrev = node.get("rrev") or ""
        key = safe_name(
            f"{node.get('name')}_{node.get('version')}_{rrev[:12]}_"
            f"{node.get('context')}_{(node.get('package_id') or '')[:12]}"
        )
        stage = stages.get((node.get("name"), node.get("version"), node.get("context", "host")))
        if not stage:
            log(f"error: no staged source/generators for {ref}. "
                f"Try --build='*' (the default) so Conan rebuilds it.")
            return 1
        stage_path = Path(stage["stage_dir"])
        staged_source = stage_path / "source"
        staged_generators = stage_path / "generators"
        if not staged_source.is_dir():
            log(f"error: staged source missing for {ref}: {staged_source}")
            return 1
        if not staged_generators.is_dir():
            log(f"error: staged generators missing for {ref}: {staged_generators}")
            return 1

        source_path = output / "sources" / key
        copy_tree(staged_source, source_path, ignore=(lambda d, n: {".git"} if ".git" in n else set()) if args.strip_git else None)
        generators_path = output / "build" / "deps" / key / "generators.template"
        copy_tree(staged_generators, generators_path)
        recipe_path = output / "recipes" / key / "export"
        copy_tree(Path(node["recipe_folder"]), recipe_path)

        export_source = Path(node["recipe_folder"]).parent / "es"
        if export_source.is_dir():
            copy_optional_tree(export_source, output / "recipes" / key / "export_source")

        package_folder = Path(node["package_folder"]).resolve()
        original_source = Path(stage["source_folder"]).resolve() if stage.get("source_folder") else None
        original_build = Path(stage["build_folder"]).resolve() if stage.get("build_folder") else None
        original_generators = Path(stage["generators_folder"]).resolve() if stage.get("generators_folder") else None
        original_package = Path(stage["package_folder"]).resolve() if stage.get("package_folder") else None
        install_rel = f"installs/{key}"
        source_rel = f"sources/{key}"
        build_rel = f"build/deps/{key}/build"
        generators_rel = f"build/deps/{key}/generators"

        manifest["mapping"][str(package_folder)] = install_rel
        if original_package:
            manifest["mapping"][str(original_package)] = install_rel
        if original_source:
            manifest["mapping"][str(original_source)] = source_rel
        if original_build:
            manifest["mapping"][str(original_build)] = build_rel
        if original_generators:
            manifest["mapping"][str(original_generators)] = generators_rel
        manifest["mapping"][str(Path(node["recipe_folder"]).resolve())] = f"recipes/{key}/export"
        if export_source.is_dir():
            manifest["mapping"][str(export_source.resolve())] = f"recipes/{key}/export_source"
        # The materialized source folder from the recipe cache can differ from
        # the build-root copy; include it too for completeness.
        cache_source = Path(node["recipe_folder"]).parent / "s"
        if cache_source.is_dir():
            manifest["mapping"][str(cache_source.resolve())] = source_rel

        ref_commands = commands.get(f"{node.get('name')}/{node.get('version')}", [])
        cmd_meta = command_meta(ref_commands, node, profile_generator)
        if node.get("context") == "build" and not cmd_meta["configure"]:
            # Conan 2.34+ may emit RUN lines without a package scope.  If the
            # log parser still cannot associate a command, fall back to a
            # generic CMake configure for CMake-based tool packages.
            if ((staged_source / "CMakeLists.txt").is_file()
                    and (staged_generators / "conan_toolchain.cmake").is_file()):
                log(f"warning: no parsed CMake configure command for build-context "
                    f"{ref}; synthesizing one from staged source/generators")
                cmd_meta = command_meta([], node, profile_generator)
            else:
                log(f"error: build-context package {ref} did not expose a CMake "
                    f"configure command, and it does not look like a CMake project. "
                    f"Use --skip-build-context if it is a system tool, or extend the "
                    f"exporter for its build system.")
                return 1

        manifest["build_order"].append(key)
        manifest["nodes"].append({
            "id": node.get("id"),
            "ref": ref,
            "name": node.get("name"),
            "version": node.get("version"),
            "recipe_revision": rrev or None,
            "package_id": node.get("package_id"),
            "package_revision": node.get("prev"),
            "package_ref": (
                f"{ref}:{node.get('package_id')}#{node.get('prev')}"
                if node.get("prev") else f"{ref}:{node.get('package_id')}"
            ),
            "context": node.get("context"),
            "settings": node.get("settings") or {},
            "options": node.get("options") or {},
            "requires": node.get("info", {}).get("requires") or [],
            "recipe_path": f"recipes/{key}/export",
            "source_path": source_rel,
            "install_path": install_rel,
            "build_path": build_rel,
            "generators_path": generators_rel,
            "source_commit": git_info(cache_source) if cache_source.is_dir() else {},
            "conandata_source": (node.get("conandata") or {}).get("sources", {}).get(node.get("version")),
            "commands": {
                "configure": cmd_meta["configure"],
                "build": cmd_meta["build"],
                "install": cmd_meta["install"],
                "generator": cmd_meta["generator"],
                "configure_extra": cmd_meta["configure_extra"],
                "build_target": cmd_meta["build_target"],
                "install_extra": cmd_meta["install_extra"],
            },
        })
        build_plan.append({
            **cmd_meta,
            "key": key,
            "ref": ref,
            "source": source_rel,
            "build": build_rel,
            "generators": generators_rel,
            "install": install_rel,
        })

    # Map build-context packages that will not be rebuilt; keep paths valid but
    # make it explicit that they are not part of the source build.
    for node in skipped:
        key = safe_name(
            f"{node.get('name')}_{node.get('version')}_{(node.get('rrev') or '')[:12]}_"
            f"{node.get('context')}_{(node.get('package_id') or '')[:12]}"
        )
        manifest["mapping"][str(Path(node["package_folder"]).resolve())] = f"build/skipped-tools/{key}"

    # Relocate every generated text file to snapshot-relative placeholders.
    mapping_items = sorted(
        manifest["mapping"].items(), key=lambda kv: len(kv[0]), reverse=True
    )
    template_dirs = sorted(output.rglob("generators.template"))
    rewritten = 0
    leftovers: list[str] = []
    for template in template_dirs:
        for path in template.rglob("*"):
            if not path.is_file():
                continue
            try:
                text = path.read_text(encoding="utf-8")
            except (UnicodeDecodeError, OSError):
                continue
            original = text
            for old, rel in mapping_items:
                replacement = "@@SNAPSHOT@@/" + rel
                text = text.replace(old, replacement)
                old_win = old.replace("/", "\\")
                if old_win != old:
                    text = text.replace(old_win, replacement.replace("/", "\\"))
            if text != original:
                path.write_text(text, encoding="utf-8")
                rewritten += 1
            for old, _ in mapping_items:
                if old in text:
                    leftovers.append(f"{path.relative_to(output)}: {old}")
                    break
    log(f"rewrote {rewritten} generated file(s); "
        f"{len(leftovers)} potential unresolved path(s)")
    for item in leftovers[:15]:
        log("  warning: " + item)

    shutil.copy2(lockfile, output / "lockfile.json")
    (output / "profiles").mkdir(parents=True, exist_ok=True)
    shutil.copy2(profile, output / "profiles" / "host")
    shutil.copy2(build_profile, output / "profiles" / "build")
    (output / "tools").mkdir(exist_ok=True)
    (output / "tools" / "relocate.py").write_text(RELOCATE_PY, encoding="utf-8")
    os.chmod(output / "tools" / "relocate.py", 0o755)

    build_type = (root.get("settings") or {}).get("build_type") or "Release"
    profile_gen_literal = profile_generator or ""
    main_generator = profile_gen_literal or "Ninja"
    main_multi_config = bool(
        main_generator and (
            "Multi-Config" in main_generator or main_generator in {"Visual Studio", "Xcode"}
        )
    )

    def render_package_block(pkg: dict) -> str:
        source = pkg["source"]
        build = pkg["build"]
        generators = pkg["generators"]
        install = pkg["install"]
        generator = pkg["generator"] or profile_gen_literal
        extra = list(pkg["configure_extra"])
        if not any(x.startswith("-DCMAKE_BUILD_TYPE=") for x in extra):
            extra.append(f"-DCMAKE_BUILD_TYPE={build_type}")
        extra_lines = "\n".join(f"    {sq(arg)}" for arg in extra)
        target = pkg["build_target"]
        target_arg = f" --target {sq(target)}" if target else ""
        install_extra = " ".join(sq(x) for x in pkg["install_extra"])
        install_extra = (" " + install_extra) if install_extra else ""
        gen_arg = f"-G {sq(generator)} " if generator else ""
        run_build = pkg["has_build"] or not pkg["commands_found"]
        build_line = (
            f'  cmake --build "$BUILD" --parallel{target_arg}\n'
            if run_build else ""
        )
        return f"""
# {pkg['ref']}
echo "=== building {pkg['ref']} ==="
SRC="$SNAPSHOT/{source}"
BUILD="$SNAPSHOT/{build}"
GEN="$SNAPSHOT/{generators}"
INSTALL="$SNAPSHOT/{install}"
if [[ "${{KEEP_BUILD:-0}}" != "1" ]]; then rm -rf "$BUILD"; fi
mkdir -p "$BUILD" "$INSTALL"
(
  if [[ -f "$GEN/conanbuild.sh" ]]; then
    # Generated environment script (not Conan itself).
    # shellcheck disable=SC1090
    source "$GEN/conanbuild.sh"
  fi
  CMAKE_ARGS=(
    -DCMAKE_TOOLCHAIN_FILE="$GEN/conan_toolchain.cmake"
    -DCMAKE_INSTALL_PREFIX="$INSTALL"
{extra_lines}
  )
  cmake -S "$SRC" -B "$BUILD" {gen_arg}"${{CMAKE_ARGS[@]}}"
{build_line}  cmake --install "$BUILD" --prefix "$INSTALL"{install_extra}
)
"""

    package_blocks = "\n".join(render_package_block(pkg) for pkg in build_plan)

    main_extra = list(args.cmake_arg)
    if not any(x.startswith("-DCMAKE_BUILD_TYPE=") for x in main_extra):
        main_extra.append(f"-DCMAKE_BUILD_TYPE={build_type}")
    main_extra_lines = "\n".join(f"    {sq(arg)}" for arg in main_extra)
    main_gen_arg = f"-G {sq(main_generator)} " if main_generator else ""
    main_target_args = (
        f' --config "$BUILD_TYPE"' if main_multi_config else ""
    )
    main_install_config = (
        f' --config "$BUILD_TYPE"' if main_multi_config else ""
    )

    skipped_dirs = "\n".join(
        f'mkdir -p "$SNAPSHOT/build/skipped-tools/{safe_name(f"{n.get('name')}_{n.get('version')}_{(n.get('rrev') or '')[:12]}_{n.get('context')}_{(n.get('package_id') or '')[:12]}")}"'
        for n in skipped
    )

    build_script = f"""#!/usr/bin/env bash
# Source-only Conan snapshot build.
# Rebuilds every dependency and the main project from sources in this snapshot.
# Requires CMake, a C++ compiler and a build tool (Ninja or Make).
# Does NOT require Conan and does NOT access the network.
set -euo pipefail

SNAPSHOT="$(cd "$(dirname "${{BASH_SOURCE[0]}}")" && pwd)"
python3 "$SNAPSHOT/tools/relocate.py" "$SNAPSHOT"

BUILD_TYPE="${{CMAKE_BUILD_TYPE:-{build_type}}}"
mkdir -p "$SNAPSHOT/build/skipped-tools" "$SNAPSHOT/artifact"
{skipped_dirs}
{package_blocks}
echo "=== building main project ==="
MAIN_SRC="$SNAPSHOT/sources/main"
MAIN_BUILD="$SNAPSHOT/build/main/build"
MAIN_GEN="$SNAPSHOT/build/main/generators"
ARTIFACT="$SNAPSHOT/artifact"
if [[ "${{KEEP_BUILD:-0}}" != "1" ]]; then rm -rf "$MAIN_BUILD"; fi
mkdir -p "$MAIN_BUILD" "$ARTIFACT"
(
  if [[ -f "$MAIN_GEN/conanbuild.sh" ]]; then
    # shellcheck disable=SC1090
    source "$MAIN_GEN/conanbuild.sh"
  fi
  MAIN_CMAKE_ARGS=(
    -DCMAKE_TOOLCHAIN_FILE="$MAIN_GEN/conan_toolchain.cmake"
    -DCMAKE_INSTALL_PREFIX="$ARTIFACT"
    -DCMAKE_POLICY_DEFAULT_CMP0091=NEW
{main_extra_lines}
  )
  cmake -S "$MAIN_SRC" -B "$MAIN_BUILD" {main_gen_arg}"${{MAIN_CMAKE_ARGS[@]}}"
  cmake --build "$MAIN_BUILD" --parallel{main_target_args}
  if [[ -f "$MAIN_BUILD/cmake_install.cmake" ]]; then
    cmake --install "$MAIN_BUILD" --prefix "$ARTIFACT"{main_install_config}
  fi
)

echo
echo "Source-only build finished."
echo "  dependency installs: $SNAPSHOT/installs"
echo "  main build dir:      $MAIN_BUILD"
echo "  artifact:            $ARTIFACT"
find "$ARTIFACT" -maxdepth 4 -type f 2>/dev/null || true
"""
    (output / "build.sh").write_text(build_script, encoding="utf-8")
    os.chmod(output / "build.sh", 0o755)

    commands_json = {
        "relocate": ["python3", "tools/relocate.py", "<snapshot>"],
        "build_order": manifest["build_order"],
        "dependencies": [
            {
                "ref": pkg["ref"],
                "source": pkg["source"],
                "build": pkg["build"],
                "generators": pkg["generators"],
                "install": pkg["install"],
                "generator": pkg["generator"],
                "configure_extra": pkg["configure_extra"],
                "build_target": pkg["build_target"],
                "install_extra": pkg["install_extra"],
                "environment": (
                    f"source {pkg['generators']}/conanbuild.sh"
                    if (output / (pkg["generators"] + ".template") / "conanbuild.sh").is_file()
                    else None
                ),
            }
            for pkg in build_plan
        ],
        "main": {
            "source": "sources/main",
            "build": "build/main/build",
            "generators": "build/main/generators",
            "artifact": "artifact",
            "generator": main_generator,
            "cmake_args": args.cmake_arg,
        },
    }
    (output / "commands.json").write_text(
        json.dumps(commands_json, indent=2) + "\n", encoding="utf-8"
    )

    rows = "\n".join(
        f"| {n['name']} | {n['version']} | `{n['recipe_revision']}` | "
        f"`{n['package_id']}` | `{n['package_revision']}` |"
        for n in manifest["nodes"]
    )
    skipped_text = ""
    if manifest["skipped_build_context"]:
        skipped_text = (
            "\n## Skipped build-context packages\n\n"
            "These packages were not rebuilt from source because they are tool "
            "requirements and `--include-build-context` was not supplied. The "
            "environment is expected to provide the corresponding tools.\n\n"
            + "\n".join(f"- `{x['ref']}`" for x in manifest["skipped_build_context"])
            + "\n"
        )
    readme = f"""# Source-only Conan build-tree snapshot

Main project: `{manifest['root'].get('ref')}`

This snapshot contains **no prebuilt dependency binaries**. It contains source
trees, exported Conan recipes, per-package Conan-generated CMake files, and a
standalone `build.sh` that rebuilds all dependencies and the main project in
topological order.

## Build

```bash
./build.sh
```

The final install tree is in `artifact/`; dependency install prefixes are in
`installs/`. Set `KEEP_BUILD=1` to keep dependency/main build directories.

## Frozen graph

| package | version | recipe revision | package id | package revision |
|---|---|---|---|---|
{rows}
{skipped_text}
## Layout

- `recipes/` - exported Conan recipes (conanfile, conandata, patches)
- `sources/main/` - main project source
- `sources/<pkg>/` - dependency source trees
- `build/deps/<pkg>/generators.template/` - per-package CMakeToolchain/CMakeDeps
- `build/main/generators.template/` - main project Conan CMake files
- `installs/` - created at build time; dependency install prefixes
- `artifact/` - created at build time; main project install prefix
- `lockfile.json` - frozen recipe references/revisions
- `manifest.json` - graph, source commits, package revisions, commands
- `commands.json` - normalized build commands and order

## Important limits

- All host dependencies must use CMake and expose a normal configure/build/install
  flow (Conan's `CMake` helper). Non-CMake recipes are not replayed.
- Build-context packages (tool requirements) are rebuilt from source by
  default. Use `--skip-build-context` when they are system tools that should not
  be part of the snapshot.
- The compiler, CMake and Ninja/Make are environment prerequisites, not part of
  the snapshot.
"""
    (output / "README.md").write_text(readme, encoding="utf-8")
    (output / "manifest.json").write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
    )

    if (output / "packages").exists():
        log("error: internal error: binary packages directory was created")
        return 1

    total_size = dir_size(output)
    log("")
    log(f"Source-only snapshot created: {output}")
    log(f"  dependencies to build: {len(build_plan)}")
    log(f"  build order: {', '.join(manifest['build_order'])}")
    log(f"  lockfile: {output / 'lockfile.json'}")
    log(f"  build:    {output / 'build.sh'}")
    log(f"  size:     {total_size / (1024 * 1024):.2f} MiB")
    log("")
    log("Standalone source build:")
    log(f"  cd {output} && ./build.sh")

    if not args.keep_temp:
        shutil.rmtree(tmp, ignore_errors=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
