from datetime import datetime

from apscheduler.schedulers.background import BackgroundScheduler
from apscheduler.triggers.interval import IntervalTrigger

from config import settings
from app.services.position_service import PositionService


scheduler = BackgroundScheduler()


def record_history_job():

    try:

        PositionService.record_metrics()

    except Exception as e:

        print(
            "history scheduler error:",
            e
        )


def license_heartbeat_job():
    """订阅授权心跳：启动时跑一次，此后每 LICENSE_HEARTBEAT_SECONDS 秒续签。"""
    try:
        from app.services.license_service import LicenseService
        LicenseService.heartbeat()
    except Exception as e:
        print("license heartbeat error:", e)


def start_scheduler():

    # 启动时立即记录一次
    record_history_job()

    scheduler.add_job(
        record_history_job,
        trigger='interval',
        seconds=5,
        id='record_history_job',
        max_instances=1,  # 确保同一时间只有一个任务
        coalesce=True,  # ★ 如果因为卡顿错过多次，只补跑一次，不堆积
        misfire_grace_time=15,  # ★ 允许最大延迟秒数（15秒内没跑的任务照样执行）
        replace_existing=True
    )

    scheduler.add_job(
        license_heartbeat_job,
        trigger='interval',
        seconds=max(300, int(settings.LICENSE_HEARTBEAT_SECONDS or 21600)),
        id='license_heartbeat_job',
        next_run_time=datetime.now(),  # 启动后立即跑一次（已激活时才真正请求）
        max_instances=1,
        coalesce=True,
        misfire_grace_time=60,
        replace_existing=True,
    )

    scheduler.start()

    print(
        "History scheduler started."
    )


def stop_scheduler():

    scheduler.shutdown()

    print(
        "History scheduler stopped."
    )