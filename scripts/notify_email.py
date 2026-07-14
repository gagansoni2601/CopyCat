"""
scripts/notify_email.py

Sends the day's clone-signals as an email to everyone listed as "active" in
config/notify_recipients.yaml. That file is re-read on every run, so adding
or removing a recipient later is a pure config change -- no edits needed
here.

Credentials come from environment variables (never hardcode these, and
never commit them) -- when running via GitHub Actions, set these as repo
Secrets and pass them through in the workflow file:

    SMTP_HOST       e.g. smtp.gmail.com
    SMTP_PORT       e.g. 587
    SMTP_USERNAME   the sending account's login (often the full email address)
    SMTP_PASSWORD   an APP PASSWORD, not your normal account password
                    (Gmail/Outlook both require this for SMTP -- your normal
                    login password will be rejected once 2FA is on, which it
                    should be)
    SMTP_FROM_EMAIL the "From" address shown to recipients (usually same as
                    SMTP_USERNAME)

Behavior:
- If there are zero signals today, NO email is sent by default (avoids
  daily noise). Set env var NOTIFY_ON_EMPTY=true if you'd rather get a
  "nothing today" confirmation email instead.
- Confirmed (SAST, stake_confirmed=True, >=5%) and unconfirmed (bulk/block
  heads-up) signals are shown in clearly separate sections so you never
  mistake a "large trade happened" heads-up for a confirmed 5%+ position.
- Recipients marked active: false in the config are skipped, not deleted --
  useful for pausing someone temporarily.

Usage:
    python scripts/notify_email.py
    # reads data/signals_YYYY-MM-DD.csv for today's date, sends email

    from notify_email import send_signal_email
    send_signal_email(signals_df)  # callable directly from a pipeline script
"""

from __future__ import annotations

import datetime as dt
import os
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path

import pandas as pd
import yaml

DATA_DIR = Path(__file__).resolve().parent.parent / "data"
RECIPIENTS_CONFIG_PATH = Path(__file__).resolve().parent.parent / "config" / "notify_recipients.yaml"


def _load_active_recipients(group: str = "default") -> list[str]:
    """Read recipients fresh from YAML every call -- this is the whole
    point of keeping recipients in config rather than in code. Returns
    just the email addresses of anyone with active: true in the given
    group."""
    if not RECIPIENTS_CONFIG_PATH.exists():
        raise FileNotFoundError(
            f"Recipients config not found at {RECIPIENTS_CONFIG_PATH}. "
            f"Create it before running notify_email.py."
        )
    cfg = yaml.safe_load(RECIPIENTS_CONFIG_PATH.read_text())
    group_entries = cfg.get("recipients", {}).get(group, [])
    return [
        entry["email"]
        for entry in group_entries
        if entry.get("active", True) and entry.get("email")
    ]


def _get_smtp_config() -> dict:
    """Pulls SMTP credentials from environment variables. Raises clearly
    (rather than failing with a cryptic SMTP error) if anything required
    is missing -- this is meant to fail loudly in CI logs, not silently
    skip sending."""
    required = ["SMTP_HOST", "SMTP_PORT", "SMTP_USERNAME", "SMTP_PASSWORD", "SMTP_FROM_EMAIL"]
    missing = [key for key in required if not os.environ.get(key)]
    if missing:
        raise EnvironmentError(
            f"Missing required SMTP environment variable(s): {', '.join(missing)}. "
            f"Set these as GitHub Actions repo secrets (or locally via a .env "
            f"file / export) before running."
        )
    return {
        "host": os.environ["SMTP_HOST"],
        "port": int(os.environ["SMTP_PORT"]),
        "username": os.environ["SMTP_USERNAME"],
        "password": os.environ["SMTP_PASSWORD"],
        "from_email": os.environ["SMTP_FROM_EMAIL"],
    }


def _format_signal_row_html(row: pd.Series) -> str:
    action_word = {"buy": "increased", "sell": "reduced", "unknown": "changed"}.get(row["action"], "changed")
    stake_str = (
        f"{row['stake_before_pct']:.2f}% &rarr; {row['stake_after_pct']:.2f}%"
        if pd.notna(row.get("stake_after_pct"))
        else "resulting stake not yet disclosed"
    )
    return f"""
    <tr>
        <td>{row['disclosure_date']}</td>
        <td><b>{row['investor_display_name']}</b></td>
        <td>{row['company_name']} ({row['symbol']})</td>
        <td>{row['market_cap_category'].title()}-cap</td>
        <td>{action_word}</td>
        <td>{stake_str}</td>
        <td>{row['exchange']}</td>
    </tr>
    """


