# backend/app/services/mail_service.py
from fastapi_mail import FastMail, MessageSchema, ConnectionConfig, MessageType
from config.settings import (
    SMTP_HOST, SMTP_PORT, SMTP_USER, SMTP_PASSWORD,
    SMTP_FROM, SMTP_FROM_NAME, FRONTEND_URL, MAIL_ENABLED,
)

# SMTP 未配置时用占位值构造配置（发送时 _send 会提前短路，不会真的发信），
# 避免 pydantic EmailStr 校验在 import 阶段失败导致服务无法启动
conf = ConnectionConfig(
    MAIL_USERNAME=SMTP_USER or "noreply@example.com",
    MAIL_PASSWORD=SMTP_PASSWORD or "unused",
    MAIL_FROM=SMTP_FROM or "noreply@example.com",
    MAIL_FROM_NAME=SMTP_FROM_NAME,
    MAIL_PORT=SMTP_PORT,
    MAIL_SERVER=SMTP_HOST or "localhost",
    MAIL_STARTTLS=False,
    MAIL_SSL_TLS=True,
    USE_CREDENTIALS=True,
    VALIDATE_CERTS=True,
)


class MailService:

    @staticmethod
    async def _send(to: str, subject: str, html: str):
        if not MAIL_ENABLED:
            print(f"[mail] SMTP 未配置，跳过发送: {subject} -> {to}")
            return
        msg = MessageSchema(
            subject=subject,
            recipients=[to],
            body=html,
            subtype=MessageType.html,
        )
        await FastMail(conf).send_message(msg)

    @staticmethod
    async def send_reset_email(to: str, token: str):   # ★ async
        link = f"{FRONTEND_URL}/reset-password?token={token}"
        html = f"""
        <div style="font-family: Arial, sans-serif; max-width: 520px;">
          <h2>重置密码</h2>
          <p>你正在请求重置密码，点击下方链接（30 分钟内有效）：</p>
          <p><a href="{link}" style="background:#2bbdf6;color:#fff;padding:10px 20px;border-radius:6px;text-decoration:none;">重置密码</a></p>
          <p style="color:#888;font-size:12px;">如果这不是你的操作，请忽略此邮件。</p>
        </div>
        """
        await MailService._send(to, "重置密码 - FreqHedge", html)

    @staticmethod
    async def send_verify_email(to: str, token: str):   # ★ async
        link = f"{FRONTEND_URL}/verify-email?token={token}"
        html = f"""
        <div style="font-family: Arial, sans-serif;">
          <h2>欢迎注册 FreqHedge</h2>
          <p>点击验证邮箱：<a href="{link}">立即验证</a></p>
        </div>
        """
        await MailService._send(to, "验证邮箱 - FreqHedge", html)