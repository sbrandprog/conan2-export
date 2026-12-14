#!/usr/bin/env python3
"""Create a small, fully local Conan 2 fixture that mimics the described setup:

  * each library lives in its own git source repository;
  * each Conan recipe lives in a separate recipe repository, tagged with the version;
  * conandata.yml pins the source repository URL and an exact commit hash;
  * set_version() derives the package version from the recipe repository tag;
  * recipes use C++/CMake only and fetch sources in source() via git.

The main application is a Conan 2 "consumer" conanfile.py with CMakeLists.txt.
All git remotes are local bare repositories, so no network is needed after creation.
"""
from __future__ import annotations

import os
import shutil
import subprocess
import textwrap
from pathlib import Path

ROOT = Path(__file__).resolve().parent
WORK = ROOT / "work"
REMOTES = ROOT / "remotes"


def run(cmd, cwd=None):
    print("+", " ".join(map(str, cmd)), f"(cwd={cwd})" if cwd else "")
    subprocess.run(cmd, cwd=cwd, check=True)


def write(path: Path, text: str):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(textwrap.dedent(text).lstrip("\n"))


def git_init(path: Path):
    path.mkdir(parents=True, exist_ok=True)
    run(["git", "init", "-q", "-b", "main"], cwd=path)
    run(["git", "config", "user.name", "Fixture"], cwd=path)
    run(["git", "config", "user.email", "fixture@example.invalid"], cwd=path)


def git_commit_tag(path: Path, message: str, tag: str) -> str:
    run(["git", "add", "-A"], cwd=path)
    run(["git", "commit", "-q", "-m", message], cwd=path)
    run(["git", "tag", "-a", tag, "-m", tag], cwd=path)
    out = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=path, text=True).strip()
    print(f"  {path.name}: commit {out}, tag {tag}")
    return out


def make_bare_clone(work: Path, bare: Path):
    bare.parent.mkdir(parents=True, exist_ok=True)
    if bare.exists():
        shutil.rmtree(bare)
    run(["git", "clone", "-q", "--bare", str(work), str(bare)])


# ---------------------------------------------------------------------------
# Source repositories
# ---------------------------------------------------------------------------

def make_mathlib_src() -> tuple[Path, str, str]:
    p = WORK / "mathlib-src"
    write(p / "CMakeLists.txt", """
        cmake_minimum_required(VERSION 3.20)
        project(mathlib VERSION 1.0.0 LANGUAGES CXX)

        add_library(mathlib src/math.cpp)
        target_include_directories(mathlib PUBLIC
            $<BUILD_INTERFACE:${CMAKE_CURRENT_SOURCE_DIR}/include>
            $<INSTALL_INTERFACE:include>)
        set_target_properties(mathlib PROPERTIES EXPORT_NAME mathlib)

        install(TARGETS mathlib EXPORT mathlib_targets
            ARCHIVE DESTINATION lib LIBRARY DESTINATION lib RUNTIME DESTINATION bin)
        install(DIRECTORY include/ DESTINATION include)
        install(EXPORT mathlib_targets NAMESPACE mathlib::
            FILE mathlibConfig.cmake DESTINATION lib/cmake/mathlib)
    """)
    write(p / "include/mathlib/math.h", """
        #pragma once
        namespace mathlib {
        int add(int a, int b);
        }
    """)
    write(p / "src/math.cpp", """
        #include "mathlib/math.h"
        namespace mathlib {
        int add(int a, int b) { return a + b; }
        }
    """)
    git_init(p)
    commit = git_commit_tag(p, "mathlib 1.0.0", "v1.0.0")
    make_bare_clone(p, REMOTES / "mathlib-src.git")
    return p, commit, "v1.0.0"


