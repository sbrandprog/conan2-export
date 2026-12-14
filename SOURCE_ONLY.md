# Source-only снапшот Conan 2

Этот документ описывает доработку после proof of concept: в снапшоте больше
нет бинарных пакетов зависимостей. Все компоненты собираются из исходников в
изолированной среде только из данных снапшота.

## Что изменилось

Старый экспортёр `export_conan_build_tree.py` копировал `package_folder` из
Conan cache и собирал только главный проект. Это было доказательством идеи, но
не удовлетворяло требованию «зависимости тоже нужно собирать».

Новый экспортёр: `export_source_snapshot.py`.

Он:

1. Разрешает граф и замораживает recipe revisions в lockfile.
2. Принудительно собирает все host-зависимости из исходников через Conan
   (`--build='*'`), чтобы получить materialized sources и сгенерированные
   CMake-файлы для каждого пакета.
3. Во время сборки через временный Conan hook сохраняет:
   - source tree каждого пакета;
   - `generators/` каждого пакета (`CMakeToolchain` + `CMakeDeps`);
   - точные пути source/build/generators/package для каждого пакета.
4. Парсит лог Conan и извлекает реальные команды:
   - `cmake ...` configure;
   - `cmake --build ...`;
   - `cmake --install ...`.
5. Копирует рецепты, исходники, сгенерированные CMake-файлы, но **не копирует**
   `package_folder` и не копирует объектные файлы/библиотеки.
6. Заменяет абсолютные пути в сгенерированных файлах на
   `@@SNAPSHOT@@/...`.
7. Генерирует `build.sh`, который собирает зависимости в топологическом
   порядке, устанавливает каждую в `installs/<pkg>`, затем собирает главный
   проект в `artifact/`.

## Проверка

Стенд: `mathlib -> textlib -> greeter -> app`.

Экспорт:

```bash
./export_source_snapshot.py \
  --project experiment/work/app \
  --profile default \
  --conan /tmp/opencode/conanenv/bin/conan \
  --conan-home experiment/conan_home \
  --output snapshot-src \
  --force
```

Перед сборкой в снапшоте проверено отсутствие бинарных артефактов:

- нет каталога `packages/`;
- нет `*.a`, `*.so`, `*.o`, `*.exe`;
- нет ELF/ar/MZ-файлов (кроме `.git` главного проекта, если он не отключён).

Автономная сборка:

- снапшот скопирован в другой каталог;
- `conan` отсутствует в `PATH`;
- `CONAN_HOME` не задан;
- сеть отключена через `bwrap --unshare-net`;
- оригинальный Conan cache и git-remotes переименованы.

Результат:

```text
=== building mathlib/1.0.0 ===
=== building textlib/2.0.0 ===
=== building greeter/3.0.0 ===
=== building main project ===

Source-only build finished.
...
Hello, ConanConan:0
2 + 3 = 5
```

После сборки:

```text
snapshot/
  installs/mathlib.../lib/libmathlib.a
  installs/textlib.../lib/libtextlib.a
  installs/greeter.../lib/libgreeter.a
  artifact/bin/app
```

То есть все зависимости были реально собраны из исходников, а не взяты из
Conan cache.

## Как устроен build.sh

Порядок берётся из зависимостей графа. Для каждого пакета:

```bash
(
  source build/deps/<pkg>/generators/conanbuild.sh   # если есть
  cmake -S sources/<pkg> -B build/deps/<pkg>/build \
    -G Ninja \
    -DCMAKE_TOOLCHAIN_FILE=build/deps/<pkg>/generators/conan_toolchain.cmake \
    -DCMAKE_INSTALL_PREFIX=installs/<pkg> \
    ... captured configure args ...
  cmake --build build/deps/<pkg>/build --parallel
  cmake --install build/deps/<pkg>/build --prefix installs/<pkg>
)
```

Затем главный проект собирается с его `CMakeToolchain`/`CMakeDeps`, где пути
к зависимостям уже указывают на `installs/<pkg>`.

`conanbuild.sh` — это только environment-скрипт, сгенерированный Conan. Сам
Conan для сборки не нужен.

## Зачем нужен hook

Conan при `conan install --build=*` может создать временный build folder и
удалить его после упаковки. Если просто запустить установку и потом читать
cache, для части пакетов можно не найти source/build/generators. Поэтому
экспортёр временно кладёт hook в:

```text
$CONAN_HOME/extensions/hooks/hook_zzzz_conan_export_stage.py
```

