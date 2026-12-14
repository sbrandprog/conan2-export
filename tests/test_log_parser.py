import unittest

from export_source_snapshot import command_meta, parse_commands


CONFIGURE = (
    'cmake -G "Ninja" '
    '-DCMAKE_TOOLCHAIN_FILE="generators/conan_toolchain.cmake" '
    '-DCMAKE_INSTALL_PREFIX="/tmp/pkg" "/tmp/src"'
)
INSTALL = 'cmake --install "/tmp/build" --prefix "/tmp/pkg"'
BUILD = 'cmake --build "/tmp/build" -- -j8'


class LogParserTests(unittest.TestCase):
    def test_conan_228_prefixed_run_lines(self):
        log = "\n".join([
            "helper/1.0.0: Calling build()",
            f"helper/1.0.0: RUN: {CONFIGURE}",
            f"helper/1.0.0: RUN: {BUILD}",
            f"helper/1.0.0: RUN: {INSTALL}",
        ])
        commands = parse_commands(log)
        self.assertEqual(len(commands["helper/1.0.0"]), 3)

    def test_conan_233_build_prefixed_install_unprefixed(self):
        log = "\n".join([
            ">>> Build step for helper/1.0.0",
            "helper/1.0.0: Calling build()",
            f"helper/1.0.0: RUN: {CONFIGURE}",
            ">>> Package step for helper/1.0.0:abc123",
            "Calling package()",
            f"RUN: {INSTALL}",
        ])
        commands = parse_commands(log)
        self.assertEqual(commands["helper/1.0.0"][0], CONFIGURE)
        self.assertEqual(commands["helper/1.0.0"][1], INSTALL)

    def test_conan_234_and_235_unprefixed_build_and_install(self):
        log = "\n".join([
            ">>> Generate step for helper/1.0.0",
            ">>> Build step for helper/1.0.0",
            "Calling build()",
            "Running CMake.configure()",
            f"RUN: {CONFIGURE}",
            ">>> Package step for helper/1.0.0:abc123",
            "Calling package()",
            f"RUN: {INSTALL}",
        ])
        commands = parse_commands(log)
        self.assertEqual(commands["helper/1.0.0"], [CONFIGURE, INSTALL])

    def test_reference_and_windows_cmake_path(self):
        log = "\n".join([
            ">>> Build step for helper/1.0.0",
            'RUN: "C:\\Program Files\\CMake\\bin\\cmake.exe" -G "Ninja" '
            '-DCMAKE_INSTALL_PREFIX="C:\\pkg" "C:\\src"',
        ])
        commands = parse_commands(log)
        self.assertIn("helper/1.0.0", commands)
        self.assertIn("cmake.exe", commands["helper/1.0.0"][0])

    def test_configure_only_recipe_does_not_require_build(self):
        node = {"settings": {"build_type": "Release"}}
        meta = command_meta([CONFIGURE, INSTALL], node, "Ninja")
        self.assertTrue(meta["commands_found"])
        self.assertFalse(meta["has_build"])
        self.assertEqual(meta["configure"], CONFIGURE)


if __name__ == "__main__":
    unittest.main()
