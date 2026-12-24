#!/bin/bash
set -e
cd "$(dirname "$0")"
./scripts/dev.sh down
echo 'AegisOps 已停止，PostgreSQL 数据与复盘记录已保留。'
