#!/bin/sh
# staged/index 全体の秘密値・禁止ファイル検出。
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
tracked=$(git -c core.quotepath=false ls-files)
all_names=$(printf '%s\n%s\n' "$staged" "$tracked" | sed '/^$/d' | sort -u)

# 禁止ファイル名
while IFS= read -r path; do
    [ -n "$path" ] || continue
    base=${path##*/}
    bad=0
    case "$base" in
        .env.example|.env.sample|*.env.example|*.env.sample|*.pub)
            bad=0 ;;
        .env|.env.*|*.env|.netrc|id_rsa*|*.pem|*.key|\
        .auth_token|.token|.gemini_key|state.json|state.json.lock|search_state.json|\
        *.log|*.jsonl|*.db*|*.wav|*.pcm|*.opus|\
        last_shot.png|step[0-9]*-*.png|fail-*.png|xperia-*.png)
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
patterns='sk-[A-Za-z0-9_-]{20,}|AIza[0-9A-Za-z_-]{30,}|gh[pousr]_[A-Za-z0-9]{20,}|github_pat_[A-Za-z0-9_]{20,}|glpat-[A-Za-z0-9_-]{10,}|GOCSPX-[A-Za-z0-9_-]{10,}|ya29\.[A-Za-z0-9_-]{10,}|AKIA[0-9A-Z]{16}|ASIA[0-9A-Z]{16}|xox[baprs]-[A-Za-z0-9-]{10,}|hf_[A-Za-z0-9]{20,}|pypi-[A-Za-z0-9_-]{20,}|npm_[A-Za-z0-9]{20,}|tskey-[A-Za-z0-9_-]{10,}|[Aa]uthorization: [Bb]earer [A-Za-z0-9._~+/=-]{16,}|-----BEGIN [A-Z0-9 ]*PRIVATE KEY-----|-----BEGIN PGP PRIVATE KEY[- ]BLOCK-----'

# index 全体を検査。index 版が無ければ作業ツリーを読む。
while IFS= read -r file; do
    [ -n "$file" ] || continue
    hits=$( { if git show ":$file" >/dev/null 2>&1; then
                  git show ":$file"
              elif [ -f "$file" ]; then
                  cat -- "$file"
              else
                  :
              fi; } \
        | grep -n -I -E -e "$patterns" \
        | awk -v f="$file" -F: '{print f ":" $1}' )
    if [ -n "$hits" ]; then
        printf '%s\n' "$hits" >&2
        status=1
    fi
done <<EOF
$tracked
EOF

exit "$status"
