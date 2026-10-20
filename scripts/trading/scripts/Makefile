.PHONY: lint test backup all help

lint:
	@if command -v ruff >/dev/null 2>&1; then \
		ruff check .; \
	else \
		echo "ruff 未安装，请执行: pip install ruff"; \
	fi

test:
	python3 system_health_check.py --quick

backup:
	tar czf "backup_$$(date +%Y%m%d_%H%M%S).tar.gz" *.py *.sh *.yaml *.toml Makefile 2>/dev/null || true

all: lint test

help:
	@echo "可用命令:"
	@echo "  make lint   - 运行 ruff 检查当前目录"
	@echo "  make test   - 运行 system_health_check.py --quick"
	@echo "  make backup - 创建带时间戳的备份包"
	@echo "  make all    - 顺序执行 lint 和 test"
	@echo "  make help   - 显示此帮助信息"
