from __future__ import annotations

import math
import unicodedata
from collections import Counter
from typing import Any

from jarvis.storage import MAX_USER_MEMORIES, StateStore


MAX_MEMORY_SEARCH_CHARS = 240
MAX_MEMORY_SEARCH_RESULTS = 8
_STOPWORDS = {
    "a", "about", "after", "also", "am", "an", "and", "any", "are", "as", "at", "be", "because",
    "been", "before", "being", "but", "by", "can", "could", "did", "do", "does", "for", "from",
    "had", "has", "have", "how", "i", "if", "in", "into", "is", "it", "me", "my", "of", "on",
    "or", "our", "please", "should", "so", "that", "the", "their", "them", "then", "there", "these",
    "this", "those", "to", "was", "we", "were", "what", "when", "where", "which", "who", "will",
    "with", "would", "you", "your",
}


def search_user_memories(store: StateStore, query: str, limit: int = 5) -> list[dict[str, Any]]:
    if not isinstance(query, str) or not query.strip() or len(query) > MAX_MEMORY_SEARCH_CHARS:
        raise ValueError(f"Memory search must contain 1 to {MAX_MEMORY_SEARCH_CHARS} characters.")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= MAX_MEMORY_SEARCH_RESULTS:
        raise ValueError(f"Memory search limit must be an integer from 1 to {MAX_MEMORY_SEARCH_RESULTS}.")
    query_tokens = Counter(token for token in _tokens(query) if token not in _STOPWORDS)
    if not query_tokens:
        raise ValueError("Memory search needs at least one meaningful word.")

    memories = store.list_user_memories(MAX_USER_MEMORIES)
    if not memories:
        return []
    documents: list[tuple[dict[str, Any], Counter[str], Counter[str], Counter[str]]] = []
    document_frequency: Counter[str] = Counter()
    for memory in memories:
        title_tokens = Counter(_tokens(memory["title"]))
        tag_tokens = Counter(token for tag in memory["tags"] for token in _tokens(tag))
        content_tokens = Counter(_tokens(memory["content"]))
        document_tokens = set(title_tokens) | set(tag_tokens) | set(content_tokens)
        document_frequency.update(document_tokens)
        documents.append((memory, title_tokens, tag_tokens, content_tokens))

    query_phrase = " ".join(_tokens(query))
    ranked: list[tuple[float, dict[str, Any]]] = []
    total = len(documents)
    for memory, title_tokens, tag_tokens, content_tokens in documents:
        score = 0.0
        for token, query_count in query_tokens.items():
            frequency = document_frequency[token]
            inverse_frequency = math.log((total + 1) / (frequency + 0.5)) + 1.0
            title_hits = min(title_tokens[token], 3)
            tag_hits = min(tag_tokens[token], 3)
            content_hits = min(content_tokens[token], 4)
            score += inverse_frequency * min(query_count, 2) * (
                title_hits * 4.0 + tag_hits * 2.5 + content_hits
            )
        if score <= 0:
            continue
        content_length = max(1, sum(content_tokens.values()))
        score /= math.sqrt(1 + content_length / 200)
        searchable_text = " ".join((memory["title"], *memory["tags"], memory["content"]))
        if query_phrase and query_phrase in " ".join(_tokens(searchable_text)):
            score *= 1.2
        ranked.append((score, memory))

    ranked.sort(key=lambda item: (item[0], item[1]["updated_at"], item[1]["id"]), reverse=True)
    return [
        {**memory, "relevance_score": round(score, 3)}
        for score, memory in ranked[:limit]
    ]


def _tokens(value: str) -> list[str]:
    tokens: list[str] = []
    current: list[str] = []
    for character in value.casefold():
        if character.isalnum() or unicodedata.category(character).startswith("M"):
            current.append(character)
        elif current:
            tokens.append("".join(current))
            current.clear()
    if current:
        tokens.append("".join(current))
    return tokens
