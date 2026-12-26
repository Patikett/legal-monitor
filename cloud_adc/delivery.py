import logging, os, smtplib
from email.message import EmailMessage
from pathlib import Path

logger = logging.getLogger(__name__)

def send_email_notification(subject: str, md_content: str, md_path: Path, dry_run: bool = False) -> None:
    if dry_run:
        logger.info("[DRY-RUN] ADC e-mail szimulalva | Targy: %s | Fajl: %s (%d karakter)", subject, md_path.name, len(md_content))
        return
    host, user, pwd, to = os.getenv("SMTP_HOST"), os.getenv("SMTP_USER"), os.getenv("SMTP_PASS"), os.getenv("NOTIFY_EMAIL")
    if not all([host, user, pwd, to]):
        logger.warning("Hianyzo SMTP vagy NOTIFY_EMAIL beallitasok -> e-mail kihagyva.")
        return
    msg = EmailMessage()
    msg["Subject"], msg["From"], msg["To"] = subject, user, to
    msg.set_content(md_content)
    msg.add_attachment(md_path.read_bytes(), maintype="text", subtype="markdown", filename=md_path.name)
    with smtplib.SMTP(host, int(os.getenv("SMTP_PORT", "587")), timeout=30) as s:
        s.starttls()
        s.login(user, pwd)
        s.send_message(msg)
    logger.info("ADC teljes riport elkuldve e-mailben: %s", to)