def make_textlib_src() -> tuple[Path, str, str]:
    p = WORK / "textlib-src"
    write(p / "CMakeLists.txt", """
        cmake_minimum_required(VERSION 3.20)
        project(textlib VERSION 2.0.0 LANGUAGES CXX)

        find_package(mathlib CONFIG REQUIRED)
        add_library(textlib src/text.cpp)
        target_include_directories(textlib PUBLIC
            $<BUILD_INTERFACE:${CMAKE_CURRENT_SOURCE_DIR}/include>
            $<INSTALL_INTERFACE:include>)
        target_link_libraries(textlib PUBLIC mathlib::mathlib)
        set_target_properties(textlib PROPERTIES EXPORT_NAME textlib)

        install(TARGETS textlib EXPORT textlib_targets
            ARCHIVE DESTINATION lib LIBRARY DESTINATION lib RUNTIME DESTINATION bin)
        install(DIRECTORY include/ DESTINATION include)
        install(EXPORT textlib_targets NAMESPACE textlib::
            FILE textlibConfig.cmake DESTINATION lib/cmake/textlib)
    """)
    write(p / "include/textlib/text.h", """
        #pragma once
        #include <string>
        namespace textlib {
        std::string twice(const std::string& value);
        }
    """)
    write(p / "src/text.cpp", """
        #include "textlib/text.h"
        #include <mathlib/math.h>
        namespace textlib {
        std::string twice(const std::string& value) {
            return value + value + ":" + std::to_string(mathlib::add(0, 0));
        }
        }
    """)
    git_init(p)
    commit = git_commit_tag(p, "textlib 2.0.0", "v2.0.0")
    make_bare_clone(p, REMOTES / "textlib-src.git")
    return p, commit, "v2.0.0"


def make_greeter_src() -> tuple[Path, str, str]:
    p = WORK / "greeter-src"
    write(p / "CMakeLists.txt", """
        cmake_minimum_required(VERSION 3.20)
        project(greeter VERSION 3.0.0 LANGUAGES CXX)

        find_package(textlib CONFIG REQUIRED)
        add_library(greeter src/greeter.cpp)
        target_include_directories(greeter PUBLIC
            $<BUILD_INTERFACE:${CMAKE_CURRENT_SOURCE_DIR}/include>
            $<INSTALL_INTERFACE:include>)
        target_link_libraries(greeter PUBLIC textlib::textlib)
        set_target_properties(greeter PROPERTIES EXPORT_NAME greeter)

        install(TARGETS greeter EXPORT greeter_targets
            ARCHIVE DESTINATION lib LIBRARY DESTINATION lib RUNTIME DESTINATION bin)
        install(DIRECTORY include/ DESTINATION include)
        install(EXPORT greeter_targets NAMESPACE greeter::
            FILE greeterConfig.cmake DESTINATION lib/cmake/greeter)
    """)
    write(p / "include/greeter/greeter.h", """
        #pragma once
        #include <string>
        namespace greeter {
        std::string make_greeting(const std::string& name);
        }
    """)
    write(p / "src/greeter.cpp", """
        #include "greeter/greeter.h"
        #include <textlib/text.h>
        namespace greeter {
        std::string make_greeting(const std::string& name) {
            return "Hello, " + textlib::twice(name);
        }
        }
    """)
    git_init(p)
    commit = git_commit_tag(p, "greeter 3.0.0", "v3.0.0")
    make_bare_clone(p, REMOTES / "greeter-src.git")
    return p, commit, "v3.0.0"


# ---------------------------------------------------------------------------
# Recipe repositories
# ---------------------------------------------------------------------------

def recipe_py(name: str, libs: list[str], requirements: list[str]) -> str:
    req_lines = "\n".join(f'                self.requires("{r}")' for r in requirements)
    return f"""
        from conan import ConanFile
        from conan.tools.cmake import CMake, CMakeDeps, CMakeToolchain, cmake_layout
        from conan.tools.scm import Git


        class {name.title()}Recipe(ConanFile):
            name = "{name}"
            license = "MIT"
            settings = "os", "compiler", "build_type", "arch"
            options = {{"shared": [True, False]}}
            default_options = {{"shared": False}}
            exports_sources = "conandata.yml"

            def set_version(self):
                # The package version is derived from the recipe repository tag.
                git = Git(self, folder=self.recipe_folder)
                self.version = git.run("describe --tags --abbrev=0").strip().lstrip("v")

            def layout(self):
                cmake_layout(self)

            def source(self):
                # Source repository and exact commit are frozen in conandata.yml.
                src = self.conan_data["sources"][self.version]
                Git(self).fetch_commit(url=src["url"], commit=src["commit"])

            def generate(self):
                CMakeDeps(self).generate()
                CMakeToolchain(self).generate()

            def build(self):
                cmake = CMake(self)
                cmake.configure()
                cmake.build()

            def package(self):
                CMake(self).install()

            def package_info(self):
                self.cpp_info.libs = [{", ".join(repr(x) for x in libs)}]

            def requirements(self):
{req_lines if req_lines else "                pass"}
    """


