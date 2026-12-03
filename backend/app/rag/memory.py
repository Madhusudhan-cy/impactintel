from typing import List, Dict, Any, Optional
import logging
import uuid

import re

logger = logging.getLogger(__name__)

# Number of recent verbatim messages kept in short-term sliding window (10 Q&A turns)
SHORT_TERM_WINDOW = 20


class ConversationManager:
    """
    Manages multi-tier conversational memory for repository Q&A sessions:
      1. Short-term memory: sliding window of the latest verbatim turns + anaphora resolution.
      2. Rolling context summary: automatically summarizes older turns once conversation exceeds SHORT_TERM_WINDOW.
      3. Persistent repository memory: cross-session facts/preferences scoped per repository.
    Strictly scoped to a single repository to prevent cross-repository context leakage.
    """

    def __init__(self, short_term_window: int = SHORT_TERM_WINDOW):
        self.short_term_window = short_term_window
        # Map conversation_id -> dict(repository_id, messages, recent_entities, summary, summarized_count)
        self._conversations: Dict[str, Dict[str, Any]] = {}
        # Map repository_id -> list of persistent memory strings
        self._persistent_memory: Dict[int, List[str]] = {}

    def get_or_create_conversation(self, conversation_id: Optional[str], repository_id: int) -> str:
        """Create a new conversation or validate repository scoping for existing one."""
        cid = conversation_id or str(uuid.uuid4())
        if cid in self._conversations:
            if self._conversations[cid]["repository_id"] != repository_id:
                raise PermissionError("Access denied: Conversation belongs to a different repository.")
        else:
            self._conversations[cid] = {
                "repository_id": repository_id,
                "messages": [],
                "recent_entities": [],
                "summary": "",
                "summarized_count": 0,
            }
        return cid

    def hydrate_conversation(
        self,
        conversation_id: str,
        repository_id: int,
        messages: List[Dict[str, str]],
        summary: str = "",
        summarized_count: int = 0,
    ) -> None:
        """Hydrate an existing conversation from persistent DB storage into active short-term manager."""
        if conversation_id in self._conversations:
            if self._conversations[conversation_id]["repository_id"] != repository_id:
                raise PermissionError("Access denied: Conversation belongs to a different repository.")
            if not self._conversations[conversation_id]["messages"] and messages:
                self._conversations[conversation_id]["messages"] = list(messages)
            if summary and not self._conversations[conversation_id]["summary"]:
                self._conversations[conversation_id]["summary"] = summary
                self._conversations[conversation_id]["summarized_count"] = summarized_count
            return

        self._conversations[conversation_id] = {
            "repository_id": repository_id,
            "messages": list(messages or []),
            "recent_entities": [],
            "summary": summary or "",
            "summarized_count": summarized_count or 0,
        }
        # Summarize immediately if hydrated history exceeds threshold and has no summary yet
        if len(self._conversations[conversation_id]["messages"]) > self.short_term_window and not summary:
            self._compress_older_turns(conversation_id)

    def set_persistent_memories(self, repository_id: int, memories: List[str]) -> None:
        """Load persistent cross-session memories for a repository."""
        self._persistent_memory[repository_id] = list(dict.fromkeys(m.strip() for m in memories if m and m.strip()))

    def add_persistent_memory(self, repository_id: int, fact: str) -> List[str]:
        """Add a persistent memory fact for a repository (deduplicated, capped at 25)."""
        clean = (fact or "").strip()
        if not clean:
            return self.get_persistent_memories(repository_id)
        current = self._persistent_memory.setdefault(repository_id, [])
        if clean not in current:
            current.append(clean)
        if len(current) > 25:
            self._persistent_memory[repository_id] = current[-25:]
        return list(self._persistent_memory[repository_id])

    def get_persistent_memories(self, repository_id: int) -> List[str]:
        return list(self._persistent_memory.get(repository_id, []))

    def add_message(
        self,
        conversation_id: str,
        role: str,
        content: str,
        entities: Optional[List[str]] = None
    ) -> None:
        """Append a message turn and compress older turns into a rolling summary when exceeding threshold."""
        if conversation_id not in self._conversations:
            return
        conv = self._conversations[conversation_id]
        conv["messages"].append({"role": role, "content": content})
        if entities:
            conv["recent_entities"] = list(entities) + conv["recent_entities"]
            conv["recent_entities"] = conv["recent_entities"][:10]

        # Auto-summarize older messages once message count exceeds the short-term window
        if len(conv["messages"]) > self.short_term_window:
            self._compress_older_turns(conversation_id)

    def _compress_older_turns(self, conversation_id: str) -> None:
        """Compress messages older than the short-term sliding window into a rolling summary."""
        conv = self._conversations.get(conversation_id)
        if not conv:
            return
        all_msgs = conv["messages"]
        cutoff = len(all_msgs) - self.short_term_window
        already_summarized = conv.get("summarized_count", 0)
        if cutoff <= already_summarized:
            return

        newly_aged = all_msgs[already_summarized:cutoff]
        if not newly_aged:
            return

        new_summary = self._summarize_turns(conv.get("summary", ""), newly_aged)
        conv["summary"] = new_summary
        conv["summarized_count"] = cutoff

    def _summarize_turns(self, existing_summary: str, turns: List[Dict[str, str]]) -> str:
        """Build a concise rolling summary of older conversation turns."""
        bullets: List[str] = []
        if existing_summary:
            bullets.append(existing_summary.strip())

        for msg in turns:
            role = "User asked" if msg.get("role") == "user" else "Assistant answered"
            text = (msg.get("content") or "").replace("\n", " ").strip()
            if len(text) > 160:
                text = text[:160].rstrip() + "..."
            if text:
                bullets.append(f"- {role}: {text}")

        combined = "\n".join(bullets)
        # Keep summary compact (< 1400 chars)
        if len(combined) > 1400:
            lines = combined.splitlines()
            combined = "\n".join(lines[-8:])
        return combined

    def get_history(self, conversation_id: str, repository_id: int) -> List[Dict[str, str]]:
        """Retrieve full message history for authorized repository."""
        if conversation_id not in self._conversations:
            return []
        if self._conversations[conversation_id]["repository_id"] != repository_id:
            return []
        return list(self._conversations[conversation_id]["messages"])

    def get_memory_context(self, conversation_id: str, repository_id: int) -> Dict[str, Any]:
        """
        Return structured multi-tier memory for prompt construction and UI display:
          - short_term_messages: latest `short_term_window` messages
          - rolling_summary: compressed summary of older turns (if > short_term_window)
          - persistent_memories: cross-session facts for this repository
          - stats: counts for UI telemetry
        """
        conv = self._conversations.get(conversation_id)
        if not conv or conv["repository_id"] != repository_id:
            return {
                "short_term_messages": [],
                "rolling_summary": "",
                "persistent_memories": self.get_persistent_memories(repository_id),
                "stats": {
                    "total_messages": 0,
                    "short_term_count": 0,
                    "short_term_limit": self.short_term_window,
                    "summarized_messages": 0,
                    "has_summary": False,
                    "persistent_count": len(self.get_persistent_memories(repository_id)),
                },
            }

        all_msgs = conv["messages"]
        short_term = all_msgs[-self.short_term_window:] if len(all_msgs) > self.short_term_window else list(all_msgs)
        summary = conv.get("summary", "")
        persistent = self.get_persistent_memories(repository_id)
        return {
            "short_term_messages": short_term,
            "rolling_summary": summary,
            "persistent_memories": persistent,
            "stats": {
                "total_messages": len(all_msgs),
                "short_term_count": len(short_term),
                "short_term_limit": self.short_term_window,
                "summarized_messages": conv.get("summarized_count", 0),
                "has_summary": bool(summary),
                "persistent_count": len(persistent),
            },
        }

    def resolve_followup_query(self, query: str, conversation_id: str) -> str:
        """
        Resolve anaphoric and conversational follow-up references using short-term memory
        and the previous messages in the same chat.
        Example:
            User: 'What ingestion technique we used in above?'
            Previous message discussed: finance-rag/rag.py, ChromaDB, ingest_pdfs
            Resolves with context from previous messages so RAG retrieves matching files.
        """
        if conversation_id not in self._conversations:
            return query

        conv = self._conversations[conversation_id]
        recent = conv.get("recent_entities", [])
        messages = conv.get("messages", [])
        query_lower = query.lower()

        if recent:
            if "first one" in query_lower and len(recent) >= 1:
                return query.replace("the first one", recent[0]).replace("first one", recent[0])

            if "second one" in query_lower and len(recent) >= 2:
                return query.replace("the second one", recent[1]).replace("second one", recent[1])

            if query_lower.strip() in ("what does it do?", "what does this do?", "show its tests", "explain it"):
                return f"{query} (referring to {recent[0]})"

        # Detect follow-up references to previous messages ("above", "previous", "earlier", "that", etc.)
        followup_cues = (
            "above", "abouve", "previous", "prev", "earlier", "last message",
            "that", "this", "those", "these", "elaborate", "explain more",
            "why did you", "what about it", "in it", "from it", "same"
        )
        if any(cue in query_lower for cue in followup_cues) and (recent or messages):
            context_terms: List[str] = []
            for ent in recent[:4]:
                if ent and ent not in context_terms:
                    context_terms.append(ent)

            # Also pull file paths / backticked identifiers from the last 2 messages
            for msg in messages[-2:]:
                txt = msg.get("content", "")
                for match in re.findall(r"`([^`]{2,80})`", txt):
                    if match not in context_terms:
                        context_terms.append(match)
                    if len(context_terms) >= 8:
                        break
                if len(context_terms) >= 8:
                    break

            if context_terms:
                return f"{query} (referring to previous discussion: {', '.join(context_terms[:6])})"

        return query
