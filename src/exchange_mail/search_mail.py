"""THE SCENARIO: what an agent can search for, and what counts as a match.

This is where every judgement about searching lives — which words are worth indexing, what
makes two words the same word, how much of a document is worth reading, and what an agent gets
back. `store` runs the queries and knows nothing about relevance; `vectorize_text` turns text
into numbers and knows nothing about mail.

The one rule that matters most: **text is prepared identically when it is indexed and when it
is searched for**. A query stemmed differently from the documents matches nothing, and the
failure is silent. That is why `prepare_text` is one function and not two.
"""

import re
from datetime import datetime, timezone

import snowballstemmer

from . import markdownify_attachment, split_into_passages, vectorize_text

#: Word characters, in any script. `\w` already covers non-ASCII letters under Python's Unicode rules.
WORD_PATTERN = re.compile(r"\w+", re.UNICODE)

#: Skip initials and list markers, but retain numbers such as years.
MINIMUM_WORD_LENGTH = 2

_english = snowballstemmer.stemmer("english")


def prepare_text(text: str) -> list[str]:
    """Turn text into the stems that go into the index, or that a query is matched against.

    Apply the same stemming pipeline during indexing and lookup.
    """
    words = [w.lower() for w in WORD_PATTERN.findall(text) if len(w) >= MINIMUM_WORD_LENGTH]
    if not words:
        return []
    return _english.stemWords(words)


def bounded_text(text: str, max_bytes: int) -> tuple[str, bool]:
    """As much of a document as may be indexed, and whether that was all of it.

    A limit keeps large spreadsheets from dominating the passage index.
    Measured in characters rather than bytes despite the name of the setting: the limit is about
    how much text is worth reading, and a character is the unit an operator can reason about.
    """
    if len(text) <= max_bytes:
        return text, False
    return text[:max_bytes], True


#: Below this many documents, nothing is excluded however often it occurs.
#:
#: A share of documents means nothing on a handful of them: in a store of two messages, a word
#: in one is 50% and would be excluded, so a fresh install would answer every search with
#: nothing until enough mail had accumulated — silently, and worst exactly when someone is
#: first trying the feature. Fifty is where the ratio starts to describe the mailbox rather
#: than the accident of what arrived first. An index of fewer than fifty documents is small
#: enough that excluding nothing costs nothing.
MINIMUM_DOCUMENTS_FOR_EXCLUSION = 50


def excluded_words(documents, document_share: float) -> dict[str, int]:
    """The stems occurring in too many documents to tell any two of them apart.

    `documents` is an iterable of already-prepared stem lists — the caller has read the store,
    this only counts. Returns stem to document count, for the stems above the share, so the
    operator can see what was excluded and why.

    This also accounts for boilerplate specific to the indexed mail.
    """
    document_count: dict[str, int] = {}
    total = 0
    for stems in documents:
        total += 1
        for stem in set(stems):
            document_count[stem] = document_count.get(stem, 0) + 1
    if total < MINIMUM_DOCUMENTS_FOR_EXCLUSION:
        return {}
    threshold = total * document_share
    return {stem: count for stem, count in document_count.items() if count > threshold}


#: Names the rules that produced the full-text index. Bumped whenever preparation changes —
#: the stemmer, the minimum word length, whether numbers are kept — because the stored terms
#: are stems, so a change to any of those leaves older documents indexed under rules that no
#: longer apply, and queries silently miss them (research D8).
#: Cap work per index before filters are applied.
RANKING_DEPTH = 2000

FULL_TEXT_RULES = "snowball-en/keep-numbers/min2/v1"

#: FTS5 reads bare words as syntax in some positions, and a stem is not always a bare word.
#: Quoting each one means a query is matched as terms rather than parsed as an expression.
def _match_expression(stems: list[str]) -> str:
    """All of these stems must be present — adding a word narrows a search (FR-043)."""
    return " AND ".join(f'"{stem}"' for stem in stems)


