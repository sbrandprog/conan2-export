#!/usr/bin/env bash
# Build the fixture with Conan 2 exactly as a normal developer would.
set -euo pipefail
HERE="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ROOT="$(dirname "$HERE")"
CONAN="${CONAN:-/tmp/opencode/conanenv/bin/conan}"
export CONAN_HOME="$HERE/conan_home"
mkdir -p "$CONAN_HOME/profiles"
[[ -f "$CONAN_HOME/settings.yml" ]] || cp "$HERE/settings.yml" "$CONAN_HOME/settings.yml"
PROFILE="$HERE/profiles/default"
cp "$PROFILE" "$CONAN_HOME/profiles/default"

"$CONAN" --version
"$CONAN" profile show -pr "$PROFILE"

for pkg in mathlib textlib greeter; do
  echo "=== conan create $pkg ==="
  "$CONAN" create "$HERE/work/$pkg-recipe" \
    -pr "$PROFILE" --build=missing -nr \
    --format=json > "$HERE/create-$pkg.json"
done

APP="$HERE/work/app"
echo "=== conan install app ==="
"$CONAN" install "$APP" -pr "$PROFILE" --build=missing -nr \
  --format=json > "$HERE/install-app.json"

echo "=== conan build app ==="
"$CONAN" build "$APP" -pr "$PROFILE"

echo "=== baseline artifact ==="
find "$APP/build" -maxdepth 4 -type f -name app -o -name '*.a' | sort
"$APP/build/Release/app"
