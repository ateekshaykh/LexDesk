"""
account_emails.py — emails about a lawyer's own account
────────────────────────────────────────────────────────
Email verification link, password reset link, and the "your password was
changed" notice. They go out
through the same Brevo sender as the hearing reminders and use the same look
as them (navy header, gold rule, paper background, no emoji or remote images).

Everything inserted into the HTML is escaped. The link is built by the app from
a random token; nothing a visitor types ends up in these emails except the
account holder's own name.
"""

from html import escape as _esc

from database import load_config
from reminder import send_email, _text

# Same palette as the reminder email (reminder.build_email)
_NAVY, _INK, _MUTED, _FAINT = "#12315e", "#14213d", "#5c6473", "#97a0ae"
_GOLD, _GOLD_LINE = "#a9782f", "#d8c48f"
_PAPER, _RULE = "#f8f6f0", "#e4dfd0"
_SERIF = "Lora,Georgia,'Times New Roman',serif"
_SANS = ("'Public Sans',-apple-system,BlinkMacSystemFont,'Segoe UI',"
         "Roboto,Helvetica,Arial,sans-serif")


def _wrap(subject, heading, body_html, footer_html):
    """The shared page: header bar, a heading and body, then a quiet footer."""
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="UTF-8"/>
  <meta name="viewport" content="width=device-width,initial-scale=1.0"/>
  <meta name="color-scheme" content="light"/>
  <meta name="supported-color-schemes" content="light"/>
  <title>{_esc(subject)}</title>
</head>
<body style="margin:0;padding:0;background:{_PAPER};font-family:{_SANS};">
  <table role="presentation" width="100%" cellpadding="0" cellspacing="0"
         style="background:{_PAPER};padding:32px 16px;">
    <tr><td align="center">
      <table role="presentation" width="100%" cellpadding="0" cellspacing="0"
             style="max-width:560px;background:#ffffff;border:1px solid {_RULE};
                    border-radius:14px;overflow:hidden;">
        <tr>
          <td style="background:{_NAVY};border-bottom:3px solid {_GOLD};
                     padding:26px 32px;text-align:center;">
            <div style="font-family:{_SERIF};font-size:26px;font-weight:600;
                        color:#ffffff;letter-spacing:-.01em;">
              Lex<span style="color:{_GOLD_LINE};">Desk</span>
            </div>
            <div style="font-family:{_SANS};font-size:11px;font-weight:600;
                        letter-spacing:.14em;text-transform:uppercase;
                        color:{_GOLD_LINE};margin-top:6px;">
              Your account
            </div>
          </td>
        </tr>
        <tr>
          <td style="padding:30px 32px 28px 32px;">
            <p style="font-family:{_SERIF};font-size:20px;font-weight:600;
                      color:{_INK};margin:0 0 12px 0;">{heading}</p>
            {body_html}
          </td>
        </tr>
        <tr>
          <td style="background:{_PAPER};padding:20px 32px;border-top:1px solid {_RULE};
                     text-align:center;">
            <p style="font-family:{_SANS};font-size:12px;color:{_FAINT};margin:0;
                      line-height:1.7;">{footer_html}</p>
          </td>
        </tr>
      </table>
    </td></tr>
  </table>