def build_full_text_index(message_store, settings, log) -> int:
    """Put every message not yet indexed into the full-text index. Returns how many.

    Resumable by construction: the store reports what is missing, so an interrupted run
    continues where it stopped rather than starting again (FR-021).

    The excluded-word list is computed first and from the whole corpus, because a share of
    documents cannot be known from one document. It is recomputed on a full build and left
    alone otherwise — a list that shifted with every new message would leave older documents
    indexed under a rule that no longer holds.
    """
    pending = message_store.messages_needing_full_text()
    pending_attachments = message_store.attachments_needing_full_text()
    if not pending and not pending_attachments:
        return 0

    log.info(
        "building full-text index over %d messages, %d attachments",
        len(pending), len(pending_attachments),
    )

    if pending and not message_store.excluded_words():
        prepared = (prepare_text(f"{subject} {content}") for _, subject, content in pending)
        counts = excluded_words(prepared, settings.search_excluded_word_document_share)
        message_store.store_excluded_words(counts)
        log.info("excluded %d words occurring in over %.0f%% of documents",
                 len(counts), settings.search_excluded_word_document_share * 100)

    excluded = message_store.excluded_words()
    for message_id, subject, content in pending:
        bounded, _ = bounded_text(content or "", settings.search_max_document_bytes)
        subject_stems = [s for s in prepare_text(subject or "") if s not in excluded]
        body_stems = [s for s in prepare_text(bounded) if s not in excluded]
        message_store.index_message_full_text(
            message_id, " ".join(subject_stems), " ".join(body_stems)
        )
        message_store.index_message_lookup(
            message_id, subject or "", message_store.sender_of(message_id)
        )

    _index_attachments(message_store, settings, excluded, pending_attachments)

    message_store.set_index_identity("full_text", FULL_TEXT_RULES)
    return len(pending) + len(pending_attachments)


def _index_attachments(message_store, settings, excluded: set[str], pending) -> int:
    """Put every file not yet indexed into the full-text index.

    A file with no extracted text is still indexed by its name, so an unconverted document —
    too large, untrusted, unsupported, or converted on a machine without docling — stays
    findable by what it is called (FR-005).
    """
    for attachment_rowid, filename, markdown, _markdown_state in pending:
        bounded, _ = bounded_text(markdown or "", settings.search_max_document_bytes)
        filename_stems = [s for s in prepare_text(filename or "") if s not in excluded]
        text_stems = [s for s in prepare_text(bounded) if s not in excluded]
        message_store.index_attachment_full_text(
            attachment_rowid, " ".join(filename_stems), " ".join(text_stems)
        )
        message_store.index_attachment_lookup(attachment_rowid, filename or "")
    return len(pending)


def _prepared_query(message_store, query: str) -> list[str]:
    """The stems a query actually searches for: stemmed, minus words too common to index."""
    excluded = message_store.excluded_words()
    return [stem for stem in prepare_text(query) if stem not in excluded]


def _narrowed(message_store, message_ids, sender, subject, received_after, received_before):
    """Keep only the message ids that satisfy every narrowing given.

    Applied to the candidate set rather than pushed into the index query, because the two
    indexes rank independently and a narrowing has to constrain the whole answer rather than
    half of it (FR-029). Every narrowing is optional; giving none returns the ids unchanged.
    """
    if not message_ids:
        return []
    keep = set(message_ids)
    if sender:
        keep &= set(message_store.lookup_messages_by_sender(prepare_words(sender), len(keep) * 10 + 100))
    if subject:
        keep &= set(message_store.lookup_messages_by_subject(subject, len(keep) * 10 + 100))
    if received_after or received_before:
        keep &= set(message_store.message_ids_in_period(received_after, received_before))
    return [message_id for message_id in message_ids if message_id in keep]


def prepare_words(text: str) -> list[str]:
    """A person's name, or any field text, as the words to match it by.

    Preserve names as written, apart from case.
    """
    return [word.lower() for word in WORD_PATTERN.findall(text) if word]