def _build_email_html(signals_df: pd.DataFrame, report_date: str) -> str:
    confirmed = signals_df[signals_df["stake_confirmed"] == True]  # noqa: E712
    unconfirmed = signals_df[signals_df["stake_confirmed"] == False]  # noqa: E712

    def _section(title: str, df: pd.DataFrame, note: str) -> str:
        if df.empty:
            return ""
        rows_html = "\n".join(_format_signal_row_html(row) for _, row in df.iterrows())
        return f"""
        <h3>{title}</h3>
        <p style="color:#555; font-size:0.9em;">{note}</p>
        <table border="1" cellpadding="6" cellspacing="0" style="border-collapse:collapse; font-size:0.9em;">
            <tr style="background:#eee;">
                <th>Date</th><th>Investor</th><th>Company</th><th>Cap</th>
                <th>Action</th><th>Stake</th><th>Exchange</th>
            </tr>
            {rows_html}
        </table>
        """

    confirmed_section = _section(
        "Confirmed \u2265 5% positions (SAST filings)",
        confirmed,
        "These are legally-disclosed stake crossings/changes -- the resulting stake % is confirmed by the filing itself.",
    )
    unconfirmed_section = _section(
        "Heads-up: large single trades (bulk/block deals, stake NOT yet confirmed)",
        unconfirmed,
        "A large one-off trade was reported today, but the resulting total stake % isn't disclosed at this stage "
        "-- treat this as an early signal only. It may or may not push the investor's total stake past 5%; "
        "the SAST filing (if triggered) will confirm within ~2 working days.",
    )

    if not confirmed_section and not unconfirmed_section:
        body = "<p>No clone-strategy signals matched your rules today.</p>"
    else:
        body = confirmed_section + unconfirmed_section

    return f"""
    <html><body style="font-family: Arial, sans-serif;">
        <h2>NSE Clone-Strategy Signals -- {report_date}</h2>
        {body}
        <hr>
        <p style="color:#888; font-size:0.8em;">
            Rules applied: investor is one of your 10 tracked marquee investors,
            resulting stake &ge; 5%, target company classified small/mid-cap
            per AMFI, investor's own promoter/founder entities excluded.
            This is not investment advice -- verify every signal before acting.
        </p>
    </body></html>
    """


def send_signal_email(signals_df: pd.DataFrame, report_date: str | None = None, group: str = "default") -> None:
    report_date = report_date or dt.date.today().isoformat()

    if signals_df.empty and os.environ.get("NOTIFY_ON_EMPTY", "false").lower() != "true":
        print("[notify_email] No signals today and NOTIFY_ON_EMPTY is not set -- skipping send.")
        return

    recipients = _load_active_recipients(group=group)
    if not recipients:
        print(f"[notify_email] No active recipients in group '{group}' -- nothing to send.")
        return

    smtp_cfg = _get_smtp_config()
    html_body = _build_email_html(signals_df, report_date)

    msg = MIMEMultipart("alternative")
    msg["Subject"] = f"NSE Clone-Strategy Signals -- {report_date} ({len(signals_df)} match{'es' if len(signals_df) != 1 else ''})"
    msg["From"] = smtp_cfg["from_email"]
    msg["To"] = ", ".join(recipients)
    msg.attach(MIMEText(html_body, "html"))

    with smtplib.SMTP(smtp_cfg["host"], smtp_cfg["port"]) as server:
        server.starttls()
        server.login(smtp_cfg["username"], smtp_cfg["password"])
        server.sendmail(smtp_cfg["from_email"], recipients, msg.as_string())

    print(f"[notify_email] Sent to {len(recipients)} recipient(s): {recipients}")


if __name__ == "__main__":
    today_str = dt.date.today().isoformat()
    signals_path = DATA_DIR / f"signals_{today_str}.csv"

    if not signals_path.exists():
        print(f"[notify_email] {signals_path} not found -- run build_signals.py first.")
        signals_df = pd.DataFrame()
    else:
        signals_df = pd.read_csv(signals_path)

    send_signal_email(signals_df)