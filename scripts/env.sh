#!/bin/bash

# Set up the TbusOS environment.
#
# Copyright (C) 2022.07.31 by liaowenxiong <571550728@qq.com>
#
# SPDX-License-Identifier: GPL-2.0

_tbusos_setup_env() {
    local root board=

    while (( $# )); do
        case "$1" in
            --board=*)
                board=${1#*=}
                if [[ -z $board ]]; then
                    printf '%s\n' 'env.sh: --board requires a name' >&2
                    return 2
                fi
                shift
                ;;
            --board|-b)
                if [[ -z ${2-} || $2 == -* ]]; then
                    printf '%s\n' 'env.sh: --board requires a name' >&2
                    return 2
                fi
                board=$2
                shift 2
                ;;
            -h|--help)
                printf '%s\n' 'Usage: source scripts/env.sh [--board=<name> | --board <name> | -b <name>]'
                return 0
                ;;
            *)
                printf 'env.sh: unknown option %s\n' "$1" >&2
                return 2
                ;;
        esac
    done

    root=$(CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd -P) || return 2
    board=${board:-${TBUSOS_BOARD-}}
    if [[ -z $board && -f $root/.tbusos-board ]]; then
        read -r board < "$root/.tbusos-board" || :
    fi

    export TBUSOS_ROOT="$root"
    export TBUSOS_BOARD="${board:-demo-armv7}"
    case ":${PYTHONPATH-}:" in
        *":$TBUSOS_ROOT:"*) ;;
        *) export PYTHONPATH="$TBUSOS_ROOT${PYTHONPATH:+:$PYTHONPATH}" ;;
    esac
    export PYTHONPATH

    tbusos() {
        python3 -m tbusos "$@"
    }
}

if _tbusos_setup_env "$@"; then
    unset -f _tbusos_setup_env
else
    unset -f _tbusos_setup_env
    return 2 2>/dev/null || exit 2
fi