def search_messages(
    message_store,
    query: str,
    limit: int,
    sender: str = "",
    subject: str = "",
    received_after: str = "",
    received_before: str = "",
    settings=None,
) -> dict:
    """Messages matching these words, in their bodies, their subjects, or their attachments.

    Returns a dict rather than a tuple because there are now five things to say about an
    answer and positional unpacking had stopped being readable at three.

    A message whose attached contract carries the words is a match even where its body is
    silent (FR-001). Which of the two matched is reported, because it decides what an agent
    does next: open the message, or open the file.
    """
    stems = _prepared_query(message_store, query)
    if not stems:
        return {"results": [], "total_matched": 0, "searched_for": "", "matched_in": {}}

    expression = _match_expression(stems)

    # Fetch extra candidates because filters run after ranking.
    depth = max(limit * 10 + 50, RANKING_DEPTH)

    body_hits = message_store.search_messages_full_text(expression, depth)
    attachment_hits = message_store.search_attachments_full_text(expression, depth)
    carriers = message_store.messages_carrying([rowid for rowid, _ in attachment_hits])

    body_matches = {message_id for message_id, _ in body_hits}
    relevance = dict(body_hits)

    # Where a file matched, every message that carried it matches too. bm25 is better when
    # smaller, so a message matching in both keeps whichever of the two was stronger.
    via_attachment: dict[int, list[int]] = {}
    for attachment_rowid, attachment_relevance in attachment_hits:
        for message_id in carriers.get(attachment_rowid, []):
            via_attachment.setdefault(message_id, []).append(attachment_rowid)
            relevance[message_id] = min(
                relevance.get(message_id, attachment_relevance), attachment_relevance
            )

    word_ranked = [message_id for message_id, _ in sorted(relevance.items(), key=lambda pair: pair[1])]

    # What the narrowings admit, computed before the semantic scan so that the scan can be
    # confined to it. Narrowing afterwards discarded the semantic half of a narrowed answer.
    narrowed = bool(sender or subject or received_after or received_before)
    admitted = None
    if narrowed:
        admitted = _narrowed(
            message_store, message_store.all_message_ids(),
            sender, subject, received_after, received_before,
        )

    # The semantic index, where there is one. Its hits join the same candidate set: a message
    # found only by meaning is still a message, and one found only by meaning through an
    # attachment still reports where it matched.
    semantic = _semantic_matches(message_store, settings, query, admitted) if settings else None
    semantic_ranked: list[int] = []
    if semantic is not None:
        semantic_messages, semantic_attachments, _passages = semantic
        semantic_carriers = message_store.messages_carrying(semantic_attachments)
        semantic_ranked = list(semantic_messages)
        for attachment_rowid in semantic_attachments:
            for message_id in semantic_carriers.get(attachment_rowid, []):
                via_attachment.setdefault(message_id, []).append(attachment_rowid)
                if message_id not in semantic_ranked:
                    semantic_ranked.append(message_id)
        for message_id in semantic_ranked:
            relevance.setdefault(message_id, 0.0)

    # Merged by rank, never by score: bm25 and cosine are incomparable units (research D6).
    # A document found by both necessarily outranks one found by either alone (FR-025).
    merged = merge_by_rank(word_ranked, semantic_ranked) if semantic_ranked else word_ranked

    ordered_ids = _narrowed(
        message_store, merged, sender, subject, received_after, received_before,
    )

    # Return one hit per thread, even if a search term appears in every reply.
    ordered_ids, conversation_matches = _one_per_conversation(message_store, ordered_ids)

    # Then recency. What the owner wants is either the latest thing or a precise hit on an
    # old one, and a half-life is how those two are traded off — see `_with_recency`.
    ordered_ids = _with_recency(message_store, ordered_ids, settings)

    word_matched = set(word_ranked)
    semantic_matched = set(semantic_ranked)
    matched_in, match_kind = {}, {}
    for message_id in ordered_ids:
        in_body = message_id in body_matches
        in_attachment = message_id in via_attachment
        matched_in[message_id] = {
            "where": "both" if in_body and in_attachment
                     else ("attachment" if in_attachment else "message"),
            "attachments": via_attachment.get(message_id, []),
        }
        by_words = message_id in word_matched
        by_meaning = message_id in semantic_matched
        match_kind[message_id] = (
            "both" if by_words and by_meaning else ("meaning" if by_meaning else "words")
        )

    exact_total = message_store.count_messages_matching(expression)
    return {
        "results": [(message_id, relevance[message_id]) for message_id in ordered_ids[:limit]],
        # Exact when nothing was narrowed and nothing was added by meaning; otherwise what
        # survived of what was read, which equals the true total for any store this depth
        # covers.
        "total_matched": len(ordered_ids) if (narrowed or semantic_ranked) else exact_total,
        "searched_for": " ".join(stems),
        "matched_in": matched_in,
        "match_kind": match_kind,
        #: How many messages in this result's conversation matched, counting itself. A thread
        #: is returned once; this is what says how much of it is behind that one entry, so
        #: nothing is dropped silently.
        "conversation_matches": conversation_matches,
        "semantic_available": semantic is not None,
    }


