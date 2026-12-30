"""What happens to a newly collected message, and why.

The one place that decides it. Collection hands every stored message over and learns nothing
about what becomes of it; the dispatcher matches rules built from named filters and asks the
named actions to carry them out. It knows what an action is *called* and nothing about what
any of them does — which is what lets the whole rule system be exercised with no actions at
all, and what makes a second kind of action a new module rather than a branch in here.

No name in this module, and no import, belongs to any particular kind of action —
which a test asserts, because it is the property that keeps this the place where the
business decision lives (Constitution XIII).
"""

import logging

from . import message_filters, strip_message_quotation

log = logging.getLogger("exchange_mail")


class Selection:
    """One message, and the rules that selected it.

    Carries the rule names rather than a single flag because a notification has to say what
    caused it: a rule firing too often is found by reading the notifications it produced
    (FR-076).
    """

    def __init__(self, message_id: int, summary, rule_names: list[str]):
        self.message_id = message_id
        self.summary = summary
        self.rule_names = rule_names

    def __repr__(self) -> str:
        return f"Selection(message_id={self.message_id}, rules={self.rule_names})"


class MailDispatcher:
    """Rules, and carrying them out.

    Built from the configuration once at startup. `actions` maps a configured name to
    something callable with a `Selection`; leaving it empty is supported and meaningful —
    the rules still parse and still report what they match (FR-045).
    """

    def __init__(self, settings, message_store, actions=None):
        self.settings = settings
        self.store = message_store
        self.actions = dict(actions or {})
        self.filters_by_name = {f.name: f for f in settings.message_filters}
        self.rules = list(settings.rules)

    def rules_matching(self, message_id: int) -> list[str]:
        """Which rules select this message. Reads the store and changes nothing.

        Every rule is evaluated the same way, from its filters. Nothing is special-cased —
        no sender, no field, no particular rule — which is what makes a rule the owner
        writes tomorrow work exactly as the three written today do (FR-077).
        """
        fields = self._fields_of(message_id)
        if fields is None:
            return []
        return [rule.name for rule in self.rules if self._rule_matches(rule, fields)]

    def _rule_matches(self, rule, fields: dict) -> bool:
        """Every filter must match. A rule with no filters would match everything, and the
        configuration refuses one at startup rather than letting it fire here."""
        return all(
            message_filters.matches(self.filters_by_name[named], fields)
            for named in rule.filters
        )

    def _fields_of(self, message_id: int) -> dict | None:
        """The eight fields a filter may ask about, for one stored message."""
        row = self.store.get_message(message_id)
        if row is None:
            return None
        own_text, _kind = strip_message_quotation.strip_quotation(row["content"] or "")
        return message_filters.fields_of(
            {
                "subject": row["subject"],
                "sender_name": row["sender_name"],
                "sender_address": row["sender_address"],
                "mailbox": row["mailbox"],
            },
            own_text,
            self.store.recipient_addresses(message_id),
            self.store.attachment_filenames(message_id),
            self.store.sender_answered_by(message_id),
        )

    def select(self, message_ids: list[int]) -> list[Selection]:
        """Which of these messages the rules select, and by which rules. Sends nothing.
        """
        selections = []
        for message_id in message_ids:
            matched = self.rules_matching(message_id)
            if matched:
                selections.append(
                    Selection(message_id, self.store.get_message(message_id), matched)
                )
        return selections

    def dispatch(self, message_ids: list[int]) -> list[Selection]:
        """Select, then carry out each selection's actions. The only method that acts.

        A message matching several rules reaches one action once, not once per rule: the
        rules are reasons, and the owner wants the message, not a copy for each reason
        (FR-048).

        An action that fails must not stop the others, nor the rest of the pass. There is no
        second attempt — a notification is worth having now or not at all, and a queue of
        stale ones is worse than a gap.
        """
        selections = self.select(message_ids)
        for selection in selections:
            for name in self._actions_for(selection.rule_names):
                action = self.actions.get(name)
                if action is None:
                    # Configuration guarantees this cannot happen; running with no actions
                    # at all is the case where it does, and it is the supported one.
                    continue
                try:
                    action(selection)
                except Exception as error:  # noqa: BLE001 — one action must not cost the rest
                    log.exception(
                        "action %s failed on message %d — %s", name, selection.message_id, error
                    )
        return selections

    def _actions_for(self, rule_names: list[str]) -> list[str]:
        """Every action the matched rules name, each once, in the order the rules are written."""
        ordered: list[str] = []
        for rule in self.rules:
            if rule.name in rule_names:
                ordered.extend(name for name in rule.actions if name not in ordered)
        return ordered
