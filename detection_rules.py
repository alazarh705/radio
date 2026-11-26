RULES = [
    {
        "name": "Sender domain contains brand but is not the real brand",
        "severity": "High",
        "source": (
            'type.inbound\n'
            'and headers.from.email.domain.domain != "paypal.com"\n'
            'and strings.icontains(headers.from.email.domain.domain, "paypal")'
        ),
    },
    {
        "name": "Brand impersonation via freemail sender",
        "severity": "High",
        "source": (
            'type.inbound\n'
            'and sender.email.domain.domain in '
            '("gmail.com", "googlemail.com", "yahoo.com", "hotmail.com", "outlook.com", '
            '"aol.com", "icloud.com", "proton.me", "protonmail.com")\n'
            'and regex.icontains(headers.from.display_name, '
            '"microsoft|paypal|amazon|apple|netflix|google|facebook|linkedin|chase|'
            'wellsfargo|bank|docusign|dropbox|onedrive")'
        ),
    },
    {
        "name": "Freemail sender",
        "severity": "Low",
        "source": (
            'type.inbound\n'
            'and sender.email.domain.domain in '
            '("gmail.com", "googlemail.com", "yahoo.com", "hotmail.com", "outlook.com", '
            '"aol.com", "icloud.com", "proton.me", "protonmail.com")'
        ),
    },
    {
        "name": "Urgency keywords in subject",
        "severity": "Medium",
        "source": (
            'type.inbound\n'
            'and strings.ilike(subject.subject, "*urgent*", "*act now*", "*immediately*", '
            '"*suspended*", "*deactivated*", "*verify your account*", "*update your password*", '
            '"*unusual activity*", "*password expired*", "*expiring soon*", "*final notice*", '
            '"*overdue*", "*locked*")'
        ),
    },
    {
        "name": "Credential-harvesting keywords in body",
        "severity": "Medium",
        "source": (
            'type.inbound\n'
            'and strings.icontains(body.plain.raw, "password", "username", "login", '
            '"sign in", "verify your identity", "secure your account", "account has been", '
            '"update your payment", "confirm your details", "2fa", "verification code")'
        ),
    },
    {
        "name": "URL shortener in links",
        "severity": "High",
        "source": (
            'type.inbound\n'
            'and any(body.links, strings.icontains(.href_url.url, '
            '"bit.ly", "tinyurl.com", "goo.gl", "t.co", "buff.ly", "ow.ly", "cutt.ly", '
            '"is.gd", "rb.gy", "shorturl.at"))'
        ),
    },
    {
        "name": "Link points to a raw IP address",
        "severity": "High",
        "source": (
            "type.inbound\n"
            "and any(body.links, regex.contains(.href_url.url, "
            "'https?://\\d{1,3}\\.\\d{1,3}\\.\\d{1,3}\\.\\d{1,3}'))"
        ),
    },
    {
        "name": "Login-style link text",
        "severity": "Medium",
        "source": (
            'type.inbound\n'
            'and any(body.links, strings.icontains(.display_text, "login", "log in", "sign in", '
            '"verify your account", "update your account", "confirm your account", '
            '"reset your password", "secure your account"))'
        ),
    },
    {
        "name": "Suspicious attachment type",
        "severity": "High",
        "source": (
            'type.inbound\n'
            'and any(attachments, .file_extension in '
            '("exe", "scr", "js", "lnk", "vbs", "bat", "docm", "xlsm", "jar"))'
        ),
    },
    {
        "name": "Mismatched From and Return-Path domain",
        "severity": "Low",
        "source": (
            'type.inbound\n'
            'and headers.from.email.domain.root_domain != sender.email.domain.root_domain'
        ),
    },
]