def search_attachments(message_store, query: str, limit: int) -> dict:
    """Files matching these words, in their text or their names.

    Return each file only once, regardless of the number of messages carrying it.
    """
    stems = _prepared_query(message_store, query)
    if not stems:
        return {"results": [], "total_matched": 0, "searched_for": ""}

    expression = _match_expression(stems)
    ranked = message_store.search_attachments_full_text(expression, limit)
    return {
        "results": ranked,
        "total_matched": message_store.count_attachments_full_text(expression),
        "searched_for": " ".join(stems),
    }


def lookup_messages(
    message_store, sender: str = "", subject: str = "", limit: int = 20,
    received_after: str = "", received_before: str = "",
) -> dict:
    """Messages by sender or subject, with no words to search for.

    Exact containment on one field: no stemming, no ranking, no model, no vector scan. This
    is the fast path, and what makes it fast is that it does none of those things (FR-032).
    """
    if sender:
        message_ids = message_store.lookup_messages_by_sender(prepare_words(sender), limit * 5 + 50)
        total = message_store.count_messages_by_sender(prepare_words(sender))
    elif subject:
        message_ids = message_store.lookup_messages_by_subject(subject, limit * 5 + 50)
        total = message_store.count_messages_by_subject(subject)
    else:
        return {"results": [], "total_matched": 0, "searched_for": ""}

    message_ids = _narrowed(message_store, message_ids, "", "", received_after, received_before)
    return {
        "results": [(message_id, 0.0) for message_id in message_ids[:limit]],
        "total_matched": total if not (received_after or received_before) else len(message_ids),
        "searched_for": sender or subject,
    }


def lookup_attachments(message_store, filename: str, limit: int = 20) -> dict:
    """Files by name, with no words to search for."""
    if not filename:
        return {"results": [], "total_matched": 0, "searched_for": ""}
    rowids = message_store.lookup_attachments_by_filename(filename, limit)
    return {
        "results": [(rowid, 0.0) for rowid in rowids],
        "total_matched": message_store.count_attachments_by_filename(filename),
        "searched_for": filename,
    }


#: How much text an excerpt carries. Enough to judge relevance, far short of enough to read
#: the message instead of opening it — which is the whole reason a search returns excerpts
#: rather than content (FR-051, FR-056).
EXCERPT_CHARACTERS = 300


