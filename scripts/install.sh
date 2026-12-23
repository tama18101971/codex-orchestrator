#!/usr/bin/env bash
set -eo pipefail
export LC_ALL=C

die() { printf 'Error: %s\n' "$*" >&2; exit 1; }
mode=install
if [[ ${1-} == --uninstall ]]; then mode=uninstall; shift; fi
project=.
dry=0
while (( $# )); do
    case $1 in
        --project) (( $# >= 2 )) || die '--project requires a directory'; project=$2; shift ;;
        --dry-run) dry=1 ;;
        -h|--help) printf 'Usage: %s [--project DIR] [--dry-run]\n' "$0"; exit ;;
        *) die "unknown argument: $1" ;;
    esac
    shift
done
[[ -d $project ]] || die "project directory does not exist: $project"
root=$(cd -P -- "$project" && pwd -P)
package=$(cd -P -- "$(dirname -- "$0")/.." && pwd -P)
[[ $root != "$package" && $root != / ]] || die 'select a separate project directory'
skill=.agents/skills/orchestrator
balance=.agents/skills/openrouter-key-balance
planner=.agents/skills/project-planner
state=.codex-orchestrator
manifest=$state/manifest
files=("$skill/SKILL.md" "$skill/agents/openai.yaml" "$skill/references/models.md")
files+=("$skill/scripts/orchestrator.py" "$skill/scripts/provider.py" "$skill/scripts/workspace.py")
files+=("$balance/SKILL.md" "$balance/agents/openai.yaml" "$balance/scripts/check_balance.py")
files+=("$skill/scripts/planbundle.py")
files+=("$planner/SKILL.md" "$planner/agents/openai.yaml" "$planner/scripts/planner.py")
files+=("$skill/references/openrouter.md" "$skill/references/host-checks.md" "$skill/references/recovery.md" "$skill/references/planbundle.md")
begin='<!-- codex-orchestrator:begin -->'
end='<!-- codex-orchestrator:end -->'
bom=$'\xef\xbb\xbf'

check_path() {
    local relative=$1 kind=$2 current=$root part
    local -a parts
    IFS=/ read -r -a parts <<< "$relative"
    for part in "${parts[@]}"; do
        current=$current/$part
        [[ ! -L $current ]] || die "symbolic link at $current"
        if [[ -e $current ]]; then
            if [[ $current == "$root/$relative" && $kind == file ]]; then
                [[ -f $current ]] || die "expected a regular file: $current"
            else
                [[ -d $current ]] || die "expected a directory: $current"
            fi
        fi
    done
}

if command -v sha256sum >/dev/null; then
    digest() { sha256sum | cut -d ' ' -f 1; }
elif command -v shasum >/dev/null; then
    digest() { shasum -a 256 | cut -d ' ' -f 1; }
else
    die 'sha256sum or shasum is required'
fi

load_text() {
    local path=$1
    cmp -s "$path" <(tr -d '\000' < "$path") || die "unsupported encoding or unreadable file: $path"
    value=$(cat -- "$path" && printf .)
    value=${value%.}
}

read_agents() {
    local rest line raw
    prefix= before= managed= after= value=
    [[ -f $root/AGENTS.md ]] || return 0
    load_text "$root/AGENTS.md"
    if [[ $value == "$bom"* ]]; then prefix=$bom; value=${value#"$bom"}; fi
    rest=$value
    local section=before
    while [[ -n $rest ]]; do
        line=${rest%%$'\n'*}
        raw=$line
        if [[ $rest == *$'\n'* ]]; then
            raw+=$'\n'
            rest=${rest#*$'\n'}
        else
            rest=
        fi
        case $line in
            *"$begin"*)
                [[ ${line%$'\r'} == "$begin" && $section == before ]] || die 'conflicting start marker in AGENTS.md'
                section=managed
                ;;
            *"$end"*)
                [[ ${line%$'\r'} == "$end" && $section == managed ]] || die 'conflicting end marker in AGENTS.md'
                managed+=$raw
                section=after
                continue
                ;;
        esac
        case $section in
            before) before+=$raw ;;
            managed) managed+=$raw ;;
            after) after+=$raw ;;
        esac
    done
    [[ $section != managed ]] || die 'missing end marker in AGENTS.md'
}

