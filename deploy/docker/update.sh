#!/usr/bin/env bash
# Bring the server up to date with main before a run, or leave it alone.
#
# Called by carodi.service. A new version is built and checked before it is
# used; if either step fails, the previous version is put back and you get a
# Telegram message. Always exits 0: a bad push must not cost you a digest.
set -uo pipefail

main() {
    cd "$(dirname "${BASH_SOURCE[0]}")/../.." || return 0
    local bad_file=.git/carodi-bad-version
    local old new reason=""
    old=$(git rev-parse HEAD) || return 0

    if ! timeout 60 git fetch --quiet origin main; then
        echo "update: could not reach GitHub, staying on ${old:0:7}"
        return 0
    fi
    new=$(git rev-parse FETCH_HEAD)

    if [ "$new" = "$old" ]; then
        # Nothing new, but the image may be missing. Cached, so about a second.
        docker compose build --quiet
        return 0
    fi
    if [ "$new" = "$(cat "$bad_file" 2>/dev/null)" ]; then
        echo "update: ${new:0:7} already failed, staying on ${old:0:7}"
        return 0
    fi

    docker tag carodi:local carodi:previous 2>/dev/null

    # Fast-forward only, so edits or commits made on the server are never lost.
    if ! git merge --ff-only --quiet "$new"; then
        reason="it conflicts with changes made on the server"
    elif ! timeout 900 docker compose build --quiet; then
        reason="it does not build"
    elif ! timeout 120 docker compose run --rm -T carodi validate; then
        reason="its config does not load"
    fi

    if [ -z "$reason" ]; then
        echo "update: ${old:0:7} -> ${new:0:7}"
        systemctl --user try-restart --no-block carodi-bot.service
        return 0
    fi

    echo "update: rejected ${new:0:7}: $reason"
    echo "$new" > "$bad_file"
    # --keep, not --hard: it refuses rather than discard local edits.
    git reset --keep --quiet "$old"
    docker tag carodi:previous carodi:local 2>/dev/null
    docker compose run --rm -T carodi notify \
        "⚠️ The latest push (${new:0:7}) was not applied: $reason. Still running ${old:0:7}."
    return 0
}

main "$@"
exit 0