</body>
</html>"""


def _p(text_html, bottom=18):
    return (f'<p style="font-family:{_SANS};font-size:14px;color:{_MUTED};'
            f'margin:0 0 {bottom}px 0;line-height:1.7;">{text_html}</p>')


def build_password_reset_email(name, link, valid_minutes):
    """Returns (subject, html_body, plain_body) for the reset-link email."""
    name = _text(name, 100) or "there"
    subject = "Reset your LexDesk password"

    plain = (
        f"Hello {name},\n\n"
        "We received a request to reset the password for your LexDesk account.\n"
        "Open this link to choose a new password:\n\n"
        f"{link}\n\n"
        f"The link works once and expires in {valid_minutes} minutes.\n\n"
        "If you didn't ask for this, you can ignore this email. Your password "
        "will not change.\n\n"
        "(Sent by LexDesk. Replies to this message are not read.)"
    )

    button = (
        f'<table role="presentation" cellpadding="0" cellspacing="0" style="margin:6px 0 22px 0;">'
        f'<tr><td style="background:{_NAVY};border-radius:8px;">'
        f'<a href="{_esc(link)}" style="display:inline-block;padding:13px 26px;'
        f"font-family:{_SANS};font-size:15px;font-weight:600;color:#ffffff;"
        f'text-decoration:none;">Choose a new password</a></td></tr></table>'
    )
    body = (
        _p(f"Hello {_esc(name)},")
        + _p("We received a request to reset the password for your LexDesk account. "
             "Use the button below to choose a new one.", bottom=8)
        + button
        + _p(f"The link works once and expires in <strong style=\"color:{_INK};\">"
             f"{int(valid_minutes)} minutes</strong>.", bottom=18)
        + _p("If the button doesn't work, copy this address into your browser:", bottom=6)
        + f'<p style="font-family:{_SANS};font-size:12px;color:{_MUTED};margin:0 0 22px 0;'
          f'word-break:break-all;line-height:1.6;">{_esc(link)}</p>'
        + _p("If you didn't ask for this, you can ignore this email. Your password "
             "will not change.", bottom=0)
    )
    footer = "This email was sent automatically by LexDesk.<br>Replies to this email are not read."
    return subject, _wrap(subject, "Reset your password", body, footer), plain


def build_verification_email(name, link, valid_hours):
    """Returns (subject, html_body, plain_body) for the 'confirm your email' email."""
    name = _text(name, 100) or "there"
    subject = "Verify your email for LexDesk"

    plain = (
        f"Hello {name},\n\n"
        "Welcome to LexDesk. Please confirm that this is your email address by "
        "opening this link:\n\n"
        f"{link}\n\n"
        f"The link works once and expires in {valid_hours} hours. Until you confirm, "
        "hearing reminders to your clients stay switched off.\n\n"
        "If you didn't create a LexDesk account, you can ignore this email.\n\n"
        "(Sent by LexDesk. Replies to this message are not read.)"
    )
    button = (
        f'<table role="presentation" cellpadding="0" cellspacing="0" style="margin:6px 0 22px 0;">'
        f'<tr><td style="background:{_NAVY};border-radius:8px;">'
        f'<a href="{_esc(link)}" style="display:inline-block;padding:13px 26px;'
        f"font-family:{_SANS};font-size:15px;font-weight:600;color:#ffffff;"
        f'text-decoration:none;">Verify my email</a></td></tr></table>'
    )
    body = (
        _p(f"Hello {_esc(name)},")
        + _p("Welcome to LexDesk. Please confirm that this is your email address.", bottom=8)
        + button
        + _p(f"The link works once and expires in <strong style=\"color:{_INK};\">"
             f"{int(valid_hours)} hours</strong>. Until you confirm, hearing reminders "
             "to your clients stay switched off.", bottom=18)
        + _p("If the button doesn't work, copy this address into your browser:", bottom=6)
        + f'<p style="font-family:{_SANS};font-size:12px;color:{_MUTED};margin:0 0 22px 0;'
          f'word-break:break-all;line-height:1.6;">{_esc(link)}</p>'
        + _p("If you didn't create a LexDesk account, you can ignore this email.", bottom=0)
    )
    footer = "This email was sent automatically by LexDesk.<br>Replies to this email are not read."
    return subject, _wrap(subject, "Confirm your email", body, footer), plain


def build_whatsapp_digest_email(name, rows, page_url):
    """Returns (subject, html_body, plain_body): who is due a WhatsApp reminder.
    Names and hearing times only; the message and phone numbers stay in the app."""
    name = _text(name, 100) or "there"
    n = len(rows)
    subject = f"{n} WhatsApp reminder{'' if n == 1 else 's'} to send"

    def when(r):
        date = _text(r.get("hearing_date"), 20)
        return f"{date} at {_text(r.get('time_display'), 20)}" if r.get("time_display") else date

    plain_rows = "\n".join(
        f"- {_text(r.get('client_name'), 100)}: {_text(r.get('title'), 120)} ({when(r)})" for r in rows)
    plain = (
        f"Hello {name},\n\n"
        f"{n} client{'s' if n != 1 else ''} with a hearing coming up "
        f"{'are' if n != 1 else 'is'} due a WhatsApp reminder:\n\n{plain_rows}\n\n"
        + (f"Open the list and send them from your own WhatsApp:\n{page_url}\n\n"
           if page_url else "Sign in to LexDesk and open Reminders > WhatsApp to send them.\n\n")
        + "To stop these emails, switch them off on the WhatsApp reminders page.\n\n"
          "(Sent by LexDesk. Replies to this message are not read.)"
    )

    items = "".join(
        f'<tr><td style="padding:9px 0;border-top:1px solid {_RULE};font-family:{_SANS};'
        f'font-size:14px;color:{_INK};line-height:1.5;">'
        f'<strong>{_esc(_text(r.get("client_name"), 100))}</strong><br>'
        f'<span style="color:{_MUTED};font-size:13px;">{_esc(_text(r.get("title"), 120))} '
        f'&middot; {_esc(when(r))}</span></td></tr>'
        for r in rows
    )
    button = (
        f'<table role="presentation" cellpadding="0" cellspacing="0" style="margin:18px 0 22px 0;">'
        f'<tr><td style="background:{_NAVY};border-radius:8px;">'
        f'<a href="{_esc(page_url)}" style="display:inline-block;padding:13px 26px;'
        f"font-family:{_SANS};font-size:15px;font-weight:600;color:#ffffff;"
        f'text-decoration:none;">Open WhatsApp reminders</a></td></tr></table>'
    ) if page_url else _p("Sign in to LexDesk and open Reminders, then WhatsApp.", bottom=18)
    body = (
        _p(f"Hello {_esc(name)},")
        + _p(f"<strong style=\"color:{_INK};\">{n}</strong> client{'s' if n != 1 else ''} with a hearing "
             "coming up " + ("are" if n != 1 else "is") + " due a WhatsApp reminder. The message is "
             "ready in LexDesk: you open WhatsApp from there and press send.", bottom=8)
        + f'<table role="presentation" width="100%" cellpadding="0" cellspacing="0" '
          f'style="border-bottom:1px solid {_RULE};margin-top:12px;">{items}</table>'
        + button
        + _p("To stop these emails, switch them off on the WhatsApp reminders page.", bottom=0)
    )
    footer = "This email was sent automatically by LexDesk.<br>Replies to this email are not read."
    return subject, _wrap(subject, "WhatsApp reminders to send", body, footer), plain


def build_password_changed_email(name, forgot_link, when_text):
    """Returns (subject, html_body, plain_body) for the 'password was changed' notice."""
    name = _text(name, 100) or "there"
    when_text = _text(when_text, 60)
    subject = "Your LexDesk password was changed"

    plain = (
        f"Hello {name},\n\n"
        f"The password for your LexDesk account was changed on {when_text}. "
        "You were signed out of all devices.\n\n"
        "If this was you, there is nothing more to do.\n\n"
        "If it wasn't you, reset your password straight away:\n"
        f"{forgot_link}\n\n"
        "(Sent by LexDesk. Replies to this message are not read.)"
    )
    body = (
        _p(f"Hello {_esc(name)},")
        + _p(f"The password for your LexDesk account was changed on "
             f"<strong style=\"color:{_INK};\">{_esc(when_text)}</strong>. "
             "You were signed out of all devices.")
        + _p("If this was you, there is nothing more to do.")
        + _p("If it <strong>wasn't</strong> you, reset your password straight away "
             f'using <a href="{_esc(forgot_link)}" style="color:{_NAVY};font-weight:600;">'
             "this link</a>.", bottom=0)
    )
    footer = "This email was sent automatically by LexDesk.<br>Replies to this email are not read."
    return subject, _wrap(subject, "Password changed", body, footer), plain


def build_email_change_confirm_email(name, new_email, link, valid_hours):
    """(subject, html, plain) sent to the NEW address: confirm you own it."""
    name = _text(name, 100) or "there"
    new_email = _text(new_email, 254)
    subject = "Confirm your new email for LexDesk"
    plain = (
        f"Hello {name},\n\n"
        f"You asked to use {new_email} as the email address for your LexDesk account. "
        "Open this link to confirm it:\n\n"
        f"{link}\n\n"
        f"The link works once and expires in {valid_hours} hours. Until you open it, "
        "your account keeps its current email address. After you confirm, you sign in "
        "with the new address and your other devices are signed out.\n\n"
        "If you didn't ask for this, ignore this email and nothing will change.\n\n"
        "(Sent by LexDesk. Replies to this message are not read.)"
    )
    button = (
        f'<table role="presentation" cellpadding="0" cellspacing="0" style="margin:6px 0 22px 0;">'
        f'<tr><td style="background:{_NAVY};border-radius:8px;">'
        f'<a href="{_esc(link)}" style="display:inline-block;padding:13px 26px;'
        f"font-family:{_SANS};font-size:15px;font-weight:600;color:#ffffff;"
        f'text-decoration:none;">Confirm new email</a></td></tr></table>'
    )
    body = (
        _p(f"Hello {_esc(name)},")
        + _p(f"You asked to use <strong style=\"color:{_INK};\">{_esc(new_email)}</strong> "
             "as the email address for your LexDesk account.", bottom=8)
        + button
        + _p(f"The link works once and expires in <strong style=\"color:{_INK};\">"
             f"{int(valid_hours)} hours</strong>. Until you open it, your account keeps its "
             "current address. After you confirm, you sign in with the new address and your "
             "other devices are signed out.", bottom=18)
        + _p("If the button doesn't work, copy this address into your browser:", bottom=6)
        + f'<p style="font-family:{_SANS};font-size:12px;color:{_MUTED};margin:0 0 22px 0;'
          f'word-break:break-all;line-height:1.6;">{_esc(link)}</p>'
        + _p("If you didn't ask for this, ignore this email and nothing will change.", bottom=0)
    )
    footer = "This email was sent automatically by LexDesk.<br>Replies to this email are not read."
    return subject, _wrap(subject, "Confirm your new email", body, footer), plain


def build_email_change_requested_notice(name, new_email, forgot_link):
    """(subject, html, plain) sent to the CURRENT address when a change is requested."""
    name = _text(name, 100) or "there"
    new_email = _text(new_email, 254)
    subject = "A change of email was requested for your LexDesk account"
    plain = (
        f"Hello {name},\n\n"
        f"Someone signed in to your LexDesk account and asked to change its email address to "
        f"{new_email}. Nothing has changed yet: it only happens if the link we sent to that "
        "address is opened.\n\n"
        "If this was you, there is nothing more to do here.\n\n"
        "If it wasn't you, your password may be known to someone else. Reset it now:\n"
        f"{forgot_link}\n\n"
        "(Sent by LexDesk. Replies to this message are not read.)"
    )
    body = (
        _p(f"Hello {_esc(name)},")
        + _p("Someone signed in to your LexDesk account and asked to change its email address to "
             f"<strong style=\"color:{_INK};\">{_esc(new_email)}</strong>. Nothing has changed "
             "yet: it only happens if the link we sent to that address is opened.")
        + _p("If this was you, there is nothing more to do here.")
        + _p("If it <strong>wasn't</strong> you, your password may be known to someone else. "
             f'<a href="{_esc(forgot_link)}" style="color:{_NAVY};font-weight:600;">'
             "Reset it now</a>.", bottom=0)
    )
    footer = "This email was sent automatically by LexDesk.<br>Replies to this email are not read."
    return subject, _wrap(subject, "Email change requested", body, footer), plain


def build_email_changed_notice(name, new_email, when_text, forgot_link):
    """(subject, html, plain) sent to the OLD address once the change has happened."""
    name = _text(name, 100) or "there"
    new_email = _text(new_email, 254)
    when_text = _text(when_text, 60)
    subject = "Your LexDesk email address was changed"
    plain = (
        f"Hello {name},\n\n"
        f"The email address for your LexDesk account was changed to {new_email} on {when_text}. "
        "You were signed out of your other devices, and you now sign in with the new address.\n\n"
        "If this was you, there is nothing more to do.\n\n"
        "If it wasn't you, contact the person who runs LexDesk right away.\n\n"
        "(Sent by LexDesk. Replies to this message are not read.)"
    )
    body = (
        _p(f"Hello {_esc(name)},")
        + _p("The email address for your LexDesk account was changed to "
             f"<strong style=\"color:{_INK};\">{_esc(new_email)}</strong> on "
             f"<strong style=\"color:{_INK};\">{_esc(when_text)}</strong>. You were signed out "
             "of your other devices, and you now sign in with the new address.")
        + _p("If this was you, there is nothing more to do.")
        + _p("If it <strong>wasn't</strong> you, contact the person who runs LexDesk right away.",
             bottom=0)
    )
    footer = "This email was sent automatically by LexDesk.<br>Replies to this email are not read."
    return subject, _wrap(subject, "Email address changed", body, footer), plain


def send_account_email(lawyer, subject, html_body, plain_body):
    """Send one of the emails above to the lawyer. Returns send_email's result
    ({"success": bool, ...}); never raises for a failed delivery."""
    cfg = load_config(lawyer["id"])        # carries the Brevo settings from the environment
    return send_email(lawyer["email"], lawyer["name"], subject, html_body, plain_body, cfg)
