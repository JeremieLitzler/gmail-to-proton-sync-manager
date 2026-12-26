"""Reading what an email says about itself."""
from email.header import decode_header, make_header

# A Proton address counts only as a recipient: forwarding puts it in the delivery headers of every email.
RECIPIENT_HEADERS = ("To", "Cc")
ADDRESS_HEADERS = RECIPIENT_HEADERS + ("Delivered-To", "X-Original-To", "X-Forwarded-To")
HEADER_FIELDS = "MESSAGE-ID FROM SUBJECT " + " ".join(h.upper() for h in ADDRESS_HEADERS)


def normalise(address):
    """Gmail ignores dots and +tags, so compare addresses without them."""
    address = address.strip().lower()
    local, _, domain = address.partition("@")
    if domain in ("gmail.com", "googlemail.com"):
        return local.split("+")[0].replace(".", "") + "@gmail.com"
    return local.split("+")[0] + "@" + domain


def message_id(headers):
    value = "".join(str(headers.get("Message-ID", "")).split())
    # Bridge invents an ID ending in this when the email has none of its own.
    if not value or value.lower().endswith("@protonmail.internalid>"):
        return None
    return value


def text(value):
    try:
        return " ".join(str(make_header(decode_header(str(value or "")))).split())
    except Exception:
        return " ".join(str(value or "").split())
