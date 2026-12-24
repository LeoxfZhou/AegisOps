#!/bin/bash
cd "$(dirname "$0")" && ./scripts/dev.sh up --auto-open
status=$?
if ((status != 0)); then
  read -r -p '启动异常退出，按回车关闭窗口。' _
fi
exit "$status"
