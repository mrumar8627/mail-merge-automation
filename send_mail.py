#!/usr/bin/env python3
"""
Mail Merge script for Gmail (local PC)
Features:
- Reads contacts.csv
- Renders template.html using Jinja2
- Sends via SMTP (Gmail app password)
- Supports attachments, dry-run, preview, logging, resume
"""

import os, sys, time, random, argparse, logging, re
from pathlib import Path
import pandas as pd
from jinja2 import Template
import smtplib
from email.message import EmailMessage
from email.utils import formataddr
from mimetypes import guess_type
from dotenv import load_dotenv

# Load .env
load_dotenv()

SMTP_SERVER = os.getenv("SMTP_SERVER", "smtp.gmail.com")
SMTP_PORT = int(os.getenv("SMTP_PORT", 465))
SMTP_USER = os.getenv("SMTP_USER")
SMTP_PASS = os.getenv("SMTP_PASS")
SENDER_NAME = os.getenv("SENDER_NAME", SMTP_USER or "Sender")
MIN_DELAY = float(os.getenv("MIN_DELAY", 1.5))
MAX_DELAY = float(os.getenv("MAX_DELAY", 4.0))

# Logging
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

def strip_tags(html: str) -> str:
    """Simple HTML -> plain text fallback."""
    text = re.sub(r'<style.*?>.*?</style>', '', html, flags=re.S)
    text = re.sub(r'<[^>]+>', '', html)
    return re.sub(r'\n\s+\n', '\n\n', text).strip()

def load_template(path: str) -> str:
    p = Path(path)
    if not p.exists():
        logging.error("Template not found: %s", path)
        sys.exit(1)
    return p.read_text(encoding="utf-8")

def attach_file(msg: EmailMessage, filepath: str):
    p = Path(filepath)
    if not p.exists():
        logging.warning("Attachment not found: %s", filepath)
        return
    ctype, encoding = guess_type(str(p))
    if ctype is None:
        maintype, subtype = ("application", "octet-stream")
    else:
        maintype, subtype = ctype.split("/", 1)
    data = p.read_bytes()
    msg.add_attachment(data, maintype=maintype, subtype=subtype, filename=p.name)

def open_smtp():
    if not SMTP_USER or not SMTP_PASS:
        logging.error("SMTP_USER or SMTP_PASS not set. Fill them in .env")
        sys.exit(1)
    if SMTP_PORT == 465:
        server = smtplib.SMTP_SSL(SMTP_SERVER, SMTP_PORT, timeout=30)
    else:
        server = smtplib.SMTP(SMTP_SERVER, SMTP_PORT, timeout=30)
        server.ehlo()
        server.starttls()
    server.login(SMTP_USER, SMTP_PASS)
    logging.info("Connected to SMTP %s", SMTP_SERVER)
    return server

def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--contacts", default="contacts.csv", help="CSV file with contacts")
    parser.add_argument("--template", default="template.html", help="HTML template file")
    parser.add_argument("--subject", default=None, help="Default subject (Jinja allowed). Row Subject overrides.")
    parser.add_argument("--dry-run", action="store_true", help="Render only; do not send")
    parser.add_argument("--preview", type=int, default=0, help="In dry-run, preview first N rendered mails")
    parser.add_argument("--start-index", type=int, default=0, help="Start sending from this row index (0-based)")
    parser.add_argument("--limit", type=int, default=0, help="Limit number of messages to send (0 => all)")
    parser.add_argument("--write-back", action="store_true", help="Mark 'SENT' in contacts.csv for completed sends")
    args = parser.parse_args()

    contacts_path = Path(args.contacts)
    if not contacts_path.exists():
        logging.error("Contacts file not found: %s", contacts_path)
        sys.exit(1)

    df = pd.read_csv(contacts_path, dtype=str).fillna('')
    if 'Email' not in df.columns:
        logging.error("contacts.csv must have an 'Email' column.")
        sys.exit(1)

    template_text = load_template(args.template)
    template = Template(template_text)

    log_path = contacts_path.parent / (contacts_path.stem + "_send_log.csv")
    if not log_path.exists():
        pd.DataFrame(columns=["index","Email","status","error","timestamp"]).to_csv(log_path, index=False)

    smtp = None
    if not args.dry_run:
        smtp = open_smtp()

    total = len(df)
    sent_count = 0
    for i, row in df.iterrows():
        if i < args.start_index:
            continue
        if args.limit and sent_count >= args.limit:
            break
        if str(row.get("Sent","")).strip().upper() == "SENT":
            logging.info("Skipping row %d (already SENT)", i)
            continue

        recipient = str(row.get("Email","")).strip()
        if not recipient:
            logging.warning("Row %d has empty Email. Skipping.", i)
            continue

        context = dict(row)
        context["sender_name"] = SENDER_NAME

        subj_template = row.get("Subject") or args.subject or "Hello"
        subj = Template(subj_template).render(**context)

        html = template.render(**context)
        plain = strip_tags(html)

        msg = EmailMessage()
        msg["From"] = formataddr((SENDER_NAME, SMTP_USER))
        msg["To"] = recipient
        msg["Subject"] = subj
        msg.set_content(plain)
        msg.add_alternative(html, subtype="html")

        attachments = (row.get("Attachment") or "").strip()
        if attachments:
            for p in attachments.split(";"):
                p = p.strip()
                if p:
                    attach_file(msg, p)

        if args.dry_run:
            logging.info("DRY-RUN: index=%d to=%s subject=%s", i, recipient, subj)
            if args.preview > 0 and sent_count < args.preview:
                print("------ PREVIEW #%d ------" % (sent_count+1))
                print("To:", recipient)
                print("Subject:", subj)
                print("HTML snippet:\n", html[:600])
                print("------------------------\n")
            sent_count += 1
            continue

        # send
        try:
            smtp.send_message(msg)
            status = "SENT"
            error = ""
            logging.info("SENT to %s (row %d)", recipient, i)

            if args.write_back:
                safe_path = contacts_path.with_name("contacts_send_log.csv")  # ✅ fixed line
                df.to_csv(safe_path, index=False)
                print(f"[INFO] Updated contacts saved to {safe_path}")
        except Exception as e:
            status = "ERROR"
            error = str(e)
            logging.exception("Failed to send to %s (row %d): %s", recipient, i, e)

        entry = pd.DataFrame([{
            "index": i,
            "Email": recipient,
            "status": status,
            "error": error,
            "timestamp": pd.Timestamp.now()
        }])
        entry.to_csv(log_path, mode="a", header=False, index=False)

        delay = random.uniform(MIN_DELAY, MAX_DELAY)
        logging.debug("Sleeping %.2f seconds", delay)
        time.sleep(delay)

        sent_count += 1

    if smtp:
        smtp.quit()
    logging.info("Done. Total rows: %d processed: %d. Log: %s", total, sent_count, log_path)

if __name__ == "__main__":
    main()
