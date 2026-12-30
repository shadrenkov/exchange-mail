"""Scenario: flagging stored messages on Exchange, as Outlook shows it.

The owner reads mail on the phone and works at a desk. What this does is let them mark a
message on the phone and find it flagged in Outlook — the same red flag, because it is the
same property Outlook reads (research D5).

A flag is the safe half of writing to a mailbox: it changes nothing anyone receives and can
be undone from Outlook. That is why it is built before replying — it proves the whole path,
from a stored row to a write on the server, with nothing at stake if the path is wrong.

One result per identifier, in the order they were asked for, and one failure never stops the
rest: a list of twenty from an agent should flag the nineteen it can.
"""

import logging
from dataclasses import dataclass

from . import ews

log = logging.getLogger("exchange_mail")


@dataclass(frozen=True)
class FlagResult:
    """What became of one message's flag."""

    message_id: int
    #: `ok` · `not_found` · `failed`
    status: str
    detail: str = ""


def flag_messages(message_store, mailbox_accounts, message_ids, flagged: bool) -> list[FlagResult]:
    """Set or clear the follow-up flag on each stored message, reporting each outcome.

    Each identifier is a stored row, whose `item_id` names the item on the server and whose
    `mailbox` says which account may touch it. There is no search: the id is the handle the
    server itself gave us when the message was collected (research D4).
    """
    results = []
    for message_id in message_ids:
        row = message_store.get_message(message_id)
        if row is None:
            results.append(FlagResult(message_id, "not_found", "not in the store"))
            log.info("flag %s: not in the store", message_id)
            continue
        try:
            with mailbox_accounts.using(row["mailbox"]) as account:
                item = ews.fetch_item(account, row["item_id"])
                ews.set_flag(item, flagged)
        except ews.ItemGone:
            results.append(
                FlagResult(message_id, "not_found", "no longer in the mailbox where it was")
            )
            log.info("flag %s: no longer in %s", message_id, row["mailbox"])
        except Exception as error:  # noqa: BLE001 — one message's failure is not the batch's
            detail = ews.describe(error)
            results.append(FlagResult(message_id, "failed", detail))
            log.warning("flag %s failed: %s", message_id, detail)
        else:
            results.append(FlagResult(message_id, "ok"))
            log.info("flag %s: %s", message_id, "set" if flagged else "cleared")
    return results
