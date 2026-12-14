#!/usr/bin/env python3
"""Export a self-contained Conan 2 build tree for a CMake project.

The exporter is intended to be run ONCE while Conan and (optionally) the network
are available.  It freezes the resolved graph in a lockfile, materializes the
recipe/source/package folders from the Conan cache, copies the generated CMake
toolchain/CMakeDeps files, and writes a standalone ``build.sh`` that rebuilds the
main project without Conan and without network access.

Only the main project recipe/conanfile is needed as input.  Dependency versions,
recipe revisions, package revisions, sources, and prebuilt package artifacts are
discovered from the resolved graph.

Example:
    python3 export_conan_build_tree.py \
        --project path/to/main/project \
        --profile path/to/profile \
        --output snapshot

The produced snapshot has this layout:
    snapshot/
      build.sh                     # standalone build entry point
      commands.json                # exact configure/build/install commands
      manifest.json                # frozen graph and path mapping
      lockfile.json                # Conan lockfile with recipe revisions
      profiles/                    # profiles used during export
      recipes/<pkg>/export/        # exported recipe (conanfile, conandata, patches)
      sources/<pkg>/               # materialized source tree, if present in cache
      sources/main/                # main project source
      packages/<pkg>/              # prebuilt dependency package folder
      build/generators.template/   # generated toolchain/CMakeDeps with placeholders
      build/generators/            # created by build.sh at build time
      artifact/                    # CMAKE_INSTALL_PREFIX of the standalone build
"""
from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

