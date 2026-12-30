"""Shared copy and recipient greeting for the owner outreach template."""

FIRST_TOUCH_TEMPLATE_ID = "owner-first-touch"
FIRST_TOUCH_SUBJECT_KEY = "outreach.first_touch_subject"
FIRST_TOUCH_BODY = """{greeting}

I'm kind of in a tricky situation and wonder if you can help.

I'm a student and junior developer from Ahmedabad, and I've been studying and working with AI and software for the past three years.

Before I start charging businesses for my work, I want to prove that I can generate real results.

The tricky part is finding a business willing to give me a chance in the first place.

I've been doing my homework on manufacturing businesses and noticed how much time can go into managing customer inquiries, preparing quotations, following up with customers and other repetitive tasks.

I believe some of this work could be simplified or automated.

Here's what I ask.

Let's have a short call so I can understand how your business currently operates. If I find something I can genuinely improve, I'll build a solution for you free of charge.

All I'd ask in return is an honest testimonial and permission to document the results if my work proves useful.

Do you think you could help me out?

Thanks,
Saral Banker"""


def first_touch_subject(ws):
    if not ws.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='settings'").fetchone():
        return ""
    row = ws.execute("SELECT value FROM settings WHERE key=?", (FIRST_TOUCH_SUBJECT_KEY,)).fetchone()
    return row["value"] if row else ""


def has_contact_names(ws):
    return {"business_id", "email", "first_name"} <= {
        column["name"] for column in ws.execute("PRAGMA table_info(contacts)")
    }


def contact_first_name(ws, business_id, email):
    names = {
        " ".join(contact["first_name"].split())
        for contact in ws.execute(
            """SELECT first_name FROM contacts WHERE business_id=? AND email=? COLLATE NOCASE
               AND first_name IS NOT NULL""",
            (business_id, email),
        )
        if contact["first_name"].strip()
    }
    return next(iter(names)) if len(names) == 1 else ""


def render_first_touch(first_name):
    return FIRST_TOUCH_BODY.format(greeting=f"Hi {first_name}," if first_name else "Hi,")
