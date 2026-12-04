import argparse
import getpass
import json
import time

from .bootstrap import bootstrap_admin
from .config import Settings
from .db import connect, database_status, migrate


def main():
    parser = argparse.ArgumentParser(description="知识库平台维护命令")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("migrate", help="事务内执行尚未应用的 SQL 迁移")
    bootstrap = commands.add_parser("bootstrap-admin", help="幂等创建初始管理员；密码交互输入，不进命令历史")
    bootstrap.add_argument("--username", required=True)
    bootstrap.add_argument("--display-name", default="平台管理员")
    commands.add_parser("check-db", help="打印 PostgreSQL、迁移及检索扩展状态，不显示连接凭据")
    worker = commands.add_parser("worker", help="运行持久化知识导入 worker")
    worker.add_argument("--once", action="store_true", help="最多处理一件任务后退出")
    mining = commands.add_parser("mining-worker", help="运行持久化 FAQ 挖掘调度及 worker")
    mining.add_argument("--once", action="store_true", help="调度到期配置并最多处理一件任务")
    analytics = commands.add_parser('analytics-worker', help='异步投影运营事件；失败保留队列，--replay 幂等补偿全部历史')
    analytics.add_argument('--once', action='store_true')
    analytics.add_argument('--replay', action='store_true')
    args = parser.parse_args()
    settings = Settings()
    if args.command == "migrate":
        print(json.dumps({"applied": migrate(settings)}, ensure_ascii=False))
    elif args.command == 'analytics-worker':
        from .analytics.worker import AnalyticsWorker
        migrate(settings)
        projector = AnalyticsWorker(settings)
        if args.replay:
            projector.replay()
        while True:
            try:
                worked = projector.run_once()
            except Exception:
                if args.once:
                    raise
                worked = 0  # Queue survives; freshness exposes failure until the next successful batch.
            if args.once:
                break
            if not worked:
                time.sleep(settings.analytics_poll_seconds)
    elif args.command == "mining-worker":
        from .faq_mining.worker import MiningWorker
        migrate(settings)
        miner = MiningWorker(settings)
        while True:
            miner.schedule_due()
            worked = miner.run_once()
            if args.once:
                break
            if not worked:
                time.sleep(2)
    elif args.command == "worker":
        from .knowledge.worker import ImportWorker
        migrate(settings)
        importer = ImportWorker(settings)
        if args.once:
            importer.run_once()
        else:
            while True:
                if not importer.run_once():
                    time.sleep(2)
    elif args.command == "bootstrap-admin":
        password = getpass.getpass("初始密码（至少12字符）: ")
        if password != getpass.getpass("再次输入密码: "):
            parser.error("两次密码不同")
        try:
            created = bootstrap_admin(settings, args.username, password, args.display_name)
        except ValueError as exc:
            parser.error(str(exc))
        print("已创建初始管理员" if created else "账号已存在，未修改密码或能力")
    else:
        with connect(settings) as connection:
            status = database_status(connection)
        print(json.dumps(status, ensure_ascii=False, indent=2))
        if any(not extension["installed_version"] for extension in status["extensions"].values()):
            parser.exit(1, "检索扩展尚未全部安装；认证可运行，检索验收未就绪。\n")


if __name__ == "__main__":
    main()
