#!/usr/bin/env bash
# The Claude Code CLI, started with nothing of Echo's environment
# (app/llm/claude_sub.py, "Isolation of the CLI").
#
# claude_agent_sdk starts its CLI with the whole parent environment
# merged in: the database URL, the bot token, every API key. This
# wrapper is the `cli_path` it starts instead. It execs the bundled CLI
# under `env -i`, passing on only a plain PATH, the per-call temp
# directory as HOME and config dir, the subscription token, and the
# variables the SDK's own protocol and Echo's call options need.
#
# ECHO_CLAUDE_BIN (the bundled CLI) and ECHO_CLAUDE_HOME (the call's
# temp directory) come from the call's options. Without them it refuses
# to start (exit 127): the SDK's own version probe, which runs it with
# the plain parent environment, fails here, and is ignored by the SDK.
set -euo pipefail

bin="${ECHO_CLAUDE_BIN:-}"
home="${ECHO_CLAUDE_HOME:-}"
if [[ -z "$bin" || -z "$home" ]]; then
    exit 127
fi

keep=()
for name in \
    CLAUDE_CODE_OAUTH_TOKEN \
    CLAUDE_CODE_ENTRYPOINT \
    CLAUDE_AGENT_SDK_VERSION \
    CLAUDE_CODE_SDK_READS_SESSION_STATE \
    CLAUDE_CODE_DISABLE_AUTO_MEMORY \
    CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC \
    CLAUDE_CODE_MAX_OUTPUT_TOKENS; do
    if [[ -n "${!name:-}" ]]; then
        keep+=("$name=${!name}")
    fi
done

exec env -i \
    PATH=/usr/local/bin:/usr/bin:/bin \
    HOME="$home" \
    CLAUDE_CONFIG_DIR="$home" \
    TMPDIR="$home" \
    LANG=C.UTF-8 \
    ${keep[@]+"${keep[@]}"} \
    "$bin" "$@"
