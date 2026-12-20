#!/bin/sh
# staged/tracked ファイルの秘密値・禁止ファイル検出。
# 秘密値そのものは出力せず、パスと行番号だけを出す。
# 違反があれば exit 1、無ければ exit 0。
set -u

root=$(git rev-parse --show-toplevel 2>/dev/null) || {
    printf 'check_secrets: not a git repository\n' >&2
    exit 2
}
cd "$root" || exit 2

status=0

staged=$(git -c core.quotepath=false diff --cached --name-only --diff-filter=ACMR)
if [ -n "$staged" ]; then
    files="$staged"
    from_index=1
else
    files=$(git -c core.quotepath=false ls-files)
    from_index=0
fi
tracked=$(git -c core.quotepath=false ls-files)
all_names=$(printf '%s\n%s\n' "$staged" "$tracked" | sed '/^$/d' | sort -u)

# 禁止ファイル名
while IFS= read -r path; do
    [ -n "$path" ] || continue
    base=${path##*/}
    bad=0
    case "$base" in
        .env|.env.*|.auth_token|.gemini_key|state.json|search_state.json|*.log|*.jsonl|*.png)
            bad=1 ;;
    esac
    case "/$path/" in
        */venv/*) bad=1 ;;
    esac
    if [ "$bad" = 1 ]; then
        printf 'forbidden file: %s\n' "$path" >&2
        status=1
    fi
done <<EOF
$all_names
EOF

# 実値パターン (プレースホルダや短いサンプルは対象外)
patterns='sk-[A-Za-z0-9_-]{20,}|AIza[0-9A-Za-z_-]{30,}|ghp_[A-Za-z0-9]{30,}|-----BEGIN [A-Z ]*PRIVATE KEY-----|Authorization: Bearer [A-Za-z0-9._~+/=-]{16,}'

while IFS= read -r file; do
    [ -n "$file" ] || continue
    if [ "$from_index" = 1 ]; then
        git show ":$file" 2>/dev/null \
            | grep -n -I -E -e "$patterns" \
            | awk -v f="$file" -F: '{print f ":" $1}' >&2
        hits=$(git show ":$file" 2>/dev/null | grep -c -I -E -e "$patterns")
    else
        [ -f "$file" ] || continue
        grep -n -I -E -e "$patterns" -- "$file" 2>/dev/null \
            | awk -v f="$file" -F: '{print f ":" $1}' >&2
        hits=$(grep -c -I -E -e "$patterns" -- "$file" 2>/dev/null)
    fi
    [ "${hits:-0}" -gt 0 ] && status=1
done <<EOF
$files
EOF

exit "$status"
