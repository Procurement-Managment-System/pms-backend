from django.conf import settings
from django.core.mail.backends.smtp import EmailBackend


class BrandedSMTPEmailBackend(EmailBackend):
    def send_messages(self, email_messages):
        if not email_messages:
            return super().send_messages(email_messages)

        footer = settings.EMAIL_FOOTER_TEXT.replace(r"\n", "\n")
        suffix = f"\n\n-- \n{footer}"
        messages = list(email_messages)
        for message in messages:
            if settings.EMAIL_REPLY_TO and not message.reply_to:
                message.reply_to = [settings.EMAIL_REPLY_TO]
            if footer and message.content_subtype == "plain" and not message.body.endswith(suffix):
                message.body += suffix
        return super().send_messages(messages)