check_path "$state/backups" dir
check_path .codex-orchestrator.lock dir
check_path "$manifest" file
check_path AGENTS.md file

lock= backup= scratch=
plan=()
changed=()
cleanup() {
    local result=$?
    trap - EXIT
    if (( result != 0 )) && (( ${#changed[@]} != 0 )); then
        printf 'Operation failed. Restoring changed files from %s\n' "$backup" >&2
        local i file
        for ((i=${#changed[@]}-1; i>=0; i--)); do
            file=${changed[i]}
            if [[ -f $backup/$file ]]; then
                write_file "$file" < "$backup/$file" || printf 'Restore manually: %s\n' "$file" >&2
            else
                rm -f -- "$root/$file" || printf 'Inspect manually: %s\n' "$file" >&2
            fi
        done
    fi
    if [[ -n $scratch ]]; then rm -f -- "$scratch"; fi
    if [[ -n $lock ]]; then rmdir -- "$lock" || true; fi
    exit "$result"
}
trap cleanup EXIT
trap 'exit 130' INT
trap 'exit 143' TERM
if (( ! dry )); then
    mkdir -- "$root/.codex-orchestrator.lock" || die 'another operation is active or left a lock'
    lock=$root/.codex-orchestrator.lock
fi

owned=0
if [[ -f $root/$manifest ]]; then
    load_text "$root/$manifest"
    # Hash order and file count are fixed for each generation.
    case $value in
        codex-orchestrator/1$'\n'*) count=3 ;;
        codex-orchestrator/2$'\n'*) count=6 ;;
        codex-orchestrator/3$'\n'*) count=9 ;;
        codex-orchestrator/4$'\n'*) count=10 ;;
        codex-orchestrator/5$'\n'*) count=13 ;;
        codex-orchestrator/6$'\n'*) count=17 ;;
        *) die 'invalid installation manifest' ;;
    esac
    pattern=$'^codex-orchestrator/[123456]\nversion ([0-9]+\\.[0-9]+\\.[0-9]+)\nagents (created|existing)\nblock ([0-9a-f]{64})\n'
    for ((i=0; i<count; i++)); do pattern+=$'([0-9a-f]{64})\n'; done
    pattern+='$'
    [[ $value =~ $pattern ]] || die 'invalid installation manifest'
    installed_version=${BASH_REMATCH[1]}
    agents_origin=${BASH_REMATCH[2]}
    block_hash=${BASH_REMATCH[3]}
    hashes=("${BASH_REMATCH[@]:4}")
    owned=1
elif [[ $mode == uninstall ]]; then
    printf 'No managed installation found.\n'
    exit
