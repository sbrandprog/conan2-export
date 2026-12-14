# Conan 2: экспорт дерева сборки в автономный снапшот

> Обновление: source-only вариант, где все зависимости собираются из исходников
> и в снапшоте нет бинарных пакетов, описан в `SOURCE_ONLY.md` и реализован в
> `export_source_snapshot.py`.

## Что проверено экспериментально

Стенд создан в `experiment/` и повторяет описанную схему:

- три C++/CMake библиотеки: `mathlib`, `textlib`, `greeter`;
- у каждой библиотеки отдельный git-репозиторий с исходниками;
- у каждой библиотеки отдельный git-репозиторий с Conan-рецептом;
- версия пакета вычисляется из тега репозитория рецепта
  (`git describe --tags --abbrev=0`);
- `conandata.yml` содержит URL git-репозитория и точный commit hash;
- `source()` делает `Git.fetch_commit(url, commit)`;
- главный проект `app` — CMake-проект с consumer-`conanfile.py`,
  который тянет `greeter`, `textlib`, `mathlib`;
- профиль: Linux, GCC, Release, Ninja, `compiler.cppstd=gnu17`.

Сценарии, которые реально прогнаны:

```bash
# 1. Обычная сборка через Conan
./experiment/run_conan_baseline.sh

# 2. Экспорт снапшота
./export_conan_build_tree.py \
  --project experiment/work/app \
  --profile experiment/profiles/default \
  --conan /tmp/opencode/conanenv/bin/conan \
  --conan-home experiment/conan_home \
  --output snapshot \
  --force

# 3. Автономная сборка из снапшота
#    снапшот скопирован в другой каталог,
#    Conan убран из PATH, CONAN_HOME не задан,
#    сеть отключена через bwrap --unshare-net,
#    оригинальный Conan cache и git remotes переименованы.
cd /tmp/opencode/snapshot-relocated
./build.sh
./artifact/bin/app
```

Результат автономной сборки:

```text
Hello, ConanConan:0
2 + 3 = 5
```

То есть главный артефакт собирается без Conan и без сети, из другого пути,
при отсутствии исходного Conan cache и исходных git-ремотов.

## Главные находки по Conan 2.28

### 1. `conan graph info` недостаточно для экспорта

`conan graph info --format=json` даёт ref/revision/package_id, `cpp_info`,
`conandata`, но в нём могут быть пустыми:

- `package_folder`
- `source_folder`
- `build_folder`
- `generators_folder`

Для реального экспорта нужен `conan install --format=json`: после установки
пакетов он содержит фактические пути к recipe/source/package folder и
`generators_folder` главного проекта.

### 2. Lockfile фиксирует ревизии рецептов, но не ревизии бинарников

`conan lock create` фиксирует:

- имена/версии;
- recipe revision (`#rrev`);
- разрешённые version ranges.

В lockfile нет package revision (`#prev`). Package revision и package_id
появляются в JSON `conan install`. Поэтому экспортёр сохраняет:

- `lockfile.json` — замороженный граф рецептов;
- `manifest.json` — package_id, package revision, полный package reference,
  настройки/опции, source commit, исходные абсолютные пути.

Это и есть фактическая «заморозка» версий/ревизий на момент экспорта.

### 3. Кэш Conan 2 устроен предсказуемо

Для рецепта:

```text
~/.conan2/p/<recipe-hash>/e   # exported recipe: conanfile.py, conandata.yml, patches
~/.conan2/p/<recipe-hash>/s   # source(), если он выполнялся локально
~/.conan2/p/<recipe-hash>/es  # exported sources (например, патчи)
```

Для бинарного пакета:

```text
~/.conan2/p/b/<package-hash>/p  # package folder: include/, lib/, bin/, ...
```

Экспортёр копирует эти каталоги в `snapshot/recipes`, `snapshot/sources`,
`snapshot/packages`.

### 4. Сгенерированные CMake-файлы содержат абсолютные пути

`CMakeToolchain`/`CMakeDeps` генерируют, например:

```cmake
set(greeter_PACKAGE_FOLDER_RELEASE "/home/user/.conan2/p/b/.../p")
```

`conan_toolchain.cmake`, `*-data.cmake`, `conanbuild.sh`, `CMakePresets.json`
содержат абсолютные пути к cache. Если просто скопировать снапшот в другое
место, сборка сломается.

Решение в экспортёре:

1. При экспорте все известные абсолютные пути заменяются на маркер
   `@@SNAPSHOT@@/...`.
2. `build.sh` перед сборкой вызывает `tools/relocate.py`, который копирует
   `build/generators.template` в `build/generators` и подставляет текущий
   абсолютный путь снапшота.
3. `CMakePresets.json` не используется: `build.sh` вызывает CMake напрямую с
   `CMAKE_TOOLCHAIN_FILE` и `CMAKE_INSTALL_PREFIX`.

`conanbuild.sh` — это обычный shell-скрипт с environment, а не Conan. Его можно
source-ить в автономной сборке; экспортёр также переселяет пути внутри него.
Если в графе есть tool requirements (cmake/ninja и т.п.), их package folders
попадают в снапшот, а PATH из `conanbuild.sh` будет указывать на снапшот.