RELOCATE_PY = r'''#!/usr/bin/env python3
"""Materialize Conan-generated files for the current snapshot location."""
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
    template = root / "build" / "generators.template"
    target = root / "build" / "generators"
    if not template.is_dir():
        print(f"error: missing {template}", file=sys.stderr)
        return 1
    if target.exists():
        shutil.rmtree(target)
    shutil.copytree(template, target, symlinks=True)

    replacement = os.fsencode(root.as_posix())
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
    print(f"relocated {rewritten} generated file(s) to {target}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''


def log(msg: str) -> None:
    print(msg, flush=True)


def run(cmd: list[str], **kwargs) -> subprocess.CompletedProcess:
    log("+ " + " ".join(cmd))
    return subprocess.run(cmd, check=True, **kwargs)


def safe_name(text: str) -> str:
    text = re.sub(r"[^A-Za-z0-9_.-]+", "_", text)
    return text.strip("_") or "item"


def conan_cmd(args: argparse.Namespace) -> str:
    if args.conan:
        return args.conan
    return os.environ.get("CONAN", "conan")


def resolve_profile(value: str, conan_home: Path) -> Path:
    """Resolve either an explicit profile path or a profile name in CONAN_HOME.

    Conan's ``-pr`` accepts both forms.  This helper keeps the exporter's own
    file handling (copying profiles, reading conf) working for both as well.
    """
    raw = os.path.expanduser(value)
    path = Path(raw)
    if path.is_file():
        return path.resolve()
    if not path.is_absolute():
        candidate = conan_home / "profiles" / raw
        if candidate.is_file():
            return candidate.resolve()
    available = []
    profiles_dir = conan_home / "profiles"
    if profiles_dir.is_dir():
        available = sorted(p.name for p in profiles_dir.iterdir() if p.is_file())
    hint = ", ".join(available) if available else "<none>"
    raise FileNotFoundError(
        f"profile {value!r} not found as a file or in {profiles_dir} "
        f"(available: {hint})"
    )


def git_info(folder: Path) -> dict:
    if not (folder / ".git").exists():
        return {}
    info: dict[str, str | bool] = {}
    try:
        info["commit"] = subprocess.check_output(
            ["git", "-C", str(folder), "rev-parse", "HEAD"], text=True,
            stderr=subprocess.DEVNULL,
        ).strip()
        info["describe"] = subprocess.check_output(
            ["git", "-C", str(folder), "describe", "--tags", "--always", "--dirty"],
            text=True, stderr=subprocess.DEVNULL,
        ).strip()
    except (OSError, subprocess.CalledProcessError):
        return {}
    return info


def copy_tree(src: Path, dst: Path, *, ignore=None) -> None:
    if not src.is_dir():
        raise FileNotFoundError(f"not a directory: {src}")
    if dst.exists():
        shutil.rmtree(dst)
    dst.parent.mkdir(parents=True, exist_ok=True)
    shutil.copytree(src, dst, symlinks=True, ignore=ignore)


def copy_optional_tree(src: Path, dst: Path, *, ignore=None) -> bool:
    if not src.is_dir():
        return False
    copy_tree(src, dst, ignore=ignore)
    return True


def dir_size(path: Path) -> int:
    total = 0
    for item in path.rglob("*"):
        if item.is_file() and not item.is_symlink():
            try:
                total += item.stat().st_size
            except OSError:
                pass
    return total


def read_profile_conf(profile: Path, key: str) -> str | None:
    text = profile.read_text(encoding="utf-8", errors="replace")
    match = re.search(
        rf"^\s*{re.escape(key)}\s*=\s*(.+?)\s*$", text, flags=re.MULTILINE
    )
    return match.group(1).strip() if match else None


def parse_bool(value: str | None) -> bool:
    return str(value).lower() in {"1", "true", "yes", "on"}


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Export a Conan 2 dependency tree into a standalone build snapshot."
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
    parser.add_argument("--build", default="missing",
                        help="Conan --build policy used while resolving (default: missing).")
    parser.add_argument("--lockfile", default=None,
                        help="Use an existing lockfile instead of creating a new one.")
    parser.add_argument("--no-remote", action="store_true",
                        help="Resolve exclusively from the local Conan cache.")
    parser.add_argument("--strip-git", action="store_true",
                        help="Do not copy .git directories into the snapshot.")
    parser.add_argument("--source-main", action="store_true",
                        help="Run 'conan source' for the main recipe before resolving. "
                             "Use this when the main recipe fetches its own sources.")
    parser.add_argument("--cmake-arg", action="append", default=[],
                        help="Extra argument passed to CMake configure (repeatable).")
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

    try:
        if args.source_main:
            run([conan, "source", str(project)], env=conan_env)

        if args.lockfile:
            shutil.copy2(Path(args.lockfile).expanduser().resolve(), lockfile)
        else:
            lock_cmd = [
                conan, "lock", "create", str(project),
                "-pr:h", str(profile), "-pr:b", str(build_profile),
                "--lockfile-out", str(lockfile),
            ]
            if args.build:
                lock_cmd += ["--build", args.build]
            if args.no_remote:
                lock_cmd.append("--no-remote")
            run(lock_cmd, env=conan_env)

        if not lockfile.is_file():
            log("error: lockfile was not created")
            return 1

        install_cmd = [
            conan, "install", str(project),
            "-pr:h", str(profile), "-pr:b", str(build_profile),
            "--lockfile", str(lockfile), "--lockfile-out", str(lockfile),
            "--format=json",
        ]
        if args.build:
            install_cmd += ["--build", args.build]
        if args.no_remote:
            install_cmd.append("--no-remote")
        with install_json_path.open("w", encoding="utf-8") as fh:
            run(install_cmd, stdout=fh, env=conan_env)

        install = json.loads(install_json_path.read_text(encoding="utf-8"))
        graph = install["graph"]
        nodes = graph["nodes"]
        root_id = next(iter(graph["root"]))
        root = nodes[root_id]

        root_source = root.get("source_folder")
        if not root_source or not Path(root_source).is_dir():
            log("error: main project source folder was not resolved by Conan")
            log("       For a recipe with source(), run 'conan source' first or")
            log("       pass a consumer conanfile.py located in the source tree.")
            return 1
        root_source = Path(root_source).resolve()
        generators_folder = root.get("generators_folder")
        if not generators_folder or not Path(generators_folder).is_dir():
            log("error: Conan did not generate CMake files for the main project")
            return 1
        generators_folder = Path(generators_folder).resolve()
        root_build = root.get("build_folder")
        root_build = Path(root_build).resolve() if root_build else None

        for node in nodes.values():
            if node["id"] == root_id:
                continue
            if not node.get("package_folder"):
                log(f"error: no binary package resolved for {node.get('ref')} "
                    f"(build: {node.get('binary')})")
                return 1
            if not node.get("prev"):
                log(f"error: no package revision resolved for {node.get('ref')}")
                return 1

        manifest: dict = {
            "format": 1,
            "created_at_utc": __import__("datetime").datetime.now(
                __import__("datetime").timezone.utc).isoformat(),
            "project": str(project),
            "profile": str(profile),
            "build_profile": str(build_profile),
            "build_policy": args.build,
            "lockfile": "lockfile.json",
            "root": {},
            "nodes": [],
            "mapping": {},
            "cmake_args": args.cmake_arg,
        }

        # ------------------------------------------------------------------
        # Main project
        # ------------------------------------------------------------------
        main_key = "main"
        main_src_dst = output / "sources" / main_key

        def main_ignore(directory: str, names: list[str]):
            ignored = set()
            for name in names:
                if name in {"build", "CMakeUserPresets.json", ".cache"}:
                    ignored.add(name)
                candidate = (Path(directory) / name).resolve()
                if candidate == output or output.is_relative_to(candidate):
                    ignored.add(name)
            return ignored

        # Exclude .git only when requested (include it otherwise for analysis).
        if args.strip_git:
            ignore = lambda d, n: main_ignore(d, n) | ({".git"} if ".git" in n else set())
        else:
            ignore = main_ignore
        copy_tree(root_source, main_src_dst, ignore=ignore)
        manifest["mapping"][str(root_source)] = "sources/main"
        manifest["mapping"][str(generators_folder)] = "build/generators"
        if root_build:
            manifest["mapping"][str(root_build)] = "build/main"

        copy_tree(generators_folder, output / "build" / "generators.template")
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
            "generators_folder_original": str(generators_folder),
            "settings": root.get("settings") or {},
            "options": root.get("options") or {},
        }

        # ------------------------------------------------------------------
        # Dependencies
        # ------------------------------------------------------------------
        for node in sorted(nodes.values(), key=lambda n: int(n["id"])):
            if node["id"] == root_id:
                continue
            ref = node.get("ref") or f"{node.get('name')}/{node.get('version')}"
            rrev = node.get("rrev") or ""
            key = safe_name(
                f"{node.get('name')}_{node.get('version')}_{rrev[:12]}_"
                f"{node.get('context')}_{(node.get('package_id') or '')[:12]}"
            )
            package_folder = Path(node["package_folder"]).resolve()
            recipe_folder = Path(node["recipe_folder"]).resolve()
            source_candidate = node.get("source_folder")
            source_folder = (
                Path(source_candidate).resolve() if source_candidate
                else recipe_folder.parent / "s"
            )
            export_source = recipe_folder.parent / "es"

            pkg_dst = output / "packages" / key
            copy_tree(package_folder, pkg_dst)
            manifest["mapping"][str(package_folder)] = f"packages/{key}"

            recipe_dst = output / "recipes" / key / "export"
            copy_tree(recipe_folder, recipe_dst)
            manifest["mapping"][str(recipe_folder)] = f"recipes/{key}/export"

            if export_source.is_dir():
                copy_optional_tree(export_source, output / "recipes" / key / "export_source")
                manifest["mapping"][str(export_source.resolve())] = (
                    f"recipes/{key}/export_source"
                )

            source_path = None
            source_info = {}
            if source_folder.is_dir():
                source_dst = output / "sources" / key
                src_ignore = None
                if args.strip_git:
                    src_ignore = lambda d, n: {".git"} if ".git" in n else set()
                copy_tree(source_folder, source_dst, ignore=src_ignore)
                source_path = f"sources/{key}"
                manifest["mapping"][str(source_folder)] = source_path
                source_info = git_info(source_folder)

            conandata = node.get("conandata") or {}
            conandata_source = None
            try:
                conandata_source = conandata["sources"][node.get("version")]
            except (KeyError, TypeError):
                pass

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
                "binary": node.get("binary"),
                "remote": node.get("binary_remote") or node.get("remote"),
                "context": node.get("context"),
                "settings": node.get("settings") or {},
                "options": node.get("options") or {},
                "requires": node.get("info", {}).get("requires") or [],
                "recipe_folder_original": str(recipe_folder),
                "package_folder_original": str(package_folder),
                "source_folder_original": str(source_folder) if source_folder.is_dir() else None,
                "recipe_path": f"recipes/{key}/export",
                "package_path": f"packages/{key}",
                "source_path": source_path,
                "source_commit": source_info,
                "conandata_source": conandata_source,
                "package_size_bytes": dir_size(pkg_dst),
            })

        # ------------------------------------------------------------------
        # Replace absolute paths in generated files with a relocatable marker.
        # ------------------------------------------------------------------
        mapping_items = sorted(
            manifest["mapping"].items(), key=lambda kv: len(kv[0]), reverse=True
        )
        template_dir = output / "build" / "generators.template"
        rewritten = 0
        leftovers: list[str] = []
        for path in template_dir.rglob("*"):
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
                # Be tolerant of Windows-style path spellings in text files.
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
        for item in leftovers[:10]:
            log("  warning: " + item)

        # ------------------------------------------------------------------
        # Persist metadata and profiles
        # ------------------------------------------------------------------
        shutil.copy2(lockfile, output / "lockfile.json")
        (output / "profiles").mkdir(parents=True, exist_ok=True)
        shutil.copy2(profile, output / "profiles" / "host")
        shutil.copy2(build_profile, output / "profiles" / "build")

        generator = read_profile_conf(profile, "tools.cmake.cmaketoolchain:generator")
        build_type = (root.get("settings") or {}).get("build_type") or ""
        multi_config = bool(generator and (
            "Multi-Config" in generator or generator in {"Visual Studio", "Xcode"}
        ))
        cmake_args = list(args.cmake_arg)

        commands = {
            "relocate": ["python3", "tools/relocate.py", "<snapshot>"],
            "environment": ["source", "build/generators/conanbuild.sh"],
            "configure": [
                "cmake", "-S", "sources/main", "-B", "build/main",
                "-G", generator or "<auto>",
                "-DCMAKE_TOOLCHAIN_FILE=build/generators/conan_toolchain.cmake",
                f"-DCMAKE_BUILD_TYPE={build_type}" if build_type else "",
                "-DCMAKE_INSTALL_PREFIX=artifact",
                "-DCMAKE_POLICY_DEFAULT_CMP0091=NEW",
                *cmake_args,
            ],
            "build": ["cmake", "--build", "build/main", "--parallel"],
            "install": ["cmake", "--install", "build/main", "--prefix", "artifact"],
            "artifact_dir": "artifact",
        }
        commands["configure"] = [x for x in commands["configure"] if x]
        (output / "commands.json").write_text(
            json.dumps(commands, indent=2) + "\n", encoding="utf-8"
        )
        (output / "tools").mkdir(exist_ok=True)
        (output / "tools" / "relocate.py").write_text(RELOCATE_PY, encoding="utf-8")
        os.chmod(output / "tools" / "relocate.py", 0o755)

        gen_literal = generator or ""
        build_type_literal = build_type or "Release"
        extra_args_code = "\n".join(
            f"CMAKE_EXTRA+=({json.dumps(x)})" for x in cmake_args
        )
        build_script = f"""#!/usr/bin/env bash
# Standalone build of the main project from this snapshot.
# Requires CMake, a C++ compiler and the build tool used by the original profile.
# Does NOT require Conan and does NOT access the network.
set -euo pipefail

SNAPSHOT="$(cd "$(dirname "${{BASH_SOURCE[0]}}")" && pwd)"
python3 "$SNAPSHOT/tools/relocate.py" "$SNAPSHOT"

if [[ -f "$SNAPSHOT/build/generators/conanbuild.sh" ]]; then
  # Generated by Conan, but it is only an environment script, not Conan itself.
  # shellcheck disable=SC1090
  source "$SNAPSHOT/build/generators/conanbuild.sh"
fi

BUILD_DIR="$SNAPSHOT/build/main"
ARTIFACT_DIR="$SNAPSHOT/artifact"
BUILD_TYPE="${{CMAKE_BUILD_TYPE:-{build_type_literal}}}"
GENERATOR="${{CMAKE_GENERATOR:-{gen_literal}}}"

if [[ -z "$GENERATOR" ]]; then
  if command -v ninja >/dev/null 2>&1; then
    GENERATOR="Ninja"
  else
    GENERATOR="Unix Makefiles"
  fi
fi

if [[ "${{KEEP_BUILD:-0}}" != "1" ]]; then
  rm -rf "$BUILD_DIR"
fi
mkdir -p "$BUILD_DIR" "$ARTIFACT_DIR"

CMAKE_EXTRA=()
{extra_args_code}

cmake -S "$SNAPSHOT/sources/main" -B "$BUILD_DIR" -G "$GENERATOR" \\
  -DCMAKE_TOOLCHAIN_FILE="$SNAPSHOT/build/generators/conan_toolchain.cmake" \\
  -DCMAKE_BUILD_TYPE="$BUILD_TYPE" \\
  -DCMAKE_INSTALL_PREFIX="$ARTIFACT_DIR" \\
  -DCMAKE_POLICY_DEFAULT_CMP0091=NEW \\
  "${{CMAKE_EXTRA[@]}}"

if [[ "{str(multi_config).lower()}" == "true" ]]; then
  cmake --build "$BUILD_DIR" --parallel --config "$BUILD_TYPE"
else
  cmake --build "$BUILD_DIR" --parallel
fi

if [[ -f "$BUILD_DIR/cmake_install.cmake" ]]; then
  if [[ "{str(multi_config).lower()}" == "true" ]]; then
    cmake --install "$BUILD_DIR" --prefix "$ARTIFACT_DIR" --config "$BUILD_TYPE"
  else
    cmake --install "$BUILD_DIR" --prefix "$ARTIFACT_DIR"
  fi
fi

echo
echo "Build finished."
echo "  build dir: $BUILD_DIR"
echo "  artifact:  $ARTIFACT_DIR"
find "$ARTIFACT_DIR" -maxdepth 4 -type f 2>/dev/null || true
"""
        (output / "build.sh").write_text(build_script, encoding="utf-8")
        os.chmod(output / "build.sh", 0o755)

        root_info = manifest["root"]
        node_rows = "\n".join(
            f"| {n['name']} | {n['version']} | `{n['recipe_revision']}` | "
            f"`{n['package_id']}` | `{n['package_revision']}` |"
            for n in manifest["nodes"]
        )
        readme = f"""# Conan build-tree snapshot

Main project: `{root_info.get('ref')}`

This snapshot was exported from the resolved Conan 2 graph. Dependency versions,
recipe revisions and package revisions are frozen in `manifest.json` and
`lockfile.json`. Dependency recipes, materialized sources and prebuilt package
folders are included, so the main project can be built without Conan and without
network access.

## Build

```bash
./build.sh
```

Useful overrides:

```bash
CMAKE_GENERATOR=Ninja CMAKE_BUILD_TYPE=Release KEEP_BUILD=1 ./build.sh
```

The install tree is written to `artifact/`. If the main CMake project has no
install rules, the build products remain in `build/main/`.

## Frozen graph

| package | version | recipe revision | package id | package revision |
|---|---|---|---|---|
{node_rows}

## Layout

- `recipes/` - exported Conan recipes (conanfile, conandata, patches)
- `sources/` - dependency source trees and `sources/main`
- `packages/` - prebuilt dependency package folders (headers, libs, bins)
- `build/generators.template/` - Conan-generated CMakeToolchain/CMakeDeps files
- `build/generators/` - recreated at build time for the current snapshot path
- `lockfile.json` - lockfile with exact recipe references/revisions
- `manifest.json` - complete graph, package revisions, source commits, path map
- `commands.json` - configure/build/install commands used by `build.sh`

## Important limit

This is a snapshot for building the **main project** from prebuilt dependency
artifacts. It is not automatically a from-source rebuild of every dependency:
recipes and sources are included for analysis, and the prebuilt package folders
are what the standalone build links against. Rebuilding arbitrary dependency
recipes without Conan would require replaying each recipe's `build()` logic and
is intentionally out of scope here.
"""
        (output / "README.md").write_text(readme, encoding="utf-8")
        (output / "manifest.json").write_text(
            json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
        )

        total_size = dir_size(output)
        log("")
        log(f"Snapshot created: {output}")
        log(f"  packages: {len(manifest['nodes'])}")
        log(f"  lockfile: {output / 'lockfile.json'}")
        log(f"  build:    {output / 'build.sh'}")
        log(f"  size:     {total_size / (1024 * 1024):.2f} MiB")
        log("")
        log("Standalone build:")
        log(f"  cd {output} && ./build.sh")
        return 0
    finally:
        if not args.keep_temp and tmp.exists():
            shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())
