.PHONY: help up up-offline down reset test eval eval-live install-cmd

help:
	@echo 'make install-cmd 安装 aegisops 到 ~/.local/bin'
	@printf '%s\n' 'make up          启动本地全栈' 'make up-offline  隔离模型调用并启动' \
	  'make down        停止服务并保留数据' 'make reset       确认后清卷' \
	  'make test        四模块回归' 'make eval        离线评测' 'make eval-live   真实模型评测（可能计费）'

install-cmd:
	@mkdir -p "$(HOME)/.local/bin"
	@chmod +x "$(CURDIR)/scripts/dev.sh"
	@test ! -e "$(HOME)/.local/bin/aegisops" || test -L "$(HOME)/.local/bin/aegisops" || { echo '已存在同名文件或目录，取消安装' >&2; exit 1; }
	@ln -sfn "$(CURDIR)/scripts/dev.sh" "$(HOME)/.local/bin/aegisops"
	@echo '将 ~/.local/bin 加入 PATH 后，可在任意目录运行 aegisops up、aegisops down、aegisops eval-live'

up-offline:
	@./scripts/dev.sh up --offline

up down reset test eval eval-live:
	@./scripts/dev.sh $@