### 5. `conan cache save` не решает задачу полностью

`conan cache save` умеет упаковывать рецепты/пакеты/исходники, но:

- для восстановления нужен Conan;
- нет готовых команд сборки главного проекта;
- абсолютные пути в сгенерированных файлах всё равно надо переселять.

Поэтому используется свой экспорт через `conan install --format=json` +
копирование cache-каталогов + генерация автономного `build.sh`.

## Что делает `export_conan_build_tree.py`

Вход:

- путь к главному проекту (`conanfile.py`);
- host profile;
- build profile (по умолчанию совпадает с host);
- output directory.

Шаги:

1. `conan lock create` — фиксирует граф и recipe revisions.
2. `conan install --lockfile ... --build=missing --format=json` — доставляет
   недостающие пакеты и материализует сгенерированные файлы.
3. Проверяет, что у каждой зависимости есть `package_folder` и `prev`.
4. Копирует:
   - exported recipes (`e`);
   - exported sources (`es`, если есть);
   - source folders (`s`, если есть);
   - package folders (`p`);
   - исходники главного проекта;
   - сгенерированные `CMakeToolchain`/`CMakeDeps`.
5. Заменяет абсолютные пути на `@@SNAPSHOT@@/...`.
6. Пишет `manifest.json`, `lockfile.json`, `commands.json`, `README.md`,
   `tools/relocate.py`, `build.sh`.

Структура снапшота:

```text
snapshot/
  build.sh
  commands.json
  manifest.json
  lockfile.json
  profiles/
    host
    build
  recipes/<pkg>/export/
  recipes/<pkg>/export_source/
  sources/main/
  sources/<pkg>/
  packages/<pkg>/
  build/generators.template/
  tools/relocate.py
  artifact/              # создаётся при сборке
```

## Ограничения и важные оговорки

1. **Снапшот собирает главный проект из готовых бинарных зависимостей.**
   Рецепты и исходники зависимостей включены для анализа, но `build.sh` не
   пересобирает каждую зависимость с нуля. Полная пересборка произвольных
   Conan-рецептов без Conan означала бы повторение их `build()`/`package()`
   логики, генераторов, опций и tool requirements. Для описанной задачи
   (автономная сборка артефакта главного проекта) достаточно prebuilt package
   folders.

2. **Source folders зависимостей могут отсутствовать.**
   Если пакет был скачан как готовый бинарник, Conan мог не выполнять
   `source()`, и каталога `s` в cache нет. Тогда в снапшоте будут recipe +
   `conandata.yml` с URL/commit, но без materialized source. Для анализа это
   можно исправить отдельным шагом `git fetch` по `conandata.yml`, либо
   экспортировать снапшот после локальной сборки зависимостей.

3. **Главный проект должен быть CMake-проектом.**
   `build.sh` вызывает `cmake -S sources/main -B build/main` с toolchain-файлом.
   Если в `conanfile.py` есть дополнительные `cmake.configure(...)` аргументы,
   их можно передать через `--cmake-arg`.

4. **Если главный рецепт сам скачивает исходники в `source()`**, нужно
   использовать `--source-main`, чтобы выполнить `conan source` перед
   экспортом. Для обычного consumer-проекта с локальными исходниками это не
   требуется.

5. **Tool requirements и системные инструменты.**
   Пакеты из build context попадают в снапшот. Но компилятор (gcc/clang) —
   это системный инструмент; он должен быть доступен на машине автономной
   сборки. CMake/Ninja могут быть как системными, так и Conan-пакетами.

6. **CMake, который делает `FetchContent`/`find_package` в интернете,**
   сломает автономность. Экспортёр не может отменить сетевые обращения самого
   CMake-проекта. Для таких проектов нужен отдельный аудит CMake-скриптов.

7. **Мультиконфигурационные генераторы** (Visual Studio/Xcode/Ninja
   Multi-Config) учтены в `build.sh` через `--config`, но экспериментально
   проверен Linux/Ninja/Release. Для Windows/macOS нужен отдельный прогон.

## Рекомендуемый production-сценарий

1. В CI собрать все пакеты и главный проект через Conan (как обычно).
2. Запустить экспортёр в том же `CONAN_HOME`, где лежат собранные пакеты и
   исходники.
3. Сохранить `snapshot/` как артефакт (tar/zstd), приложив `manifest.json` и
   `lockfile.json`.
4. На машине анализа распаковать снапшот в любой путь и выполнить
   `./build.sh`.
5. Для аудита зависимостей использовать `manifest.json`:
   - полные package refs (`name/version#rrev:pkgid#prev`);
   - source URL/commit из `conandata.yml`;
   - фактические git commit/describe для source folders;
   - настройки/опции каждого узла.

## Файлы эксперимента

- `experiment/create_fixture.py` — генерация локального стенда.
- `experiment/run_conan_baseline.sh` — обычная сборка через Conan.
- `export_conan_build_tree.py` — экспортёр снапшота.
- `snapshot/` — готовый пример снапшота.
- `snapshot/build.sh` — автономная сборка.
- `snapshot/manifest.json` — замороженный граф и mapping путей.
