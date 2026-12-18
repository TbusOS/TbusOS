#!/bin/bash

# Assemble the TbusOS root filesystem.
#
# Copyright (C) 2022.07.31 by liaowenxiong <571550728@qq.com>
#
# SPDX-License-Identifier: GPL-2.0

CDPATH= cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." || exit 1
exec python3 -m tbusos build --rootfs "$@"
