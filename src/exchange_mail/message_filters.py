"""What a filter means: fourteen operators over one field of one message.

A pure function of a message and a filter. It has no idea a rule exists, which is what makes
fourteen operators cheap to test exhaustively — and what keeps "what counts as a match" in
one readable place instead of spread through the dispatcher.

Eight fields, of two kinds. A field holding one value takes four operators; a field holding
a list takes ten. Using a list operator on a single value, or the other way round, is a
configuration error and stops the service (FR-067).
"""

import re

#: Fields holding one value. Their operators compare that value.
SINGLE_VALUE_FIELDS = (
    "subject", "sender_name", "sender_address", "own_text", "mailbox", "replied_to",
)
#: Fields holding several. Their operators say how many elements must satisfy the comparison.
LIST_FIELDS = ("recipients", "attachments")

#: The four comparisons. Everything else is one of these under a quantifier.
#:
#: Each entry in an in_list filter can match part of the field.
SINGLE_VALUE_OPERATORS = ("in_list", "not_in_list", "match", "not_match")

#: The same four under `all_` and `any_`, plus the two that ask about the list itself.
LIST_OPERATORS = tuple(
    f"{quantifier}_{comparison}"
    for quantifier in ("all", "any")
    for comparison in SINGLE_VALUE_OPERATORS
) + ("empty", "not_empty")

ALL_OPERATORS = SINGLE_VALUE_OPERATORS + LIST_OPERATORS


class FilterError(ValueError):
    """A filter that cannot be understood. The message says what is wrong and where."""


def check(field: str, operator: str, filter_name: str) -> None:
    """Refuse a combination that could never mean anything, naming the filter.

    Asking whether a subject is `empty` in the list sense, or whether every element of a
    single value matches, is not a narrow case to be defined away — it is a mistake, and it
    would otherwise sit in the configuration behaving as neither the writer nor the reader
    expects (FR-075).
    """
    if field not in SINGLE_VALUE_FIELDS and field not in LIST_FIELDS:
        known = ", ".join(SINGLE_VALUE_FIELDS + LIST_FIELDS)
        raise FilterError(f"filter {filter_name!r}: unknown field {field!r}; fields are: {known}")
    if operator not in ALL_OPERATORS:
        raise FilterError(
            f"filter {filter_name!r}: unknown operator {operator!r};"
            f" operators are: {', '.join(ALL_OPERATORS)}"
        )
    if field in SINGLE_VALUE_FIELDS and operator not in SINGLE_VALUE_OPERATORS:
        raise FilterError(
            f"filter {filter_name!r}: {field!r} holds one value, so it cannot take"
            f" {operator!r}; use one of: {', '.join(SINGLE_VALUE_OPERATORS)}"
        )
    if field in LIST_FIELDS and operator not in LIST_OPERATORS:
        raise FilterError(
            f"filter {filter_name!r}: {field!r} holds a list, so it cannot take"
            f" {operator!r}; use one of: {', '.join(LIST_OPERATORS)}"
        )


def matches(message_filter, message: dict) -> bool:
    """Whether this filter admits this message.

    `message` is a plain dict of the eight fields, built by `fields_of`. A dict rather than
    a row, so that this module can be tested — and read — without a database.
    """
    value = message.get(message_filter.field)
    if message_filter.field in LIST_FIELDS:
        return _list_result(message_filter, list(value or ()))
    return _single_result(message_filter.operator, message_filter, value or "")


def _single_result(operator: str, message_filter, value: str) -> bool:
    if operator == "in_list":
        return occurs_in(value, message_filter.values)
    if operator == "not_in_list":
        return not occurs_in(value, message_filter.values)
    if operator == "match":
        return message_filter.expression.search(value) is not None
    if operator == "not_match":
        return message_filter.expression.search(value) is None
    raise FilterError(f"filter {message_filter.name!r}: {operator!r} is not a comparison")


def _list_result(message_filter, values: list[str]) -> bool:
    operator = message_filter.operator
    if operator == "empty":
        return not values
    if operator == "not_empty":
        return bool(values)

    quantifier, _, comparison = operator.partition("_")
    results = [_single_result(comparison, message_filter, value) for value in values]
    if quantifier == "any":
        return any(results)
    # An `all` operator does not match an empty list. Logic would call it vacuously true,
    # and that is a trap here: `all_match` over the owner's own addresses would then admit
    # every message with no recipients at all, which is the opposite of what it says
    # (FR-066). Wanting both meanings is two filters, and saying so is cheap.
    return bool(results) and all(results)


def occurs_in(value: str, wanted) -> bool:
    """Whether any wanted value occurs within this one, compared without case.

    A partial name matches even when Exchange stores additional middle names.
    """
    folded = (value or "").casefold()
    return any(entry.casefold() in folded for entry in wanted if entry)


def compile_expression(pattern: str, filter_name: str):
    """The regular expression this filter compares with, or a startup failure naming it.

    Compiled once at startup rather than per message: a rule is evaluated against every
    message collected, and a pattern that cannot compile must stop the service rather than
    fail thousands of times in a log (FR-075).
    """
    try:
        return re.compile(pattern)
    except re.error as error:
        raise FilterError(
            f"filter {filter_name!r}: {pattern!r} is not a valid expression: {error}"
        ) from None


def fields_of(message: dict, own_text: str, recipients, attachments, replied_to: str = "") -> dict:
    """One message as the eight fields a filter can ask about.

    Built here rather than in the dispatcher so that what a field *is* stays beside what an
    operator does. `own_text` is what the sender wrote with the conversation below it cut
    off; `recipients` is direct and copied together, because a rule saying "only to me"
    means either kind; `attachments` is the names of files the service kept, not the
    decorative images discarded on collection; `replied_to` is who sent the message this one
    came after in its conversation, which is how a rule says "somebody answered me".
    """
    return {
        "subject": message.get("subject") or "",
        "sender_name": message.get("sender_name") or "",
        "sender_address": message.get("sender_address") or "",
        "own_text": own_text or "",
        "mailbox": message.get("mailbox") or "",
        "replied_to": replied_to or "",
        "recipients": list(recipients or ()),
        "attachments": list(attachments or ()),
    }
