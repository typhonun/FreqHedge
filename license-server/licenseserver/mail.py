# license-server/licenseserver/mail.py
"""发送 license key 邮件；未配置 SMTP 时仅打印日志。"""
import smtplib
from email.message import EmailMessage

from . import config


def send_license_email(to_email: str, license_key: str, plan: str, period_end: str | None) -> bool:
    if not to_email:
        return False
    subject = "FreqHedge 订阅 License Key"
    lines = [
        "感谢订阅 FreqHedge！",
        "",
        f"套餐：{plan}",
    ]
    if period_end:
        lines.append(f"当前周期到期：{period_end}")
    lines += [
        "",
        f"License Key：{license_key}",
        "",
        "使用方法：登录你的 FreqHedge 实例 → 设置 → 订阅，粘贴 License Key 并点击激活。",
        "每个 License 默认绑定 1 个实例；更换机器请联系支持重置激活。",
    ]
    body = "\n".join(lines)

    if not config.MAIL_ENABLED:
        print(f"[license-server] SMTP 未配置，未发送邮件。email={to_email} license={license_key}")
        return False

    msg = EmailMessage()
    msg["Subject"] = subject
    msg["From"] = f"{config.SMTP_FROM_NAME} <{config.SMTP_FROM}>"
    msg["To"] = to_email
    msg.set_content(body)
    try:
        if config.SMTP_SSL:
            with smtplib.SMTP_SSL(config.SMTP_HOST, config.SMTP_PORT, timeout=15) as server:
                server.login(config.SMTP_USER, config.SMTP_PASSWORD)
                server.send_message(msg)
        else:
            with smtplib.SMTP(config.SMTP_HOST, config.SMTP_PORT, timeout=15) as server:
                server.starttls()
                server.login(config.SMTP_USER, config.SMTP_PASSWORD)
                server.send_message(msg)
        return True
    except Exception as exc:
        print(f"[license-server] 发送邮件失败: {exc}")
        return False
