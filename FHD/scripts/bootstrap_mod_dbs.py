#!/usr/bin/env python3
"""Retired per-Mod database command. Existing data and configuration are preserved."""

import sys


def main(argv: list[str] | None = None) -> int:
    print(
        "此 Mod 分库命令已退役。同一企业的 Mod 共用企业业务库。"
        "未连接、创建、删除或迁移任何数据库，现有文件与配置保持不变。"
        "请先备份旧库并人工核对，再由数据库管理员按已审核方案受控迁移；"
        "完成独立数据核对后才可归档旧库、停用旧分库配置并选择企业库。",
        file=sys.stderr,
    )
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
