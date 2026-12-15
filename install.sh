#!/usr/bin/env bash
# Install ptpython-lens into ptpython's config folder.
#
# By default each file is symlinked, so the repository stays the source of
# truth and `git pull` updates the REPL. Existing files with the same name are
# moved aside to <name>.bak-<timestamp> first.
#
#   ./install.sh          symlink the files
#   ./install.sh --copy   copy them instead
set -euo pipefail

usage() {
    sed -n '2,9p' "$0" | sed 's/^# \{0,1\}//'
}

mode=link
case "${1:-}" in
    "") ;;
    --copy) mode=copy ;;
    -h | --help) usage; exit 0 ;;
    *) echo "unknown option: $1" >&2; usage >&2; exit 2 ;;
esac

src="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)/ptpython_config"
dest="${XDG_CONFIG_HOME:-$HOME/.config}/ptpython"
stamp="$(date +%Y%m%d-%H%M%S)"

mkdir -p "$dest"
for file in "$src"/*.py; do
    name="$(basename "$file")"
    target="$dest/$name"
    if [[ -L "$target" && "$(readlink -f "$target")" == "$(readlink -f "$file")" ]]; then
        echo "ok      $name (already linked)"
        continue
    fi
    if [[ -e "$target" || -L "$target" ]]; then
        mv "$target" "$target.bak-$stamp"
        echo "backup  $name -> $name.bak-$stamp"
    fi
    if [[ "$mode" == link ]]; then
        ln -s "$file" "$target"
    else
        cp "$file" "$target"
    fi
    echo "$mode    $name"
done
echo "Installed into $dest. Restart ptpython to load it."