def excerpt_around(text: str, stems: list[str]) -> str:
    """A bounded window of `text` around the first place a searched word appears.

    The excerpt size is independent of the size of the document.

    Matched on stems, so the window lands on `contracts` when `contract` was searched for. Falls
    back to the opening of the text when no stem is located — a match in an attachment, say,
    when the excerpt is being drawn from the message body.
    """
    if not text:
        return ""
    words = list(WORD_PATTERN.finditer(text))
    lowered = [word.group(0).lower() for word in words]
    wanted = set(stems)
    position = None
    for index, stem in enumerate(_english.stemWords(lowered)):
        if stem in wanted:
            position = words[index].start()
            break

    if position is None:
        excerpt = text[:EXCERPT_CHARACTERS].strip()
        return excerpt + ("…" if len(text) > EXCERPT_CHARACTERS else "")

    start = max(0, position - EXCERPT_CHARACTERS // 3)
    excerpt = text[start:start + EXCERPT_CHARACTERS].strip()
    return ("…" if start > 0 else "") + excerpt + ("…" if start + EXCERPT_CHARACTERS < len(text) else "")


# --- The semantic index, and merging its answer with the full-text one ----------------------

#: Reciprocal rank fusion's constant. 60 is the value the method was published with and is
#: what everyone uses; it damps the difference between rank 1 and rank 2 so that a document
#: found by both indexes beats one found brilliantly by a single index.
RANK_FUSION_CONSTANT = 60

#: How many passages to score before taking the best. Deep enough that several passages of one
#: document can compete, since a document is only as relevant as its most relevant passage.
SEMANTIC_DEPTH = 200


def build_semantic_index(message_store, settings, log) -> int:
    """Embed every document not yet embedded. Returns how many.

    Progress is logged at intervals: a full build over this store is minutes, and FR-023c
    forbids both silence over a long operation and a line per document.
    """
    if not settings.semantic_search:
        return 0
    models_root = markdownify_attachment.models_for(message_store.database_path)
    if not vectorize_text.available(settings.embedding_model, models_root):
        return 0

    identity = vectorize_text.model_identity(settings.embedding_model)
    if message_store.index_identity("semantic") not in (None, identity):
        # Built by a different model. Vectors from two models compare arithmetically and mean
        # nothing together, so the old ones go rather than being quietly mixed in (FR-022a).
        log.info("embedding model changed; rebuilding the semantic index")
        message_store.clear_semantic_index()

    pending = message_store.documents_needing_semantic()
    if not pending:
        message_store.set_index_identity("semantic", identity)
        return 0

    log.info("building semantic index over %d documents", len(pending))
    embedded_passages = 0
    for done, (document_kind, document_id) in enumerate(pending, start=1):
        text = (
            message_store.get_message(document_id)["content"]
            if document_kind == "message"
            else message_store.attachment_markdown(document_id)
        )
        bounded, _ = bounded_text(text or "", settings.search_max_document_bytes)
        passages = split_into_passages.split(bounded)
        vectors = (vectorize_text.vectorize(passages, settings.embedding_model, models_root)
                   if passages else None)
        if vectors is None:
            # Nothing to embed — an empty body, an unconverted file. Mark it done so the next
            # pass does not consider it again for ever.
            message_store.index_semantic(document_kind, document_id, [], [])
            continue
        message_store.index_semantic(document_kind, document_id, passages, vectors)
        embedded_passages += len(passages)
        if done % 100 == 0:
            log.info("semantic index %d/%d documents, %d passages", done, len(pending), embedded_passages)

    message_store.set_index_identity("semantic", identity)
    log.info("semantic index built, %d documents, %d passages", len(pending), embedded_passages)
    return len(pending)


def _semantic_matches(message_store, settings, query: str, allowed_message_ids=None):
    """Documents whose meaning is closest to the query, best first.

    `allowed_message_ids` restricts the scan to what the narrowings already admit. This is not
    an optimisation but a correctness matter: the scan takes the best SEMANTIC_DEPTH passages
    in the whole store, so narrowing *after* it silently threw the semantic half of the answer
    away.

    Filtering first is also what makes holding the vectors ourselves worth doing: a narrowed
    scan touches the few hundred passages the narrowing admits rather than all of them
    (research D10).

    Returns (message_ids, attachment_rowids, passage_by_document) or None where there is no
    semantic index to consult — which the caller reports rather than hiding (FR-018).
    """
    if not settings.semantic_search:
        return None
    query_vectors = vectorize_text.vectorize(
        [query], settings.embedding_model, markdownify_attachment.models_for(message_store.database_path), is_query=True
    )
    if query_vectors is None:
        return None

    rows = message_store.semantic_vectors()
    if not rows:
        return None

    if allowed_message_ids is not None:
        allowed_messages = set(allowed_message_ids)
        allowed_attachments = message_store.attachments_carried_by(list(allowed_messages))
        rows = [
            row for row in rows
            if (row["message_id"] in allowed_messages
                or row["attachment_file_rowid"] in allowed_attachments)
        ]
        if not rows:
            return [], [], {}

    import numpy

    matrix = numpy.frombuffer(
        b"".join(row["passage_vector"] for row in rows), dtype="float32"
    ).reshape(len(rows), -1)
    similarity = matrix @ query_vectors[0]

    best = numpy.argsort(-similarity)[:SEMANTIC_DEPTH]
    message_ranked, attachment_ranked, passages = [], [], {}
    for position in best:
        row = rows[int(position)]
        if row["message_id"] is not None:
            key = ("message", row["message_id"])
            if key not in passages:
                message_ranked.append(row["message_id"])
                passages[key] = row["passage_text"]
        else:
            key = ("attachment", row["attachment_file_rowid"])
            if key not in passages:
                attachment_ranked.append(row["attachment_file_rowid"])
                passages[key] = row["passage_text"]
    return message_ranked, attachment_ranked, passages


def _one_per_conversation(message_store, ordered_ids: list) -> tuple[list, dict]:
    """One entry per conversation: the most recent of its messages that matched.

    The most recent *matching* one, not the most recent in the thread. A thread's newest
    message is often "thanks" and contains none of the words asked for, so returning it
    would put a result on the page that cannot be explained — no excerpt, no reason. The
    newest matching message always carries what was searched for, and the buttons under an
    opened message walk forward from there.

    Each conversation keeps the best position any of its messages held, so grouping never
    promotes a thread above where its strongest member already was.
    """
    if not ordered_ids:
        return [], {}
    rows = message_store.message_summaries_by_id(ordered_ids)
    best_position: dict[str, int] = {}
    members: dict[str, list[int]] = {}
    for position, message_id in enumerate(ordered_ids):
        row = rows.get(message_id)
        # A message with no conversation of its own stands alone, keyed by itself.
        thread = (row["conversation_id"] if row else "") or f"alone-{message_id}"
        members.setdefault(thread, []).append(message_id)
        best_position.setdefault(thread, position)

    chosen, counted = [], {}
    for thread, position in sorted(best_position.items(), key=lambda pair: pair[1]):
        newest = max(members[thread], key=lambda i: rows[i]["received_time"] if i in rows else "")
        chosen.append(newest)
        counted[newest] = len(members[thread])
    return chosen, counted


def _with_recency(message_store, ordered_ids: list, settings) -> list:
    """The same results, traded off against how recent they are.

    Relevance and arrival time are fused as **scores**, not as ranks. Reciprocal rank is the
    right instrument for the two indexes — see `merge_by_rank` — and the wrong one here, for
    a reason worth writing down: fusing a list with its own reverse gives every document
    almost the same total, and at equal weight exactly the same one. Rank fusion can express
    "prefer the recent a little" and cannot express "prefer the recent" at all.

    So the fused relevance score is multiplied by a decay:

        score × ½ ^ (age in days ÷ half-life)

    A half-life is a unit that can be reasoned about. At 90 days, a message three months old
    must be twice as relevant as a fresh one to rank beside it, and a year-old message needs
    to be sixteen times as relevant — which is what "a very precise hit on an old message"
    means in practice. Zero turns it off.
    """
    half_life = getattr(settings, "search_recency_half_life_days", 0) if settings else 0
    if not half_life or len(ordered_ids) < 2:
        return ordered_ids

    rows = message_store.message_summaries_by_id(ordered_ids)
    now = datetime.now(timezone.utc)
    scored = []
    for position, message_id in enumerate(ordered_ids):
        relevance = 1.0 / (RANK_FUSION_CONSTANT + position + 1)
        row = rows.get(message_id)
        try:
            # Fractional days, not whole ones. Truncating would make a message twenty-three
            # hours old and one twenty-five hours old fall a whole step apart, which is a
            # cliff nothing about the mail justifies.
            age = (now - datetime.fromisoformat(row["received_time"])).total_seconds() / 86400
        except (TypeError, ValueError, KeyError):
            age = 0.0
        scored.append((message_id, relevance * 0.5 ** (max(age, 0.0) / half_life)))
    return [message_id for message_id, _ in sorted(scored, key=lambda pair: -pair[1])]


def merge_by_rank(*ranked_lists) -> list:
    """Several ranked lists as one, by reciprocal rank (FR-024, FR-028).

    BM25 and cosine similarity use different scales. Combining positions lets
    the two indexes contribute equally even as the collection grows.

    A document in both lists accumulates both contributions and so necessarily outranks one
    that appears in a single list at the same position, which is FR-025 for free.
    """
    contribution: dict = {}
    for ranked in ranked_lists:
        for position, identifier in enumerate(ranked):
            contribution[identifier] = contribution.get(identifier, 0.0) + 1.0 / (
                RANK_FUSION_CONSTANT + position + 1
            )
    return [identifier for identifier, _ in
            sorted(contribution.items(), key=lambda pair: -pair[1])]


def reindex(message_store, settings, log) -> None:
    """Drop both indexes and build them again.

    For when a preparation rule changes — the stemmer, the excluded-word share, the
    per-document bound — since the stored terms are stems and the stored vectors belong to one
    model, and neither updates itself. Mail is untouched: both indexes are derived, which is
    what the `search_` prefix on their tables is there to say (FR-022).
    """
    log.info("dropping both search indexes")
    message_store.clear_semantic_index()
    message_store.clear_full_text_index()
    build_full_text_index(message_store, settings, log)
    build_semantic_index(message_store, settings, log)