def make_recipe(name: str, source_url: str, source_commit: str, version: str,
                libs: list[str], requirements: list[str]) -> Path:
    p = WORK / f"{name}-recipe"
    write(p / "conandata.yml", f"""
        sources:
          "{version}":
            url: "{source_url}"
            commit: "{source_commit}"
    """)
    write(p / "conanfile.py", recipe_py(name, libs, requirements))
    git_init(p)
    git_commit_tag(p, f"{name} recipe {version}", f"v{version}")
    make_bare_clone(p, REMOTES / f"{name}-recipe.git")
    return p


# ---------------------------------------------------------------------------
# Main application (consumer)
# ---------------------------------------------------------------------------

def make_app() -> Path:
    p = WORK / "app"
    write(p / "CMakeLists.txt", """
        cmake_minimum_required(VERSION 3.20)
        project(app VERSION 0.1.0 LANGUAGES CXX)

        find_package(greeter CONFIG REQUIRED)
        find_package(mathlib CONFIG REQUIRED)
        find_package(textlib CONFIG REQUIRED)

        add_executable(app src/main.cpp)
        target_link_libraries(app PRIVATE greeter::greeter mathlib::mathlib textlib::textlib)

        install(TARGETS app RUNTIME DESTINATION bin)
    """)
    write(p / "src/main.cpp", """
        #include <greeter/greeter.h>
        #include <mathlib/math.h>
        #include <iostream>

        int main() {
            std::cout << greeter::make_greeting("Conan") << "\\n";
            std::cout << "2 + 3 = " << mathlib::add(2, 3) << "\\n";
            return 0;
        }
    """)
    write(p / "conanfile.py", """
        from conan import ConanFile
        from conan.tools.cmake import CMake, CMakeDeps, CMakeToolchain, cmake_layout
        from conan.tools.scm import Git


        class AppConan(ConanFile):
            name = "app"
            version = "0.1.0"
            settings = "os", "compiler", "build_type", "arch"

            def layout(self):
                cmake_layout(self)

            def requirements(self):
                self.requires("greeter/3.0.0")
                self.requires("textlib/2.0.0")
                self.requires("mathlib/1.0.0")

            def generate(self):
                CMakeDeps(self).generate()
                CMakeToolchain(self).generate()

            def build(self):
                cmake = CMake(self)
                cmake.configure()
                cmake.build()
    """)
    git_init(p)
    git_commit_tag(p, "app 0.1.0", "v0.1.0")
    return p


def write_profile():
    prof = ROOT / "profiles" / "default"
    write(prof, """
        [settings]
        arch=x86_64
        build_type=Release
        compiler=gcc
        compiler.cppstd=gnu17
        compiler.libcxx=libstdc++11
        compiler.version=15
        os=Linux

        [conf]
        tools.cmake.cmaketoolchain:generator=Ninja
    """)
    # The pip Conan ships its own settings.yml. Reuse the one already working on
    # this machine, which knows about GCC 16.
    existing = Path.home() / ".conan2" / "settings.yml"
    if existing.exists():
        shutil.copy2(existing, ROOT / "settings.yml")


def main():
    if WORK.exists():
        shutil.rmtree(WORK)
    if REMOTES.exists():
        shutil.rmtree(REMOTES)
    WORK.mkdir(parents=True)
    REMOTES.mkdir(parents=True)

    _, math_commit, _ = make_mathlib_src()
    _, text_commit, _ = make_textlib_src()
    _, greet_commit, _ = make_greeter_src()

    make_recipe("mathlib", (REMOTES / "mathlib-src.git").as_uri(),
                math_commit, "1.0.0", ["mathlib"], [])
    make_recipe("textlib", (REMOTES / "textlib-src.git").as_uri(),
                text_commit, "2.0.0", ["textlib"], ["mathlib/1.0.0"])
    make_recipe("greeter", (REMOTES / "greeter-src.git").as_uri(),
                greet_commit, "3.0.0", ["greeter"],
                ["textlib/2.0.0", "mathlib/1.0.0"])

    app = make_app()
    write_profile()
    print(f"\nFixture created in {ROOT}")
    print(f"Main app: {app}")
    print("Next: ./experiment/run_conan_baseline.sh")


if __name__ == "__main__":
    main()