fi
checked=${#files[@]}
[[ $mode != uninstall ]] || checked=$count
for file in "${files[@]:0:checked}"; do check_path "$file" file; done
if [[ $mode == install ]] && (( ! owned || count < 9 )); then
    [[ ! -e $root/$balance ]] || die "unmanaged skill directory already exists: $balance"
fi
if [[ $mode == install ]] && (( ! owned || count < 13 )); then
    [[ ! -e $root/$planner ]] || die "unmanaged skill directory already exists: $planner"
fi
read_agents
if (( owned )); then
    [[ -n $managed && $(printf '%s' "$managed" | digest) == "$block_hash" ]] ||
        die 'the AGENTS.md managed section is missing or edited. Resolve it before proceeding'
    for i in "${!files[@]}"; do
        (( i < checked )) || break
        file=${files[i]}
        if (( i >= count )); then
            [[ $mode == uninstall || ! -e $root/$file ]] || die "unmanaged file: $file"
            continue
        fi
        [[ ! -e $root/$file || $(digest < "$root/$file") == "${hashes[i]}" ]] ||
            die "installed file was edited: $file. Preserve a copy and resolve the conflict first"
    done
else
    [[ -z $managed ]] || die 'AGENTS.md already contains an unowned managed section'
    [[ ! -e $root/$skill ]] || die "unmanaged skill directory already exists: $skill"
    agents_origin=created
    if [[ -f $root/AGENTS.md ]]; then agents_origin=existing; fi
fi

if [[ $mode == install ]]; then
    for file in VERSION scripts/agents-block.md "${files[@]}"; do
        [[ -s $package/$file && -f $package/$file ]] || die "missing package file: $file"
    done
    version=$(tr -d '\r' < "$package/VERSION")
    [[ $version =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]] || die 'invalid package version'
    new_block=$begin$'\n'$(tr -d '\r' < "$package/scripts/agents-block.md")$'\n'$end$'\n'
    if (( owned )); then
        new_agents=$prefix$before$new_block$after
        printf 'Update %s to %s in %s\n' "$installed_version" "$version" "$root"
    else
        new_agents=$prefix$new_block$before
        printf 'Install %s in %s\n' "$version" "$root"
    fi
    new_manifest=$(printf 'codex-orchestrator/6\nversion %s\nagents %s\nblock %s\n' \
        "$version" "$agents_origin" "$(printf '%s' "$new_block" | digest)"
        for file in "${files[@]}"; do digest < "$package/$file"; done)
    new_manifest+=$'\n'
    for file in "${files[@]}"; do
        if ! cmp -s "$package/$file" "$root/$file"; then plan+=("$file"); fi
    done
    if ! cmp -s <(printf '%s' "$new_agents") "$root/AGENTS.md"; then plan+=(AGENTS.md); fi
    if ! cmp -s <(printf '%s' "$new_manifest") "$root/$manifest"; then plan+=("$manifest"); fi
else
    printf 'Uninstall %s from %s\n' "$installed_version" "$root"
    new_agents=$prefix$before$after
    for file in "${files[@]:0:count}"; do
        if [[ -f $root/$file ]]; then plan+=("$file"); fi
    done
    plan+=(AGENTS.md "$manifest")
fi
if (( ${#plan[@]} == 0 )); then printf 'Already up to date.\n'; exit; fi
for file in "${plan[@]}"; do printf '  %s\n' "$file"; done
if (( dry )); then printf 'Dry run. No files written.\n'; exit; fi

mkdir -p -- "$root/$state/backups"
backup=$(mktemp -d "$root/$state/backups/operation.XXXXXXXX")
chmod 700 "$backup"
for file in "${plan[@]}"; do
    if [[ -f $root/$file ]]; then
        mkdir -p -- "$backup/$(dirname -- "$file")"
        cp -p -- "$root/$file" "$backup/$file"
    fi
done

write_file() {
    local file=$1 target=$root/$1
    mkdir -p -- "$(dirname -- "$target")" || return 1
    scratch=$(mktemp "$target.XXXXXXXX") || return 1
    if [[ -f $root/$file ]]; then cp -p -- "$root/$file" "$scratch" || return 1; fi
    cat > "$scratch" || return 1
    mv -f -- "$scratch" "$target" || return 1
    scratch=
}

for file in "${plan[@]}"; do
    changed+=("$file")
    case $file in
        AGENTS.md)
            if [[ $mode == uninstall && $agents_origin == created && -z $new_agents ]]; then
                rm -- "$root/$file"
            else
                write_file "$file" < <(printf '%s' "$new_agents")
            fi ;;
        "$manifest")
            if [[ $mode == uninstall ]]; then rm -- "$root/$file"
            else write_file "$file" < <(printf '%s' "$new_manifest")
            fi ;;
        *)
            if [[ $mode == uninstall ]]; then rm -- "$root/$file"
            else write_file "$file" < "$package/$file"
            fi ;;
    esac
done
if [[ $mode == uninstall ]]; then
    dirs=("$skill/agents" "$skill/references" "$skill/scripts" "$skill")
    if (( count >= 9 )); then dirs+=("$balance/agents" "$balance/scripts" "$balance"); fi
    if (( count >= 13 )); then dirs+=("$planner/agents" "$planner/scripts" "$planner"); fi
    for dir in "${dirs[@]}"; do
        rmdir -- "$root/$dir" 2>/dev/null || true
    done
fi
printf 'Done. Backups: %s\n' "$backup"