Hook на событии `post_build` копирует source и generators в staging-каталог.
После экспорта hook удаляется (или восстанавливается предыдущий файл с таким
именем).

## Формат лога Conan

Экспортёр понимает оба формата вывода:

- Conan ≤ 2.33: команды часто имеют scope пакета:
  ```text
  helper/2.1.4: RUN: cmake ...
  ```
- Conan ≥ 2.34: build/package выполняются с очищенным `display_name`, поэтому
  `RUN:` идёт без префикса, а пакет определяется по секции:
  ```text
  >>> Build step for helper/2.1.4
  Calling build()
  RUN: cmake ...
  ```

Секционные маркеры `>>> Build step for <ref>` появились в Conan 2.32.0,
а потеря префикса у build-команд — в Conan 2.34.0. Парсер поддерживает оба
варианта, включая `cmake.exe` и полные пути к CMake.

Если в рецепте есть только `cmake.configure()` и `cmake.install()` без
`cmake.build()` (типичный CMake-modules/header-only helper), экспортёр не
добавляет шаг `cmake --build` для такого пакета.

## Ограничения

1. **Только CMake-рецепты.**  
   Replay основан на командах `cmake`, `cmake --build`, `cmake --install`.
   Рецепты на Meson/Autotools/Bazel и т.п. не поддерживаются автоматически.

2. **Build-context пакеты (`tool_requires`) собираются по умолчанию.**  
   Это нужно для CMake-пакетов с helper-модулями, которые подключаются через
   `tool_requires`. Если tool-пакеты — это системные инструменты, которые не
   должны попадать в снапшот, используйте `--skip-build-context`. Для
   build-context пакетов действует то же ограничение: их рецепт должен уметь
   replay через CMake configure/build/install.

3. **Компилятор, CMake и Ninja/Make — prerequisites.**  
   Они не входят в снапшот. Снапшот гарантирует отсутствие бинарных
   артефактов проекта и зависимостей, но не бинарного toolchain.

4. **Экспорт может быть дорогим.**  
   `--build='*'` пересобирает все зависимости в Conan cache, чтобы получить
   консистентные source/generators/commands. Это делается один раз при
   экспорте; автономная сборка уже не использует Conan.

5. **Не все произвольные `build()`-сценарии покрыты.**  
   Если рецепт делает что-то нестандартное после `cmake.install()` (например,
   копирует файлы вручную), это не попадёт в replay. Для таких рецептов нужен
   ручной шаг в `build.sh` или расширение экспортёра.

6. **Source-only снапшот не является bit-for-bit воспроизводимой сборкой.**  
   Он фиксирует версии/ревизии, исходники и команды, но результат зависит от
   компилятора, CMake, системных библиотек и окружения.

## Профили из CONAN_HOME

`--profile` и `--build-profile` принимают либо путь к файлу профиля, либо имя
профиля из `CONAN_HOME/profiles`. Это работает и с профилями, установленными
корпоративным `conan config install`:

```bash
./export_source_snapshot.py \
  --project /path/to/main \
  --profile corporate-linux-release \
  --conan-home /path/to/conan_home \
  --output /path/to/snapshot \
  --force
```

Если `--conan-home` не указан, используется `conan config home`.

## Опции

```text
--project PATH                 главный проект/conanfile.py
--profile VALUE                host profile: путь к файлу или имя профиля
                               из CONAN_HOME/profiles
--build-profile VALUE          build profile: путь или имя из CONAN_HOME/profiles
                               (по умолчанию = host)
--output PATH                  каталог снапшота
--conan PATH                   путь к conan
--conan-home PATH              CONAN_HOME на время экспорта
--build POLICY                 Conan --build (по умолчанию '*')
--lockfile PATH                готовый lockfile
--no-remote                    только локальный cache
--skip-build-context           не собирать tool_requires, считать их частью окружения
--include-build-context        устаревший no-op: build-context теперь включён
--strip-git                    не копировать .git главного проекта
--cmake-arg ARG                доп. аргумент CMake для главного проекта
--force                        удалить существующий output
```

## Команды

```bash
# 1. Обычная сборка стенда через Conan (для генерации пакетов/исходников)
./experiment/run_conan_baseline.sh

# 2. Source-only экспорт
./export_source_snapshot.py \
  --project experiment/work/app \
  --profile default \
  --conan /tmp/opencode/conanenv/bin/conan \
  --conan-home experiment/conan_home \
  --output snapshot-src \
  --force

# 3. Автономная сборка всех компонентов
cd snapshot-src
./build.sh
./artifact/bin/app
```
