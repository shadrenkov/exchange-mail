"""Scenario: what may be sent in reply, and sending it.

Two things live here, and they are deliberately next to each other: the rule that decides
whether a reply may go at all, and the code that sends one. A reader asking "what stops this
service mailing the wrong person?" finds the answer beside the send rather than a module away.

The guard checks the recipients computed by Exchange. The store enforces
the daily limit in the transaction that records each attempt.

Nothing here is retried. A send whose answer never arrived is recorded as `unknown` and left
alone: Exchange may well have accepted it, and a second attempt would be a second mail nobody
can recall (research D2).
"""

import html
import logging
from dataclasses import dataclass
from datetime import datetime, timezone

from . import ews
from .store import ReplyNotClaimed

log = logging.getLogger("exchange_mail")


@dataclass(frozen=True)
class ReplyResult:
    """What became of one attempt to reply, in the words the interfaces present."""

    #: `sent` · `refused` · `not_found` · `failed` · `unknown`
    status: str
    #: Why it was refused or how it failed. Empty when it simply went.
    reason: str = ""
    mailbox: str = ""
    recipients: tuple[str, ...] = ()
    subject: str = ""


def refusal_reason(
    recipients: list[str],
    allowed_recipients: frozenset[str],
    is_plain_mail: bool,
    bulk_threshold: int,
    anyone_allowed: bool = False,
) -> str | None:
    """The sentence to show the owner, or None when this reply may be sent.

    Three questions, in the order they are asked. The first refusal is the one reported: a
    meeting invitation sent to two hundred people is refused for being an invitation, because
    that is the more surprising fact about it.

    A meeting item first, because replying to one mails every participant an acceptance
    nobody wrote. Then the recipient count, which is what separates correspondence from a
    circular. Then the allow-list, which every single recipient must be on — one address that
    is not is enough to send nothing (FR-006).
    """
    if not is_plain_mail:
        return "Reply-all is disabled for invitations and meeting responses"
    if len(recipients) > bulk_threshold:
        return f"Reply-all blocked for a bulk message with {len(recipients)} recipients"
    if anyone_allowed:
        # The owner lifted the allow-list. Meeting items and mass mailings are still refused —
        # those are about what a reply-all *does*, not about who is on it.
        return None
    not_allowed = [address for address in recipients if address.strip().lower() not in allowed_recipients]
    if not_allowed:
        return (
            f"Could not send: {', '.join(not_allowed)} not listed in reply_allowed_recipients"
        )
    return None


def reply_all(
    message_store,
    mailbox_accounts,
    settings,
    message_id: int,
    text: str,
    interface: str,
    request_key: str | None,
) -> ReplyResult:
    """Answer one stored message, to everyone on it, from the mailbox it arrived in.

    One path, in one order, and every step can only refuse — never divert:

        stored row → the item on Exchange → Exchange's own reply-all → the guard →
        the claim → send → record what happened

    The guard is asked about the recipients **Exchange worked out**, not the ones stored:
    a reply-all's addresses are the server's business, and checking anything else would
    check the wrong list. The claim comes after the guard, so a refused reply never spends
    one of the day's sends.

    Toggles are not read here. An interface that is switched off never calls this — which
    keeps "may this interface send at all" where the interface is, and "may this reply be
    sent" where the rules are.

    Never retried, at any level (research D2).
    """
    row = message_store.get_message(message_id)
    if row is None:
        return ReplyResult("not_found", "Message not found")

    mailbox = row["mailbox"]
    try:
        with mailbox_accounts.using(mailbox) as account:
            try:
                item = ews.fetch_item(account, row["item_id"])
            except ews.ItemGone:
                log.info("reply %s from %s: item gone", message_id, interface)
                return ReplyResult(
                    "not_found", "Message moved or deleted from the mailbox",
                    mailbox=mailbox,
                )

            reply, recipients = ews.create_reply_all(item, _body_of(text, row, settings))
            refused = refusal_reason(
                recipients,
                settings.allowed_reply_recipients,
                ews.is_plain_mail(item),
                settings.bulk_recipient_threshold,
                settings.reply_to_anyone,
            )
            if refused:
                log.info("reply %s from %s refused: %s (%s)",
                         message_id, interface, refused, ", ".join(recipients))
                return ReplyResult("refused", refused, mailbox=mailbox,
                                   recipients=tuple(recipients))

            try:
                claim_id = message_store.claim_reply(
                    interface=interface,
                    message_id=message_id,
                    recipients=recipients,
                    request_key=request_key,
                    limit_per_day=settings.reply_limit_per_day,
                    now=datetime.now(timezone.utc),
                )
            except ReplyNotClaimed as refusal:
                log.info("reply %s from %s not claimed: %s", message_id, interface, refusal)
                return ReplyResult("refused", str(refusal), mailbox=mailbox,
                                   recipients=tuple(recipients))

            # Exchange writes the `RE:` subject when it sends, not when it composes: the
            # unsent reply's own subject is empty, verified live. What the caller is shown is
            # therefore the subject of the message being answered, which is what identifies
            # the conversation to a reader either way.
            subject = getattr(reply, "subject", "") or row["subject"] or ""
            try:
                ews.send_reply(reply)
            except ews.ReplyFailed as failure:
                message_store.settle_reply(claim_id, "failed")
                log.warning("reply %s from %s failed: %s", message_id, interface, failure)
                return ReplyResult("failed", f"Could not send: {failure}", mailbox=mailbox,
                                   recipients=tuple(recipients), subject=subject)
            except ews.ReplyOutcomeUnknown as unknown:
                # It may have gone. It is never sent again, and the owner is told to look.
                message_store.settle_reply(claim_id, "unknown")
                log.warning("reply %s from %s: no answer from Exchange (%s)",
                            message_id, interface, unknown)
                return ReplyResult(
                    "unknown",
                    "Delivery is uncertain. Check Sent Items. "
                    "The service will not retry.",
                    mailbox=mailbox, recipients=tuple(recipients), subject=subject,
                )

            message_store.settle_reply(claim_id, "sent")
            log.info("reply %s from %s sent to %s", message_id, interface, ", ".join(recipients))
            return ReplyResult("sent", mailbox=mailbox, recipients=tuple(recipients),
                               subject=subject)
    except KeyError:
        # The stored mailbox is not one this service is configured for any more.
        log.warning("reply %s from %s: no account for %s", message_id, interface, mailbox)
        return ReplyResult("failed", f"Cannot send from an unconfigured mailbox ({mailbox})")


def _body_of(text: str, row, settings) -> str:
    """The owner's words, a blank line, and the sending mailbox's signature — as HTML.

    Escaped first, so a message that happens to contain `<` arrives as the owner typed it,
    then line breaks become `<br>`: Exchange is given an HTML body and would otherwise run
    every line together. Exchange adds the quoted original underneath by itself.
    """
    signature = next(
        (mailbox.signature for mailbox in settings.mailboxes if mailbox.address == row["mailbox"]),
        "",
    )
    written = text if not signature else f"{text}\n\n{signature}"
    return html.escape(written).replace("\n", "<br>")
